"""
MCP 分级 API 网关的输入、权限、执行结果与发现契约测试。
"""

import asyncio
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.agent.api.arguments import api_input_contract

# 策略包根通过 __getattr__ 惰性导出，Pylint 无法静态解析。
# pylint: disable=no-name-in-module
from app.agent.policy import (
    DEFAULT_TOOL_POLICY_REGISTRY,
    ActionEffect,
    ConfirmationMode,
    PrincipalRole,
    RecoveryMode,
)
from app.agent.policy.api import (
    API_EXTENDED_OPERATION_SPECS,
    API_FIRST_BATCH_OPERATION_SPECS,
    API_OPERATION_ROUTES,
    API_OPERATION_SPECS,
    API_PARITY_OPERATION_SPECS,
    API_SYSTEM_OPERATION_SPECS,
    ApiTier,
    api_operation_tier,
    resolve_api_operation,
)
from app.agent.policy.mcp import _apply_field_descriptions
from app.agent.tools.factory import MoviePilotToolFactory
from app.agent.tools.impl.api import (
    MoviePilotApiDangerousTool,
    MoviePilotApiInput,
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


def _gateway_for(operation_id: str, **kwargs) -> MoviePilotApiTool:
    """
    按操作风险级别构造对应的分级网关。
    """
    spec = resolve_api_operation(operation_id)
    assert spec is not None, operation_id
    kwargs.setdefault("session_id", "session")
    kwargs.setdefault("user_id", "api_user")
    return _TOOL_CLASS_BY_TIER[api_operation_tier(spec)](**kwargs)


def _full_schema() -> dict:
    """
    合并三个分级网关的 MCP 输入合同，供跨级别的合同断言使用。
    """
    branches: list[dict] = []
    definitions: dict = {}
    for tool_class in _TOOL_CLASS_BY_TIER.values():
        schema = tool_class(session_id="session", user_id="api_user").get_mcp_input_schema()
        branches.extend(schema["oneOf"])
        definitions.update(schema.get("$defs", {}))
    return {"oneOf": branches, "$defs": definitions}


def _superuser_identity():
    """
    把管理员集成身份解析替换为固定的持久化超级管理员。
    """
    return patch(
        "app.application.security.auth.build_superuser_token_payload",
        return_value=SimpleNamespace(sub=7, username="admin", super_user=True),
    )


def test_api_operation_registry_matches_migration_batches() -> None:
    """
    API 操作注册表必须覆盖各迁移批次且每项具有固定路由。
    """
    assert len(API_FIRST_BATCH_OPERATION_SPECS) == 50
    assert len(API_PARITY_OPERATION_SPECS) == 17
    assert len(API_SYSTEM_OPERATION_SPECS) == 8
    assert len(API_EXTENDED_OPERATION_SPECS) == 131
    assert len(API_OPERATION_SPECS) == 206
    assert {spec.operation_id for spec in API_OPERATION_SPECS} == set(API_OPERATION_ROUTES)
    assert {
        "download.list",
        "download.update",
        "download.delete",
        "downloaders.list",
    }.isdisjoint(API_OPERATION_ROUTES)
    assert {
        "plugin.source.options",
        "plugin.source.install",
        "plugin.source.change",
        "download.tasks.active",
        "download.clients",
        "download.paths",
        "download.history.list",
        "library.latest",
        "system.versions",
        "system.update.status",
        "system.update.check",
        "system.update.download",
        "system.restart",
        "system.update.install",
        "dashboard.system",
        "media.sources",
        "search.title",
        "site.add",
        "subscription.get",
        "storage.rename",
        "transfer.manual_reviews",
        "torrent.cache.get",
        "database.backups.list",
        "system.module.list",
        "plugin.clone",
        "system.doctor",
        "system.log.read",
        "transfer.ai_queue.list",
        "transfer.ai_queue.claim",
        "transfer.ai_queue.resolve",
    }.issubset(API_OPERATION_ROUTES)


def test_classification_operations_expose_versioned_policy_contract() -> None:
    """
    媒体自动分类必须只暴露新版查询、校验、预览和版本化写入合同。
    """
    expected_routes = {
        "media.classification.fields": ("GET", "/api/v1/media/classification/fields"),
        "media.classification.policy.get": ("GET", "/api/v1/media/classification/policy"),
        "media.classification.policy.validate": ("POST", "/api/v1/media/classification/validate"),
        "media.classification.policy.preview": ("POST", "/api/v1/media/classification/preview"),
        "media.classification.policy.impact": ("POST", "/api/v1/media/classification/impact"),
        "media.classification.policy.history": ("GET", "/api/v1/media/classification/history"),
        "media.classification.policy.update": ("PUT", "/api/v1/media/classification/policy"),
        "media.classification.policy.rollback": (
            "POST",
            "/api/v1/media/classification/rollback/{revision}",
        ),
    }
    assert {
        operation_id: (route.method, route.path)
        for operation_id, route in API_OPERATION_ROUTES.items()
        if operation_id.startswith("media.classification.")
    } == expected_routes
    assert {"media.categories", "media.category.config.get"}.isdisjoint(API_OPERATION_ROUTES)

    specs = {spec.operation_id: spec for spec in API_OPERATION_SPECS}
    assert specs["media.classification.policy.update"].effect is ActionEffect.REVERSIBLE_WRITE
    assert specs["media.classification.policy.rollback"].effect is ActionEffect.REVERSIBLE_WRITE
    assert specs["media.classification.policy.update"].required_role is PrincipalRole.SYSTEM_ADMIN
    assert specs["media.classification.policy.rollback"].required_role is PrincipalRole.SYSTEM_ADMIN
    assert specs["media.classification.policy.update"].confirmation is ConfirmationMode.REQUIRED
    assert specs["media.classification.policy.rollback"].confirmation is ConfirmationMode.REQUIRED
    assert specs["media.classification.policy.update"].recovery is RecoveryMode.TRANSACTION
    assert specs["media.classification.policy.rollback"].recovery is RecoveryMode.TRANSACTION

    schema = _full_schema()
    branches = {
        item["properties"]["operation_id"]["const"]: item
        for item in schema["oneOf"]
    }
    assert branches["media.classification.policy.update"]["properties"]["body"]["$ref"].endswith(
        "/ClassificationPolicyPublishRequest"
    )
    assert branches["media.classification.policy.preview"]["properties"]["body"]["$ref"].endswith(
        "/ClassificationPreviewRequest"
    )
    assert branches["media.classification.policy.rollback"]["properties"]["path_params"]["required"] == [
        "revision"
    ]


def test_api_tool_message_displays_secret_safe_major_parameters() -> None:
    """
    啰嗦模式提示应展示 API 主要参数，同时对设置凭据值脱敏。
    """
    tool = MoviePilotApiTool(session_id="session", user_id="api_user")

    list_message = tool.get_tool_message(
        operation_id="subscription.list",
        query={"page": 1, "count": 20},
    )
    secret_message = tool.get_tool_message(
        operation_id="config.system.update",
        body={
            "setting_key": "OPENAI_API_KEY",
            "value": "sk-secret-value",
            "operation": "replace",
        },
    )

    assert list_message == (
        '调用 MoviePilot API：subscription.list，主要参数：'
        '{"query": {"page": 1, "count": 20}}'
    )
    assert "OPENAI_API_KEY" in secret_message
    assert '"value": "***"' in secret_message
    assert "sk-secret-value" not in secret_message


def test_mcp_tools_list_splits_operation_branches_by_tier() -> None:
    """
    外部 MCP tools/list 按读取、写入、危险三级返回精确 oneOf，合起来覆盖全部 operation 且互不重叠。
    """
    manager = MoviePilotToolsManager(session_id="session", user_id="api_user")
    manager.tools = [
        tool_class(session_id="session", user_id="api_user") for tool_class in _TOOL_CLASS_BY_TIER.values()
    ]

    definitions = {definition.name: definition for definition in manager.list_tools()}
    assert set(definitions) == {"moviepilot_api_read", "moviepilot_api_write", "moviepilot_api_dangerous"}
    seen: set[str] = set()
    for tier, tool_class in _TOOL_CLASS_BY_TIER.items():
        operation_ids = {
            branch["properties"]["operation_id"]["const"]
            for branch in definitions[tool_class.model_fields["name"].default].input_schema["oneOf"]
        }
        assert operation_ids
        assert all(api_operation_tier(resolve_api_operation(item)) is tier for item in operation_ids)
        assert seen.isdisjoint(operation_ids)
        seen |= operation_ids
    assert seen == set(API_OPERATION_ROUTES)
    assert {"system.doctor", "system.log.read", "transfer.ai_queue.list"} <= {
        branch["properties"]["operation_id"]["const"]
        for branch in definitions["moviepilot_api_read"].input_schema["oneOf"]
    }
    assert {"subscription.delete", "system.restart"} <= {
        branch["properties"]["operation_id"]["const"]
        for branch in definitions["moviepilot_api_dangerous"].input_schema["oneOf"]
    }


def test_api_tool_restores_json_encoded_object_bodies() -> None:
    """
    工具输入模型不得把 JSON 对象字符串化作为合法请求体。

    部分客户端在 body 声明为 anyOf 联合类型时会把整个请求体编码成 JSON 字符串；
    规范化阶段将其还原为原生对象，非 JSON 的非法字符串仍按合同报错。
    """
    tool = MoviePilotApiWriteTool(session_id="session", user_id="api_user")
    body_schema = MoviePilotApiInput.model_json_schema()["properties"]["body"]
    body_types = {branch.get("type") for branch in body_schema["anyOf"]}

    assert body_types == {"object", "array", "null"}

    body = {
        "torrent_in": {
            "title": "示例种子",
            "enclosure": "https://example.com/test.torrent",
        },
    }
    canonical = tool.canonical_arguments({"operation_id": "download.add", "body": body})
    assert canonical["body"]["torrent_in"]["enclosure"] == body["torrent_in"]["enclosure"]

    # 模型把 body 编码为 JSON 字符串时，规范化阶段还原为原生对象。
    restored = tool.canonical_arguments(
        {
            "operation_id": "download.add",
            "body": json.dumps(body, ensure_ascii=False),
        }
    )
    assert isinstance(restored["body"], dict)
    assert restored["body"]["torrent_in"]["enclosure"] == body["torrent_in"]["enclosure"]

    # 输入模型同样必须还原，否则 canonical_arguments 通过后仍会在 Pydantic 阶段失败。
    restored_model = MoviePilotApiInput.model_validate(
        {
            "operation_id": "download.add",
            "body": json.dumps(body, ensure_ascii=False),
        }
    )
    assert isinstance(restored_model.body, dict)
    assert restored_model.body["torrent_in"]["enclosure"] == body["torrent_in"]["enclosure"]

    # 不再存在任何合法的顶层字符串请求体。
    with pytest.raises(ValueError):
        MoviePilotApiInput.model_validate({"operation_id": "system.update.download", "body": "dev"})

    # 无法还原为对象/数组的非法字符串仍按合同报错。
    with pytest.raises(ValueError):
        tool.canonical_arguments(
            {
                "operation_id": "download.add",
                "body": "not-a-json-object",
            }
        )


def test_operation_body_shapes_fit_local_agent_input_schema() -> None:
    """
    所有 MCP operation 请求体必须可由工具输入类型表达。
    """
    api_schema = _full_schema()
    definitions = api_schema.get("$defs", {})
    string_bodies = set()

    for operation in api_schema["oneOf"]:
        properties = operation.get("properties", {})
        body_schema = properties.get("body")
        if body_schema is None:
            continue
        while "$ref" in body_schema:
            body_schema = definitions[body_schema["$ref"].rsplit("/", 1)[-1]]
        variants = body_schema.get("anyOf", body_schema.get("oneOf", [body_schema]))
        operation_id = properties["operation_id"]["const"]
        for variant in variants:
            while "$ref" in variant:
                variant = definitions[variant["$ref"].rsplit("/", 1)[-1]]
            if variant.get("type") == "string":
                string_bodies.add((operation_id, variant.get("const")))
            else:
                assert variant.get("type") in {"object", "array", "null"}

    assert string_bodies == set()


@pytest.mark.parametrize(("arguments", "expected"), [
    ({"operation_id": "media.detail", "media_id": "secret-value", "media_source": "tmdb"},
     ["media_id 应移入 path_params.media_id", "media_source 应移入 query.media_source"]),
    ({"operation_id": "subscription.execution.list", "limit": 2}, ["limit 应移入 query.limit"]),
    ({"operation_id": "site.rss", "query": {"site_id": "secret-value"}}, ["query", "site_id"]),
    ({"operation_id": "media.detail"}, ["path_params.media_id"]),
    ({"operation_id": "media.detail", "path_params": {"media_id": "27205"}}, ["query.media_source"]),
    ({"operation_id": "subscription.execution.list", "query": {"limit": "secret-value"}}, ["query.limit"]),
    ({"operation_id": "site.list", "query": {"status": "secret-value"}}, ["query.status"]),
    ({"operation_id": "download.add", "torrent_in": {}}, ["torrent_in 应移入 body.torrent_in"]),
    ({"operation_id": "config.system.update", "body": {"value": "secret-value"}}, ["body.setting_key"]),
    ({"operation_id": "site.rss", "https://secret-value.invalid/": "secret-value"}, ["字段名已省略"]),
])
@pytest.mark.asyncio
async def test_gateway_raw_tool_inputs_return_actionable_errors_without_execution(arguments, expected) -> None:
    """
    直接调用入口的错误字段不能静默丢弃、执行或泄露参数值。
    """
    executor = AsyncMock()
    gateway = _gateway_for(arguments["operation_id"], user_id="1", executor=executor)
    result = await gateway.run(**arguments)
    payload = json.loads(result)
    assert payload["error"] == "invalid_input"
    assert payload["input_contract"]["operation_id"] == arguments["operation_id"]
    assert all(item in payload["message"] for item in expected)
    assert "secret-value" not in result
    executor.execute.assert_not_awaited()


def test_mcp_collection_contract_distinguishes_exact_and_unavailable_totals() -> None:
    """
    MCP 必须说明缺省全量、精确总数和外部无总数三种集合语义。
    """
    schema = _full_schema()
    branches = {
        item["properties"]["operation_id"]["const"]: item
        for item in schema["oneOf"]
    }

    subscription = branches["subscription.list"]
    subscription_query = subscription["properties"]["query"]["properties"]
    assert "default" not in subscription_query["page"]
    assert "default" not in subscription_query["count"]
    assert subscription["x-moviepilot-collection"] == {
        "body_shape": "list",
        "result_count_field": "collection.result_count",
        "total_count_field": "collection.total_count",
        "default_pagination": "unpaginated",
    }
    assert "page=1 和 count=1" in subscription["description"]
    assert "不要仅因条目数据被截断就查询数据库" in subscription["description"]

    storage = branches["storage.list"]
    assert {"page", "count"}.issubset(storage["properties"]["query"]["properties"])
    assert storage["x-moviepilot-collection"]["total_count_field"] == (
        "collection.total_count"
    )

    for operation_id in ("subscription.history", "download.history.list"):
        local_page = branches[operation_id]["x-moviepilot-collection"]
        assert local_page["total_count_field"] == "collection.total_count"
        assert local_page["default_pagination"] == "endpoint-defined"
        assert "默认值继续生效" in branches[operation_id]["description"]

    for operation_id in ("plugin.installed", "plugin.market"):
        local_page = branches[operation_id]["x-moviepilot-collection"]
        assert local_page["total_count_field"] == "collection.total_count"
        assert local_page["default_pagination"] == "unpaginated"
        assert "同时省略 page 和 count" in branches[operation_id]["description"]
        assert "default" not in branches[operation_id]["properties"]["query"]["properties"]["max_results"]

    media_search = branches["media.search"]["x-moviepilot-collection"]
    assert media_search["result_count_field"] == "collection.result_count"
    assert media_search["total_count_field"] is None
    assert "未提供总数" in branches["media.search"]["description"]

    transfer = branches["transfer.history"]["x-moviepilot-collection"]
    assert transfer["body_shape"] == "page_object"
    assert transfer["items_field"] == "data.list"
    assert transfer["total_count_field"] == "data.total"


def test_filter_read_parameters_are_query_fields_not_get_request_bodies() -> None:
    """
    规则读取筛选列表必须作为 query 参数公开，避免 Agent 构造无语义 GET body。
    """
    schema = _full_schema()
    branches = {
        item["properties"]["operation_id"]["const"]: item
        for item in schema["oneOf"]
    }

    assert "body" not in branches["filter.builtin"]["properties"]
    assert "rule_ids" in branches["filter.builtin"]["properties"]["query"]["properties"]
    assert "body" not in branches["filter.custom"]["properties"]
    assert "rule_ids" in branches["filter.custom"]["properties"]["query"]["properties"]
    assert "body" not in branches["filter.groups"]["properties"]
    assert "group_names" in branches["filter.groups"]["properties"]["query"]["properties"]


def test_plugin_operations_expose_discovery_before_precise_writes() -> None:
    """
    插件配置和来源操作必须给 Agent 可先发现再精确写入的完整合同。
    """
    schema = _full_schema()
    branches = {
        item["properties"]["operation_id"]["const"]: item
        for item in schema["oneOf"]
    }

    installed_query = branches["plugin.installed"]["properties"]["query"]
    assert installed_query["properties"]["state"]["const"] == "installed"
    assert "query" in installed_query["properties"]
    max_results = installed_query["properties"]["max_results"]
    integer_variant = next(item for item in max_results["anyOf"] if item.get("type") == "integer")
    assert integer_variant["maximum"] == 200

    config_get_path = API_OPERATION_ROUTES["plugin.config.get"].path
    assert config_get_path == "/api/v1/plugin/form/{plugin_id}"
    config_body = branches["plugin.config.update"]["properties"]["body"]
    assert config_body["minProperties"] == 1
    assert "先调用 plugin.config.get" in config_body["description"]

    assert branches["plugin.source.install"]["properties"]["body"]["$ref"].endswith(
        "/PluginSourceInstallRequest"
    )
    assert branches["plugin.source.change"]["properties"]["body"]["$ref"].endswith(
        "/PluginSourceChangeRequest"
    )


def test_system_settings_mcp_schema_explains_both_setting_sources() -> None:
    """
    外部 MCP Client 应直接看到系统设置发现与精确更新参数语义。
    """
    schema = _full_schema()
    branches = {
        branch["properties"]["operation_id"]["const"]: branch
        for branch in schema["oneOf"]
    }
    query = branches["config.system.get"]["properties"]["query"]["properties"]
    update_ref = branches["config.system.update"]["properties"]["body"]["$ref"]
    update = schema["$defs"][update_ref.rsplit("/", 1)[-1]]["properties"]

    assert "Settings 字段名" in query["setting_key"]["description"]
    assert "systemconfig" in query["group"]["description"]
    assert "确认" in query["show_secrets"]["description"]
    assert "config.system.get" in update["setting_key"]["description"]
    assert "upsert_list_item" in update["operation"]["description"]
    assert "通知场景" in update["match_field"]["description"]
    assert "type" in update["match_field"]["description"]


def test_api_mcp_schema_gives_every_field_concrete_chinese_guidance() -> None:
    """
    MCP 契约字段必须提供具体的中文说明，不能回退为抽象占位说明。
    """
    schema = _full_schema()
    descriptions = []

    def collect(node) -> None:
        """
        递归收集对象字段说明并断言没有遗漏。
        """
        if isinstance(node, dict):
            properties = node.get("properties")
            if isinstance(properties, dict):
                for field_name, field_schema in properties.items():
                    assert isinstance(field_schema, dict), field_name
                    description = field_schema.get("description")
                    assert isinstance(description, str) and description.strip(), field_name
                    descriptions.append(description)
            for value in node.values():
                collect(value)
        elif isinstance(node, list):
            for value in node:
                collect(value)

    collect(schema)
    rendered = "\n".join(descriptions)
    assert "按接口模型语义传值" not in rendered
    assert "declared by the selected operation" not in rendered
    assert "use the matching oneOf branch for its exact type" not in rendered
    assert all(re.search(r"[\u3400-\u9fff]", item) for item in descriptions)


def test_policy_classifies_api_operation_by_operation_id() -> None:
    """
    网关策略必须按 operation ID 分类，而不能把整个网关视为普通读取。
    """
    delete_policy = DEFAULT_TOOL_POLICY_REGISTRY.resolve(
        tool_name="moviepilot_api_dangerous",
        arguments={"operation_id": "subscription.delete"},
        requires_admin=False,
    )
    unknown_policy = DEFAULT_TOOL_POLICY_REGISTRY.resolve(
        tool_name="moviepilot_api_read",
        arguments={"operation_id": "unknown.operation"},
        requires_admin=False,
    )

    assert delete_policy.effect is ActionEffect.DESTRUCTIVE_WRITE
    assert delete_policy.required_role is PrincipalRole.USER
    assert delete_policy.confirmation is ConfirmationMode.REQUIRED
    assert unknown_policy.machine_allowed is False


def test_gateway_forwards_structured_arguments_to_api_executor() -> None:
    """
    网关应只把结构化白名单调用转发给固定 API 执行器。
    """
    executor = AsyncMock()
    executor.execute.return_value = json.dumps({"success": True})
    gateway = MoviePilotApiReadTool(
        session_id="session",
        user_id="1",
        executor=executor,
    )
    gateway.set_agent_context({"is_admin": True})

    with _superuser_identity():
        result = asyncio.run(
            gateway.run(
                operation_id="media.search",
                query={"page": 1, "title": "示例"},
            )
        )

    assert json.loads(result)["success"] is True
    executor.execute.assert_awaited_once_with(
        "media.search",
        path_params=None,
        query={"page": 1, "title": "示例"},
        body=None,
    )


def test_gateway_rejects_unknown_operation() -> None:
    """
    未知 operation ID 必须在调用固定 API 执行器前稳定失败。
    """
    gateway = MoviePilotApiTool(session_id="session", user_id="user")

    result = asyncio.run(gateway.run(operation_id="arbitrary.http", body={"path": "/admin"}))

    assert '"success": false' in result
    assert "unknown_operation" in result


def test_gateway_returns_operation_contract_when_input_is_invalid() -> None:
    """
    单个 operation 的参数错误必须返回可直接纠正调用的精确合同。
    """
    executor = AsyncMock()
    gateway = MoviePilotApiTool(
        session_id="session",
        user_id="1",
        executor=executor,
    )

    result = asyncio.run(
        gateway.run(
            operation_id="site.list",
            query={"status": "enabled"},
        )
    )
    payload = json.loads(result)

    assert payload["error"] == "invalid_input"
    assert payload["operation_id"] == "site.list"
    assert payload["input_contract"]["allowed_arguments"] == ["query"]
    status = payload["input_contract"]["query"]["fields"]["status"]
    assert status["enum"] == ["active", "inactive", "all"]
    assert "enabled" not in json.dumps(payload, ensure_ascii=False)
    executor.execute.assert_not_awaited()


def test_input_contract_truncates_long_field_description_without_leaking_values() -> None:
    """
    超长字段说明应保持有界，且只回传合同文本。
    """
    description = "字段说明 " * 40
    schema = {
        "oneOf": [{
            "properties": {
                "operation_id": {"const": "example.read"},
                "query": {"type": "object", "properties": {
                    "keyword": {"type": "string", "description": description}
                }},
            }
        }]
    }

    contract = api_input_contract("example.read", schema)
    bounded = contract["query"]["fields"]["keyword"]["description"]

    assert len(bounded) <= 180
    assert bounded.endswith("…")
    assert bounded == description[:179].rstrip() + "…"


def test_gateway_rejects_non_admin_integration_before_http() -> None:
    """
    非个人密钥入口只接受管理员集成，普通身份在网关层被拒绝，不能只依赖最终端点。
    """
    executor = AsyncMock()
    gateway = MoviePilotApiReadTool(
        session_id="session",
        user_id="1",
        executor=executor,
    )
    gateway.set_agent_context({"is_admin": False})

    with _superuser_identity() as identity:
        result = asyncio.run(
            gateway.run(
                operation_id="config.system.get",
                query={"group": "settings"},
            )
        )

    assert json.loads(result)["error"] == "operation_unavailable"
    identity.assert_not_called()
    executor.execute.assert_not_awaited()


def test_personal_key_operation_whitelist_rejects_unlisted_operation() -> None:
    """
    个人 MCP 密钥的操作白名单在出站前拒绝未列入的操作，前缀通配只放行同前缀操作。
    """
    user = SimpleNamespace(
        id=11, name="alice", is_active=True, is_superuser=False, notification_identity="identity-11",
        permissions={"search": True, "subscribe": True},
    )
    users = SimpleNamespace(async_get_by_id=AsyncMock(return_value=user))
    executor = AsyncMock()
    executor.execute.return_value = json.dumps({"success": True})
    gateway = MoviePilotApiReadTool(
        session_id="session", user_id="11", executor=executor, data=SimpleNamespace(users=users),
    )
    gateway.set_message_attr(channel=None, source="mcp_user", username="alice")
    gateway.set_agent_context({
        "execution_user_id": 11,
        "execution_user_identity": "identity-11",
        "mcp_key_operations": ["media.*"],
    })

    denied = json.loads(asyncio.run(gateway.run(operation_id="subscription.list")))
    allowed = json.loads(asyncio.run(gateway.run(operation_id="media.search", query={"title": "示例"})))

    assert denied["error"] == "permission_denied"
    assert "subscription.list" in denied["message"]
    assert allowed["success"] is True
    executor.execute.assert_awaited_once()


def test_gateway_resolves_http_manager_to_persisted_superuser() -> None:
    """
    MCP/HTTP 管理入口应绑定真实管理员，而不是伪造 api_user 身份。
    """
    gateway = MoviePilotApiReadTool(session_id="session", user_id="api_user")
    gateway.set_message_attr(channel=None, source="api", username="API Client")
    gateway.set_agent_context({"is_admin": True})

    with _superuser_identity():
        identity = asyncio.run(gateway._resolve_superuser_integration_identity())

    assert identity == ("7", "admin", True)


@pytest.mark.parametrize(("tool_class", "operation_id", "expected_tool"), [
    (MoviePilotApiReadTool, "subscription.delete", "moviepilot_api_dangerous"),
    (MoviePilotApiWriteTool, "subscription.list", "moviepilot_api_read"),
    (MoviePilotApiDangerousTool, "subscription.add", "moviepilot_api_write"),
])
def test_gateway_rejects_operation_from_another_tier(tool_class, operation_id, expected_tool) -> None:
    """
    分级网关只执行本级操作，越级调用在出站前被拒绝并指明应改用的工具。
    """
    executor = AsyncMock()
    gateway = tool_class(session_id="session", user_id="1", executor=executor)
    gateway.set_agent_context({"is_admin": True})

    payload = json.loads(asyncio.run(gateway.run(operation_id=operation_id)))

    assert payload["error"] == "wrong_tool_tier"
    assert payload["tool"] == expected_tool
    executor.execute.assert_not_awaited()


def test_factory_uses_api_catalog_by_default(monkeypatch) -> None:
    """
    内置工具清单为空且无插件时，工厂不额外注入任何工具。
    """
    monkeypatch.setattr(
        MoviePilotToolFactory,
        "BUILTIN_TOOL_CLASSES",
        (),
    )
    monkeypatch.setattr(
        "app.agent.tools.factory._get_plugin_agent_tools",
        lambda: [],
    )

    tools = MoviePilotToolFactory.create_tools(
        session_id="session",
        user_id="user",
    )

    assert tools == []


def test_factory_exposes_three_api_tiers_and_hides_database_tool_by_default(monkeypatch) -> None:
    """
    默认目录包含三个分级 API 网关；数据库工具只在显式开启后出现。
    """
    monkeypatch.setattr("app.agent.tools.factory._get_plugin_agent_tools", lambda: [])
    monkeypatch.setattr("app.agent.tools.factory.database_tool_exposed", lambda: False)
    hidden = [tool.name for tool in MoviePilotToolFactory.create_tools(session_id="session", user_id="user")]
    monkeypatch.setattr("app.agent.tools.factory.database_tool_exposed", lambda: True)
    exposed = [tool.name for tool in MoviePilotToolFactory.create_tools(session_id="session", user_id="user")]

    assert hidden[:3] == ["moviepilot_api_read", "moviepilot_api_write", "moviepilot_api_dangerous"]
    assert "moviepilot_api" not in hidden
    assert "database_operation" not in hidden
    assert "database_operation" in exposed


def test_mcp_field_guidance_preserves_chinese_contracts_without_mutating_inputs() -> None:
    """
    保留端点中文说明，替换英文兜底，且不改变字段约束或原始对象。
    """
    schema = {
        "type": "object",
        "properties": {
            "page": {"type": "integer", "minimum": 1, "default": 1, "description": "页码从 1 开始"},
            "count": {"type": "integer", "maximum": 50, "description": "Page size."},
            "keyword": {"type": "string"},
        },
        "required": ["page"],
        "additionalProperties": False,
    }
    original = json.loads(json.dumps(schema))

    rewritten = _apply_field_descriptions(schema)

    assert schema == original
    assert rewritten["properties"]["page"] == schema["properties"]["page"]
    assert re.search(r"[\u3400-\u9fff]", rewritten["properties"]["count"]["description"])
    assert re.search(r"[\u3400-\u9fff]", rewritten["properties"]["keyword"]["description"])
    for field in ("count", "keyword"):
        rewritten["properties"][field].pop("description")
        original["properties"][field].pop("description", None)
    assert rewritten == original


def test_mcp_field_guidance_rejects_unknown_undocumented_fields() -> None:
    """
    未提供中文说明且没有登记兜底的字段必须失败，不能静默遗漏文档。
    """
    with pytest.raises(ValueError, match="undocumented_field"):
        _apply_field_descriptions({"properties": {"undocumented_field": {"type": "string"}}})
