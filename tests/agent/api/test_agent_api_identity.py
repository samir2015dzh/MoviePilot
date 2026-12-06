"""
Agent 公共资料访问、真实身份解析和授权范围的离线回归。
"""

import asyncio
import json
import re
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.agent.api.executor import ApiExecutionContext, ApiExecutionError, MoviePilotApiExecutor
from app.agent.policy.api import (
    API_OPERATION_ROUTES,
    API_OPERATION_SPECS,
    API_UNBOUND_READ_OPERATIONS,
    ApiIdentityScope,
    resolve_api_operation,
)
from app.agent.policy.contracts import ActionEffect, ConfirmationMode, PrincipalRole, ResultSensitivity
from app.agent.tools.impl.api import MoviePilotApiReadTool, MoviePilotApiWriteTool

# 参数独立于生产注册表：每项都经真实输入校验和 HTTP 执行器，不以 safe_read 推断公共性。
PUBLIC_CASES = {
    "media.search": {"query": {"title": "示例电影"}},
    "media.person.search": {"query": {"title": "示例人物", "type": "person"}},
    "media.person.credits": {"path_params": {"source": "tmdb", "person_id": 1}},
    "media.episode_schedule": {"path_params": {"tmdbid": 1, "season": 1}},
    "media.detail": {"path_params": {"media_id": "1"}, "query": {"media_source": "tmdb", "type_name": "电影"}},
    "media.episode_groups": {"path_params": {"tmdbid": 1}},
    "media.episode_group.seasons": {"path_params": {"episode_group": "group"}},
    "media.seasons": {},
    "subscription.shares": {},
    "subscription.popular": {"query": {"stype": "movie"}},
    "subscription.share.statistics": {},
    "plugin.statistics": {},
}


@pytest.mark.parametrize("operation_id", sorted(set(API_OPERATION_ROUTES) - set(PUBLIC_CASES)))
def test_public_executor_rejects_every_nonpublic_operation(operation_id):
    """
    持有宿主身份的公共执行器在发送前拒绝其余全部个人、实例和管理员操作。
    """
    executor = MoviePilotApiExecutor(context=ApiExecutionContext(
        user_id="7", username="admin", is_admin=True, public_read_only=True,
    ))
    with patch("app.agent.api.executor.AsyncRequestUtils.request", new=AsyncMock()) as request:
        with pytest.raises(ApiExecutionError, match="公共查询执行器"):
            asyncio.run(executor.execute(operation_id))
    request.assert_not_awaited()


def test_public_allowlist_only_contains_audited_metadata_queries():
    """
    公共清单独立锁定，写入、私密结果和管理数据不能因只读标签被自动放行。
    """
    assert API_UNBOUND_READ_OPERATIONS == set(PUBLIC_CASES)
    for operation_id in PUBLIC_CASES:
        spec = resolve_api_operation(operation_id)
        assert spec.identity_scope is ApiIdentityScope.PUBLIC
        assert spec.effect is ActionEffect.SAFE_READ
        assert spec.required_role is PrincipalRole.USER
        assert spec.result_sensitivity is ResultSensitivity.NORMAL
        assert spec.confirmation is ConfirmationMode.NONE


@pytest.mark.parametrize(
    "operation_id",
    [
        "subscription.share.delete",
        "subscription.follow.list",
        "subscription.follow.add",
        "subscription.follow.delete",
        "transfer.queue.delete",
    ],
)
def test_global_mutations_are_not_bound_user_operations(operation_id):
    """
    影响实例级状态的 Agent 操作必须要求系统管理员身份。
    """
    spec = resolve_api_operation(operation_id)
    assert spec.identity_scope is ApiIdentityScope.ADMIN
    assert spec.required_role is PrincipalRole.SYSTEM_ADMIN


@pytest.mark.parametrize("changes", [
    {"effect": ActionEffect.REVERSIBLE_WRITE},
    {"effect": ActionEffect.SENSITIVE_READ},
    {"required_role": PrincipalRole.SYSTEM_ADMIN},
    {"result_sensitivity": ResultSensitivity.PRIVATE},
    {"confirmation": ConfirmationMode.REQUIRED},
])
def test_public_identity_cannot_be_declared_for_privileged_operations(changes):
    """
    错误公共身份声明应在注册时失败，不能带着管理员或私密能力进入运行时。
    """
    with pytest.raises(ValueError, match="公共 API 身份"):
        replace(resolve_api_operation("media.search"), **changes)


