#!/usr/bin/env python3
"""
从真实 create_app() 导出完整 OpenAPI 快照与路由清单，作为 Rust 版接口逐字节兼容的契约基准。

应用路由在生产中由启动生命周期 ``init_routers`` 挂载，本脚本不运行生命周期，而是在
``create_app()`` 之后直接调用同一个 ``init_routers``，因此 ``/api/v1/*`` 与 ``/cookiecloud/*``
都按生产路径进入快照。健康探针和文档路由在生产中声明为 ``include_in_schema=False``，
本脚本另行生成其操作并合入快照，用 ``x-moviepilot-hidden-from-schema`` 标出。

用法::

    python scripts/rewrite/openapi_snapshot.py --output-dir <目录>

输出 ``<目录>/openapi.json`` 与 ``<目录>/routes.json``。
"""

from __future__ import annotations

import argparse
import copy
import re
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.rewrite.environment import (  # noqa: E402
    export_metadata,
    offline_guard,
    prepare_isolated_runtime,
    write_json,
)

GENERATOR = "scripts/rewrite/openapi_snapshot.py"
HIDDEN_OPERATION_KEY = "x-moviepilot-hidden-from-schema"
EXPORT_METADATA_KEY = "x-moviepilot-export"
HTTP_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
# 鉴权守卫按函数名识别：web 适配层的 verify_*、依赖层的 get_current_*、端点私有的 _require_*/_verify_*/_administrator。
_GUARD_NAME_RE = re.compile(r"^(?:_?verify_|get_current_|_require_|_administrator)")
_BINARY_MEDIA_PREFIXES = ("image/", "video/", "audio/", "application/octet-stream", "application/zip")
ROUTE_FIELDS = {
    "method": "HTTP 方法（大写），同一路径多方法拆成多条",
    "path": "完整路径，含 /api/v1 前缀；插件动态路由不在内（导出时没有运行插件）",
    "name": "FastAPI 路由名",
    "endpoint": "端点函数，模块:限定名",
    "operation_id": "OpenAPI operationId（显式声明或 FastAPI 生成的 unique_id）",
    "tags": "OpenAPI 标签",
    "in_openapi": "生产 /api/v1/openapi.json 是否包含该操作；false 的操作由本脚本补入快照",
    "route_class": "路由类：ResponseAPIRoute 会自动套统一响应和列表分页头，APIRoute 为原生",
    "status_code": "声明的成功状态码，未声明为 null（默认 200）",
    "response.class": "响应类名",
    "response.envelope": "Response 表示正文为 {success,message,data} 统一包装；raw 表示原样返回",
    "response.kind": "json/sse/stream/binary/text/html/empty，按响应类与 2xx 媒体类型判定",
    "response.media_types": "2xx 响应声明的媒体类型",
    "collection.is_collection": "统一包装的 data 是否为列表；是则响应附 X-Result-Count 等数量头",
    "collection.optional_pagination": "是否支持旧版完整列表的可选 page/count 分页（附 X-Total-Count）",
    "collection.headers": "成功响应声明的响应头",
    "auth.public": "没有任何鉴权依赖",
    "auth.schemes": "依赖树中的 FastAPI 安全方案名（OAuth2PasswordBearer、api_key_header 等）",
    "auth.guards": "依赖树中的鉴权守卫函数（模块:限定名）",
}


def build_application() -> Any:
    """
    创建生产应用并按启动生命周期的同一入口挂载全部静态路由。

    :return: 已挂载 v1 与 CookieCloud 路由、未运行生命周期的 FastAPI 应用
    """
    from app.factory import create_app
    from app.runtime.settings import get_runtime_setting
    from app.startup.initializers.routers import init_routers

    application = create_app()
    init_routers(application, get_runtime_setting("API_V1_STR"))
    return application


def iter_api_routes(application: Any) -> list[Any]:
    """
    展开应用中的全部可执行 API 路由上下文。

    :param application: FastAPI 应用
    :return: 直接注册的 APIRoute 与 include 后生效的路由上下文
    """
    from fastapi.routing import APIRoute

    routes: list[Any] = []
    for route in application.routes:
        contexts = getattr(route, "effective_route_contexts", None)
        if callable(contexts):
            routes.extend(contexts())
        elif isinstance(route, APIRoute):
            routes.append(route)
    return routes


def _original_route(route: Any) -> Any:
    """
    返回 include 前的原始路由对象，用于读取 ResponseAPIRoute 的私有判定结果。
    """
    return getattr(route, "original_route", route)


def hidden_operations(application: Any, routes: list[Any]) -> dict[str, Any]:
    """
    为 include_in_schema=False 的路由生成 OpenAPI 片段。

    复制路由并打开 include_in_schema 后调用 FastAPI 自身的 get_openapi，保证格式与正式文档一致。

    :param application: FastAPI 应用，提供标题、版本与 OpenAPI 版本
    :param routes: 全部可执行路由
    :return: 仅含隐藏路由的 OpenAPI 文档
    """
    from fastapi.openapi.utils import get_openapi

    hidden = []
    for route in routes:
        if route.include_in_schema:
            continue
        visible = copy.copy(route)
        visible.include_in_schema = True
        hidden.append(visible)
    return get_openapi(
        title=application.title,
        version=application.version,
        openapi_version=application.openapi_version,
        routes=hidden,
    )


