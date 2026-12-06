"""
验证 API 请求体在 MCP 工具管理器和直接工具入口实际发送时保持合同类型。
"""

import json
from copy import deepcopy
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from app.agent.api.executor import ApiExecutionContext, MoviePilotApiExecutor
from app.agent.policy.api import ApiTier, api_operation_tier, resolve_api_operation
from app.agent.tools.impl.api import (
    MoviePilotApiDangerousTool,
    MoviePilotApiReadTool,
    MoviePilotApiTool,
    MoviePilotApiWriteTool,
)
from app.agent.tools.manager import MoviePilotToolsManager

_TOOL_CLASS_BY_TIER = {
    ApiTier.READ: MoviePilotApiReadTool,
    ApiTier.WRITE: MoviePilotApiWriteTool,
    ApiTier.DANGEROUS: MoviePilotApiDangerousTool,
}


async def _invoke_gateway(
    entrypoint: str, gateways: dict[ApiTier, MoviePilotApiTool], arguments: dict[str, Any],
) -> str:
    """
    按操作风险级别选择对应网关，从各公开入口进入，不跳过工具管理器的参数处理。

    :param entrypoint: 直接调用或 HTTP/MCP/CLI 共用管理器入口
    :param gateways: 各风险级别仅替换 HTTP 传输的真实网关
    :param arguments: 客户端提交的原始参数
    :return: 供调用方读取的 JSON 结果
    """
    spec = resolve_api_operation(str(arguments.get("operation_id")))
    assert spec is not None
    gateway = gateways[api_operation_tier(spec)]
    if entrypoint == "manager":
        manager = MoviePilotToolsManager(session_id="body-test", user_id="1")
        manager.tools = [gateway]
        return await manager.call_tool(gateway.name, arguments)
    return await gateway.run(**arguments)


@pytest.fixture
def api_transport(monkeypatch: pytest.MonkeyPatch) -> tuple[dict[ApiTier, MoviePilotApiTool], AsyncMock]:
    """
    保留真实合同、权限和执行器，仅把令牌签发及 HTTP 出站替换为内存响应。
    """
    response = SimpleNamespace(
        status_code=200,
        headers={},
        json=lambda: {"success": True},
        aclose=AsyncMock(),
    )
    request = AsyncMock(return_value=response)
    executor = MoviePilotApiExecutor(
        context=ApiExecutionContext(user_id="1", username="admin", is_admin=True),
        request_factory=Mock(return_value=SimpleNamespace(request=request)),
    )
    monkeypatch.setattr(executor, "_build_headers", lambda: {})
    monkeypatch.setattr(executor, "_resolve_base_url", lambda: "http://127.0.0.1:3001")
    monkeypatch.setattr(
        "app.application.security.auth.build_superuser_token_payload",
        lambda: SimpleNamespace(sub=1, username="admin", super_user=True),
    )
    gateways: dict[ApiTier, MoviePilotApiTool] = {}
    for tier, tool_class in _TOOL_CLASS_BY_TIER.items():
        gateway = tool_class(session_id="body-test", user_id="1", executor=executor)
        gateway.set_agent_context({"is_admin": True})
        gateways[tier] = gateway
    return gateways, request


@pytest.mark.parametrize("entrypoint", ["direct", "manager"])
@pytest.mark.parametrize("json_encoded", [False, True], ids=["native", "encoded"])
@pytest.mark.parametrize(
    ("operation_id", "body"),
    [
        ("download.add", {"torrent_in": {
            "title": "天气之子", "enclosure": "https://example.invalid/test.torrent",
            "description": "{\"原始副标题\": \"不应被递归解码\"}",
        }, "media_source": "tmdb", "media_id": "568160"}),
        ("transfer.history.delete", {"id": 7}),
        ("transfer.history.register", {
            "src": "/downloads/a.mkv", "src_storage": "local",
            "dest": "/library/a.mkv", "dest_storage": "local",
            "mode": "copy", "type": "电影", "title": "A",
            "media_source": "tmdb", "media_id": "42",
        }),
        ("slash.run", {"command": "/help"}),
        ("media.classification.policy.preview", {"input": {
            "kind": "media", "media": {"title": "天气之子"},
        }}),
        ("site.priorities.update", [{"id": 3, "pri": 1}]),
        ("system.restart", None),
    ],
)
@pytest.mark.asyncio
async def test_gateway_sends_restored_body_to_http_transport(
    api_transport: tuple[dict[ApiTier, MoviePilotApiTool], AsyncMock],
    entrypoint: str,
    json_encoded: bool,
    operation_id: str,
    body: Any,
) -> None:
    """
    对象、数组和空值必须实际按原生类型发送，不能只在校验副本中还原。
    """
    gateways, request = api_transport
    arguments = {
        "operation_id": operation_id,
        "body": json.dumps(body, ensure_ascii=False) if json_encoded else deepcopy(body),
    }
    original = deepcopy(arguments)

    result = await _invoke_gateway(entrypoint, gateways, arguments)

    assert json.loads(result)["success"] is True
    request.assert_awaited_once()
    assert request.call_args.kwargs["json"] == body
    assert arguments == original