@pytest.mark.parametrize("operation_id,arguments", [
    ("plugin.ratings", {}),
    ("plugin.rating", {"path_params": {"plugin_id": "Example"}}),
    ("plugin.rating.submit", {"path_params": {"plugin_id": "Example"}, "body": {"rating": 4}}),
])
@pytest.mark.parametrize("is_admin", [False, True])
def test_plugin_rating_gateway_matches_rest_administrator_requirement(operation_id, arguments, is_admin):
    """
    插件评分包含实例自己的记录，只有管理员集成可以调用。
    """
    user = SimpleNamespace(id=11, name="alice", is_active=True, is_superuser=False)
    users = SimpleNamespace(find_name_by_bindings=Mock(return_value=user.name), async_get_by_name=AsyncMock(return_value=user))
    tool_class = MoviePilotApiWriteTool if operation_id == "plugin.rating.submit" else MoviePilotApiReadTool
    gateway = tool_class(session_id="session", user_id="sender", data=SimpleNamespace(users=users))
    gateway.set_message_attr(channel=None, source="mcp", username="admin")
    gateway.set_agent_context({"is_admin": is_admin})
    with (
        patch("app.application.security.auth.build_superuser_token_payload", return_value=SimpleNamespace(
            sub=7, username="admin", super_user=True,
        )) as identity,
        patch("app.agent.tools.impl.api.MoviePilotApiExecutor") as executor_type,
    ):
        executor_type.return_value.execute = AsyncMock(return_value='{"success": true}')
        result = json.loads(asyncio.run(gateway.run(operation_id, **arguments)))
    assert resolve_api_operation(operation_id).identity_scope is ApiIdentityScope.ADMIN
    if is_admin:
        assert result["success"] is True
        identity.assert_called_once()
        assert executor_type.call_args.kwargs["context"].public_read_only is False
    else:
        assert result["error"] == "operation_unavailable"
        identity.assert_not_called()
        executor_type.return_value.execute.assert_not_awaited()


def test_identity_scopes_cover_every_operation_and_match_rest_dependencies():
    """
    全部操作均有身份范围，公共端点不能依赖当前用户，超级用户端点不能声明普通角色。
    """
    from app.api.routers import API_V1_ROUTER_SPECS

    endpoints = {}
    for router_spec in API_V1_ROUTER_SPECS:
        for route in router_spec.router.routes:
            if not hasattr(route, "dependant"):
                continue
            path = re.sub(r"\{[^}]+\}", "{}", "/api/v1" + router_spec.prefix + route.path)
            for method in route.methods:
                endpoints[method, path] = route
    assert len(API_OPERATION_SPECS) == len(API_OPERATION_ROUTES) == 206
    for spec in API_OPERATION_SPECS:
        assert isinstance(spec.identity_scope, ApiIdentityScope)
        if spec.identity_scope is not ApiIdentityScope.PUBLIC:
            assert spec.identity_scope is (
                ApiIdentityScope.ADMIN if spec.required_role is PrincipalRole.SYSTEM_ADMIN else ApiIdentityScope.BOUND_USER
            )
        registered = API_OPERATION_ROUTES[spec.operation_id]
        paths = [registered.path]
        if "{source}" in registered.path:
            paths = [registered.path.replace("{source}", source) for source in ("tmdb", "douban", "bangumi", "anilist")]
        for path in paths:
            endpoint = endpoints[registered.method, re.sub(r"\{[^}]+\}", "{}", path)]
            dependencies = {dep.call.__name__: dep.name for dep in endpoint.dependant.dependencies}
            if any("superuser" in name for name in dependencies):
                assert spec.required_role is PrincipalRole.SYSTEM_ADMIN, spec.operation_id
            if spec.identity_scope is ApiIdentityScope.PUBLIC:
                assert dependencies.get("verify_token") == "_", spec.operation_id
                assert not any("current_user" in name or "active_" in name for name in dependencies), spec.operation_id


