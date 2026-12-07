"""
验证 OpenAPI 快照对隐藏路由的补入方式与路由清单的分类规则。
"""

from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.routing import APIRoute
from fastapi.security import APIKeyHeader

from app.api.response import ResponseAPIRoute
from scripts.rewrite import openapi_snapshot as snapshot

_header_scheme = APIKeyHeader(name="X-API-KEY", auto_error=False, scheme_name="api_key_header")


def verify_demo(key: str | None = Depends(_header_scheme)) -> str | None:
    """
    演示用鉴权守卫，名称符合清单识别规则。
    """
    return key


def _demo_app() -> FastAPI:
    """
    构造含统一包装列表、SSE、原生隐藏探针的小型应用。
    """
    app = FastAPI(title="demo", version="v0")
    app.router.route_class = ResponseAPIRoute

    @app.get("/items")
    def list_items(page: int | None = None, count: int | None = None,
                   _: str | None = Depends(verify_demo)) -> list[str]:
        """
        返回列表，触发兼容分页与数量头。
        """
        return ["a"]

    @app.get("/events", response_class=StreamingResponse, response_model=None,
             responses={200: {"content": {"text/event-stream": {}}}})
    def events() -> StreamingResponse:
        """
        SSE 端点。
        """
        return StreamingResponse(iter(()), media_type="text/event-stream")

    async def live() -> dict[str, str]:
        """
        隐藏探针。
        """
        return {"status": "alive"}

    app.router.add_api_route("/health/live", live, methods=["GET"], include_in_schema=False,
                             route_class_override=APIRoute)
    return app


def test_hidden_routes_are_merged_with_marker_and_inventory_classifies_routes():
    """
    隐藏路由以同一生成器补入并打标；清单区分包装、分页、SSE 与鉴权。
    """
    app = _demo_app()
    routes = snapshot.iter_api_routes(app)
    document = app.openapi()
    assert "/health/live" not in document["paths"]

    merged = snapshot.merge_hidden_operations(document, snapshot.hidden_operations(app, routes))
    inventory = {(item["method"], item["path"]): item for item in snapshot.route_inventory(routes, document)}

    assert merged == ["GET /health/live"]
    assert document["paths"]["/health/live"]["get"][snapshot.HIDDEN_OPERATION_KEY] is True
    items = inventory[("GET", "/items")]
    assert items["response"]["envelope"] == "Response"
    assert items["response"]["kind"] == "json"
    assert items["collection"] == {
        "is_collection": True,
        "optional_pagination": True,
        "headers": ["X-Page", "X-Page-Size", "X-Result-Count", "X-Total-Count"],
    }
    assert items["auth"] == {"public": False, "schemes": ["api_key_header"], "guards": []}
    assert inventory[("GET", "/events")]["response"]["kind"] == "sse"
    health = inventory[("GET", "/health/live")]
    assert health["in_openapi"] is False
    assert health["route_class"] == "APIRoute"
    assert health["response"]["envelope"] == "raw"
    assert health["auth"]["public"] is True


def test_merge_rejects_duplicate_operations_and_conflicting_components():
    """
    隐藏片段与正式文档重复或组件冲突时必须失败，不能静默覆盖。
    """
    document = {"paths": {"/a": {"get": {}}}, "components": {"schemas": {"X": {"type": "string"}}}}

    with pytest.raises(ValueError, match="重复"):
        snapshot.merge_hidden_operations(document, {"paths": {"/a": {"get": {}}}})
    with pytest.raises(ValueError, match="冲突"):
        snapshot.merge_hidden_operations(document, {"components": {"schemas": {"X": {"type": "integer"}}}})
    assert snapshot.merge_hidden_operations(
        document, {"components": {"schemas": {"X": {"type": "string"}}}},
    ) == []


@pytest.mark.parametrize(
    ("response_class", "media_types", "status_code", "expected"),
    [
        (StreamingResponse, ["text/event-stream", "text/plain"], None, "sse"),
        (FileResponse, [], None, "binary"),
        (StreamingResponse, ["application/zip"], None, "binary"),
        (StreamingResponse, [], None, "stream"),
        (PlainTextResponse, ["text/plain"], None, "text"),
        (None, [], 204, "empty"),
        (None, ["application/json"], None, "json"),
    ],
)
def test_classify_response_kinds(response_class, media_types, status_code, expected):
    """
    响应形态按 SSE、二进制、流式、文本、空响应、JSON 的优先级判定。
    """
    route = SimpleNamespace(response_class=response_class, is_sse_stream=False, status_code=status_code)

    assert snapshot.classify_response(route, media_types) == expected


def test_dependency_auth_collects_host_guards_and_security_schemes():
    """
    只把宿主模块中符合命名规则的函数视为鉴权守卫，安全方案按 scheme_name 记录。
    """

    def node(call, *children):
        """
        构造依赖树节点替身。
        """
        return SimpleNamespace(call=call, dependencies=list(children))

    def guard():
        """
        宿主鉴权守卫替身。
        """

    def get_session():
        """
        非鉴权依赖替身。
        """

    guard.__name__ = guard.__qualname__ = "get_current_active_superuser"
    guard.__module__ = "app.api.dependencies.auth"
    get_session.__module__ = "app.api.context"
    route = SimpleNamespace(dependant=node(None, node(guard, node(_header_scheme)), node(get_session)))

    schemes, guards = snapshot._dependency_auth(route)  # pylint: disable=protected-access

    assert schemes == ["api_key_header"]
    assert guards == ["app.api.dependencies.auth:get_current_active_superuser"]