def merge_hidden_operations(document: dict[str, Any], hidden: dict[str, Any]) -> list[str]:
    """
    把隐藏路由的操作和组件合入正式文档，并逐个打上隐藏标记。

    :param document: 正式 OpenAPI 文档，原地修改
    :param hidden: hidden_operations 生成的片段
    :return: 合入的 ``METHOD path`` 列表
    :raises ValueError: 隐藏路由与正式文档存在同名但内容不同的组件或重复操作
    """
    merged: list[str] = []
    paths = document.setdefault("paths", {})
    for path, operations in (hidden.get("paths") or {}).items():
        target = paths.setdefault(path, {})
        for method, operation in operations.items():
            if method in target:
                raise ValueError(f"隐藏路由与正式文档重复：{method.upper()} {path}")
            operation = dict(operation)
            operation[HIDDEN_OPERATION_KEY] = True
            target[method] = operation
            merged.append(f"{method.upper()} {path}")
    for section, items in (hidden.get("components") or {}).items():
        existing = document.setdefault("components", {}).setdefault(section, {})
        for name, value in items.items():
            if name in existing and existing[name] != value:
                raise ValueError(f"隐藏路由组件与正式文档冲突：{section}.{name}")
            existing[name] = value
    return sorted(merged)


def _dependency_auth(route: Any) -> tuple[list[str], list[str]]:
    """
    遍历依赖树，收集安全方案名与鉴权守卫函数。

    :param route: 路由或路由上下文
    :return: 排序去重后的安全方案名与守卫函数
    """
    from fastapi.security.base import SecurityBase

    schemes: set[str] = set()
    guards: set[str] = set()
    pending = list(getattr(route.dependant, "dependencies", []) if route.dependant else [])
    while pending:
        dependant = pending.pop()
        call = dependant.call
        if isinstance(call, SecurityBase):
            schemes.add(str(getattr(call, "scheme_name", None) or type(call).__name__))
        elif call is not None:
            name = getattr(call, "__name__", "")
            module = getattr(call, "__module__", "") or ""
            if module.startswith("app.") and _GUARD_NAME_RE.match(name):
                guards.add(f"{module}:{getattr(call, '__qualname__', name)}")
        pending.extend(dependant.dependencies)
    return sorted(schemes), sorted(guards)


def _response_class(route: Any) -> type | None:
    """
    解析路由实际使用的响应类，展开 FastAPI 默认占位。
    """
    response_class = getattr(route.response_class, "value", route.response_class)
    return response_class if isinstance(response_class, type) else None


def _success_media_types(operation: dict[str, Any]) -> list[str]:
    """
    读取 OpenAPI 操作中 2xx 响应声明的媒体类型。
    """
    media_types: set[str] = set()
    for status, response in (operation.get("responses") or {}).items():
        if str(status).startswith("2"):
            media_types.update((response.get("content") or {}).keys())
    return sorted(media_types)


def _success_headers(operation: dict[str, Any]) -> list[str]:
    """
    读取 OpenAPI 操作中 2xx 响应声明的响应头名称。
    """
    headers: set[str] = set()
    for status, response in (operation.get("responses") or {}).items():
        if str(status).startswith("2"):
            headers.update((response.get("headers") or {}).keys())
    return sorted(headers)


def classify_response(route: Any, media_types: list[str]) -> str:
    """
    按响应类与媒体类型判定响应形态。

    :param route: 路由或路由上下文
    :param media_types: 2xx 响应声明的媒体类型
    :return: sse、binary、stream、html、text、empty 或 json
    """
    response_class = _response_class(route)
    class_names = {klass.__name__ for klass in getattr(response_class, "__mro__", ())}
    if route.is_sse_stream or "text/event-stream" in media_types:
        return "sse"
    if "FileResponse" in class_names or any(
        media.startswith(_BINARY_MEDIA_PREFIXES) for media in media_types
    ):
        return "binary"
    if "StreamingResponse" in class_names:
        return "stream"
    if "HTMLResponse" in class_names or "text/html" in media_types:
        return "html"
    if route.status_code in {204, 304}:
        return "empty"
    if "PlainTextResponse" in class_names or (
        media_types and all(media.startswith("text/") for media in media_types)
    ):
        return "text"
    return "json"


def _is_envelope(route: Any) -> bool:
    """
    判断响应正文是否为统一 Response 包装。
    """
    from app.schemas.response import Response

    model = route.response_model
    try:
        return isinstance(model, type) and issubclass(model, Response)
    except TypeError:
        return False