@pytest.mark.parametrize("entrypoint", ["direct", "manager"])
@pytest.mark.parametrize("json_encoded", [False, True], ids=["native", "encoded"])
@pytest.mark.asyncio
async def test_gateway_restores_get_body_before_moving_it_to_query(
    api_transport: tuple[dict[ApiTier, MoviePilotApiTool], AsyncMock],
    entrypoint: str,
    json_encoded: bool,
) -> None:
    """
    兼容的 GET 对象请求体还原后才合并到查询参数，不得作为字符串发出。
    """
    gateways, request = api_transport
    body = {"page": 2, "count": 20}
    result = await _invoke_gateway(entrypoint, gateways, {
        "operation_id": "site.rss",
        "body": json.dumps(body) if json_encoded else body,
    })

    assert json.loads(result)["success"] is True
    request.assert_awaited_once()
    assert request.call_args.kwargs["json"] is None
    assert request.call_args.kwargs["params"] == body


@pytest.mark.parametrize("entrypoint", ["direct", "manager"])
@pytest.mark.parametrize("body", [
    "not-json", "{", "true", "1", '"dev"', "null", "[]",
    json.dumps(json.dumps({"torrent_in": {"title": "双重编码"}})),
])
@pytest.mark.asyncio
async def test_gateway_rejects_invalid_bodies_before_http_request(
    api_transport: tuple[dict[ApiTier, MoviePilotApiTool], AsyncMock], entrypoint: str, body: str,
) -> None:
    """
    兼容还原只处理一层，错误形状、标量和非法 JSON 仍须在出站前拒绝。
    """
    gateways, request = api_transport
    result = await _invoke_gateway(entrypoint, gateways, {
        "operation_id": "download.add", "body": body,
    })

    assert json.loads(result)["error"] == "invalid_input"
    request.assert_not_awaited()


@pytest.mark.parametrize("entrypoint", ["direct", "manager"])
@pytest.mark.asyncio
async def test_gateway_rejects_scalar_string_body(
    api_transport: tuple[dict[ApiTier, MoviePilotApiTool], AsyncMock], entrypoint: str,
) -> None:
    """
    顶层请求体只接受对象、数组或 null，原固定字符串 dev 也不再放行。
    """
    gateways, request = api_transport
    result = await _invoke_gateway(entrypoint, gateways, {
        "operation_id": "system.update.download", "body": "dev",
    })

    assert json.loads(result)["error"] == "invalid_input"
    request.assert_not_awaited()


@pytest.mark.parametrize("entrypoint", ["direct", "manager"])
@pytest.mark.parametrize("json_encoded", [False, True], ids=["native", "encoded"])
@pytest.mark.parametrize("body", [
    {},
    {"enabled": True, "taobao_cookie": "***"},
    {"enabled": True, "nested": [{"cookie": "session=***; user=demo"}]},
    {"enabled": True, "endpoint": "https://***@example.invalid/path"},
    {"enabled": True, "note": "_tb_token_=***; status=ok"},
    {"enabled": True, "items": ["***"]},
])
@pytest.mark.asyncio
async def test_plugin_gateway_rejects_empty_or_redacted_replacements(
    api_transport: tuple[dict[ApiTier, MoviePilotApiTool], AsyncMock],
    entrypoint: str,
    json_encoded: bool,
    body: dict[str, Any],
) -> None:
    """
    空对象和脱敏占位不能作为整份插件配置送入真实写入入口。

    :param api_transport: 使用真实网关和内存 HTTP 传输的测试夹具
    :param entrypoint: 网关的直接或管理器调用入口
    :param json_encoded: 是否将请求体编码为 JSON 字符串
    :param body: 待拒绝的不安全配置对象
    """
    gateways, request = api_transport
    result = await _invoke_gateway(entrypoint, gateways, {
        "operation_id": "plugin.config.update",
        "path_params": {"plugin_id": "DemoPlugin"},
        "body": json.dumps(body) if json_encoded else body,
    })

    failure = json.loads(result)
    assert failure["error"] == "invalid_input"
    assert failure["input_contract"]["body"]["minProperties"] == 1
    request.assert_not_awaited()


@pytest.mark.parametrize("entrypoint", ["direct", "manager"])
@pytest.mark.asyncio
async def test_plugin_gateway_preserves_complete_unmasked_configuration(
    api_transport: tuple[dict[ApiTier, MoviePilotApiTool], AsyncMock], entrypoint: str,
) -> None:
    """
    安全完整配置按原样发送，普通文本中的星号不是脱敏占位。

    :param api_transport: 使用真实网关和内存 HTTP 传输的测试夹具
    :param entrypoint: 网关的直接或管理器调用入口
    """
    gateways, request = api_transport
    body = {
        "enabled": True,
        "taobao_cookie": "session=synthetic-cookie; user=demo",
        "note": "__moviepilot_redaction_probe__ 这是 ***强调文本***，不是凭据",
        "keywords": ["第一条", "第二条"],
    }
    result = await _invoke_gateway(entrypoint, gateways, {
        "operation_id": "plugin.config.update",
        "path_params": {"plugin_id": "DemoPlugin"},
        "body": body,
    })

    assert json.loads(result)["success"] is True
    assert request.call_args.kwargs["json"] == body