def route_inventory(routes: list[Any], document: dict[str, Any]) -> list[dict[str, Any]]:
    """
    生成按路径、方法排序的路由清单，补充 OpenAPI 无法表达的包装、分页、流式与鉴权信息。

    :param routes: 全部可执行路由
    :param document: 已合入隐藏路由的 OpenAPI 文档
    :return: 每个方法一条记录
    """
    entries = []
    for route in routes:
        original = _original_route(route)
        schemes, guards = _dependency_auth(route)
        for method in sorted(route.methods or ()):
            operation = (document.get("paths", {}).get(route.path) or {}).get(method.lower()) or {}
            media_types = _success_media_types(operation)
            response_class = _response_class(route)
            entries.append({
                "method": method,
                "path": route.path,
                "name": route.name,
                "endpoint": f"{route.endpoint.__module__}:{route.endpoint.__qualname__}",
                "operation_id": operation.get("operationId"),
                "tags": [str(tag) for tag in route.tags],
                "in_openapi": bool(route.include_in_schema),
                "route_class": type(original).__name__,
                "status_code": route.status_code,
                "response": {
                    "class": getattr(response_class, "__name__", str(response_class)),
                    "envelope": "Response" if _is_envelope(route) else "raw",
                    "kind": classify_response(route, media_types),
                    "media_types": media_types,
                },
                "collection": {
                    "is_collection": bool(getattr(original, "_collection_response", False)),
                    "optional_pagination": bool(
                        getattr(original, "_optional_collection_pagination", False)
                    ),
                    "headers": _success_headers(operation),
                },
                "auth": {
                    "public": not schemes and not guards,
                    "schemes": schemes,
                    "guards": guards,
                },
            })
    return sorted(entries, key=lambda item: (item["path"], item["method"]))


def build_snapshot() -> tuple[dict[str, Any], dict[str, Any]]:
    """
    构造 OpenAPI 快照和路由清单。

    :return: (openapi 文档, 路由清单文档)
    :raises RuntimeError: 导出过程中出现外网访问尝试
    """
    with offline_guard() as attempts:
        application = build_application()
        routes = iter_api_routes(application)
        document = copy.deepcopy(application.openapi())
        hidden = merge_hidden_operations(document, hidden_operations(application, routes))
        inventory = route_inventory(routes, document)
    if attempts:
        raise RuntimeError(f"导出 OpenAPI 时出现外网访问：{attempts}")
    notes = {
        "routers": "create_app() 后调用启动生命周期同一入口 init_routers(app, API_V1_STR) 挂载 v1 与 /cookiecloud 路由",
        "hidden_operations": (
            f"生产文档不包含的路由由 FastAPI get_openapi 单独生成后合入，操作上标 {HIDDEN_OPERATION_KEY}: true"
        ),
        "plugin_routes": "插件动态路由（/api/v1/plugin/<插件>/...）随插件加载注册，不在快照中",
    }
    metadata = export_metadata(
        GENERATOR,
        app_title=application.title,
        app_version=application.version,
        hidden_operations=hidden,
        notes=notes,
    )
    document[EXPORT_METADATA_KEY] = metadata
    summary = {
        "operations": len(inventory),
        "hidden_operations": len(hidden),
        "sse": [f"{item['method']} {item['path']}" for item in inventory if item["response"]["kind"] == "sse"],
        "binary": [f"{item['method']} {item['path']}" for item in inventory if item["response"]["kind"] == "binary"],
        "stream": [f"{item['method']} {item['path']}" for item in inventory if item["response"]["kind"] == "stream"],
        "raw_json": [
            f"{item['method']} {item['path']}"
            for item in inventory
            if item["response"]["envelope"] == "raw" and item["response"]["kind"] == "json"
        ],
        "optional_pagination": [
            f"{item['method']} {item['path']}" for item in inventory if item["collection"]["optional_pagination"]
        ],
        "public": [f"{item['method']} {item['path']}" for item in inventory if item["auth"]["public"]],
    }
    routes_document = {
        "meta": metadata,
        "fields": ROUTE_FIELDS,
        "summary": summary,
        "routes": inventory,
    }
    return document, routes_document


def main(argv: list[str] | None = None) -> int:
    """
    解析参数并写出 openapi.json 与 routes.json。

    :param argv: 命令行参数，默认读取 sys.argv
    :return: 进程退出码
    """
    parser = argparse.ArgumentParser(description="导出完整 OpenAPI 快照与路由清单")
    parser.add_argument("--output-dir", required=True, type=Path, help="输出目录，不要指向仓库内部")
    args = parser.parse_args(argv)
    prepare_isolated_runtime()
    document, routes_document = build_snapshot()
    openapi_size = write_json(args.output_dir / "openapi.json", document)
    routes_size = write_json(args.output_dir / "routes.json", routes_document)
    print(f"openapi.json: {len(document.get('paths', {}))} 个路径，{openapi_size} 字节")
    print(f"routes.json: {len(routes_document['routes'])} 个操作，{routes_size} 字节")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
