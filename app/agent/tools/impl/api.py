"""
MoviePilot 结构化 API 网关工具。

网关按操作风险分为读、写、危险三个 MCP 工具，客户端可以分别授权；每个工具只
接受本级别的白名单 operation ID 与结构化参数，由宿主注册表解析为固定 API 方法
与路径，调用方不能提供 URL、认证头、令牌或任意 HTTP 方法。
"""

import json
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar, Dict, Optional, Type, Union

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator

from app.agent.api.arguments import (
    api_input_contract,
    canonical_api_arguments,
    coerce_string_body,
)
from app.agent.api.executor import ApiExecutionContext, ApiExecutionError, MoviePilotApiExecutor
from app.agent.policy.api import (
    API_TOOL_NAME_BY_TIER,
    API_TOOL_NAMES,
    API_UNBOUND_READ_OPERATIONS,
    ApiOperationSpec,
    ApiTier,
    api_operation_tier,
    api_tool_name_for_operation,
    resolve_api_operation,
)
from app.agent.policy.confirmation import CONFIRMATION_TOKEN_FIELD, confirmation_token_schema
from app.agent.policy.contracts import ConfirmationMode, ExecutionOutcome, PrincipalRole
from app.agent.policy.registry import requests_system_setting_secrets
from app.agent.policy.sanitizer import contains_redacted_placeholder, summarize_input
from app.agent.tools.base import MoviePilotTool
from app.agent.tools.result import inspect_tool_result
from app.agent.tools.tags import ToolTag
from app.application.security.mcpkey import effective_mcp_permissions, mcp_key_allows_operation
from app.domain.authorization import authorize_web_operation, normalize_web_permissions
from app.schemas.common import JsonData

_TOOL_MESSAGE_OPERATION_MAX_CHARS = 96
_TOOL_MESSAGE_PARAMETER_MAX_CHARS = 320
_SEARCH_TORRENTS_TOOL_TIMEOUT_SECONDS = 300.0

# API 网关顶层请求体只开放对象和数组。
MoviePilotApiBody = Union[Dict[str, JsonData], list[JsonData], None]


@lru_cache(maxsize=1)
def _load_api_mcp_input_schema() -> dict[str, Any]:
    """
    读取由业务 OpenAPI 生成并经漂移测试锁定的外部 MCP schema。
    """
    schema_path = (
        Path(__file__).resolve().parents[2]
        / "policy"
        / "resources"
        / "api_mcp_schema.json"
    )
    payload = json.loads(schema_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("oneOf"), list):
        raise RuntimeError("moviepilot_api MCP schema 无效")
    return payload


def _branch_operation_id(branch: Any) -> Optional[str]:
    """
    读取 MCP schema ``oneOf`` 分支声明的固定 operation ID。
    """
    if not isinstance(branch, dict):
        return None
    operation_schema = (branch.get("properties") or {}).get("operation_id")
    operation_id = operation_schema.get("const") if isinstance(operation_schema, dict) else None
    return operation_id if isinstance(operation_id, str) else None


@lru_cache(maxsize=len(ApiTier))
def _tier_mcp_input_schema(tier: ApiTier) -> dict[str, Any]:
    """
    按风险级别裁剪完整 MCP schema，并为每个分支加入可选的确认令牌字段。

    :param tier: 目标风险级别
    :return: 仅包含该级别操作分支的 schema 缓存副本
    """
    schema = deepcopy(_load_api_mcp_input_schema())
    branches: list[Any] = []
    operations: list[str] = []
    for branch in schema.get("oneOf", []):
        operation_id = _branch_operation_id(branch)
        spec = resolve_api_operation(operation_id) if operation_id else None
        if spec is None or api_operation_tier(spec) is not tier:
            continue
        properties = branch.setdefault("properties", {})
        properties[CONFIRMATION_TOKEN_FIELD] = confirmation_token_schema()
        branches.append(branch)
        operations.append(spec.operation_id)
    schema["oneOf"] = branches
    root_properties = schema.get("properties")
    if isinstance(root_properties, dict):
        operation_property = root_properties.get("operation_id")
        if isinstance(operation_property, dict) and "enum" in operation_property:
            operation_property["enum"] = operations
        root_properties[CONFIRMATION_TOKEN_FIELD] = confirmation_token_schema()
    return schema


class MoviePilotApiInput(BaseModel):
    """
    MoviePilot API 网关的结构化输入参数。

    :ivar operation_id: 白名单业务 API 操作标识
    :ivar path_params: 路由占位参数
    :ivar query: 查询参数
    :ivar body: JSON 请求体
    """

    model_config = ConfigDict(extra="forbid")

    operation_id: str = Field(
        ...,
        description="从已加载领域技能中选择的精确白名单操作标识；不得提供 URL、认证请求头或 API 令牌",
    )
    path_params: Dict[str, Any] = Field(
        default_factory=dict,
        description="仅填写路由占位参数，例如 media.detail 使用 {\"media_id\": \"27205\"}",
    )
    query: Dict[str, Any] = Field(
        default_factory=dict,
        description="该操作声明的查询字段，不得平铺到顶层；分页规则因操作而异，例如 subscription.execution.list 使用 limit",
    )
    body: MoviePilotApiBody = Field(
        default=None,
        description=(
            "按所选操作及已加载技能契约提供请求体。"
            "对象、数组及嵌套文件项必须使用原生 JSON 值；"
            "仅在操作允许时传 null。"
        ),
    )

    # Pydantic 校验器由运行时注册，保留第三方装饰器所需的动态类型兼容。
    @field_validator("body", mode="before")
    @classmethod
    def _restore_json_string_body(cls, value: Any) -> Any:
        """
        客户端在联合类型 schema 下可能把 body 编码为 JSON 字符串，入模前还原。
        """
        return coerce_string_body(value)


def _permission_denied(message: str) -> str:
    """
    生成统一的权限拒绝回执。
    """
    return json.dumps({"success": False, "error": "permission_denied", "message": message}, ensure_ascii=False)


class MoviePilotApiTool(MoviePilotTool):
    """
    MoviePilot 结构化 API 网关的公共实现。

    子类通过 ``tier`` 声明本工具开放的风险级别；调用其他级别的操作会被拒绝，
    并提示应改用的工具名称。

    :cvar tier: 本工具开放的操作风险级别
    :ivar _executor: 可注入的白名单业务 API 执行器；为 None 时按调用身份构造
    """

    tier: ClassVar[ApiTier] = ApiTier.READ

    name: str = Field(default="moviepilot_api_read", description="对外稳定工具名称")
    tags: list[str] = Field(
        default=[ToolTag.Read, ToolTag.Media, ToolTag.Subscription, ToolTag.Download, ToolTag.Site, ToolTag.Plugin],
        description="工具的能力和权限分类标签，初始化时会统一归一化",
    )
    description: str = Field(default="", description="工具用途、输入约束和调用边界说明")
    require_admin: bool = Field(default=False, description="是否仅允许系统管理员调用")
    args_schema: Type[BaseModel] = Field(default=MoviePilotApiInput, description="工具输入参数模型")

    _executor: Optional[MoviePilotApiExecutor] = PrivateAttr(default=None)

    def __init__(
        self,
        session_id: str,
        user_id: str,
        *,
        executor: Optional[MoviePilotApiExecutor] = None,
        **kwargs: Any,
    ) -> None:
        """
        注入可测试的固定 API 执行器。

        :param session_id: 调用会话标识
        :param user_id: 调用用户标识
        :param executor: 测试或宿主注入的执行器；为空时按调用身份构造
        """
        super().__init__(session_id=session_id, user_id=user_id, **kwargs)
        self._executor = executor

    def _is_personal_key_session(self) -> bool:
        """
        判断当前调用是否来自个人 MCP API 密钥。
        """
        return self._source == "mcp_user"

    @staticmethod
    def _extract_request_media_type(*, query: Optional[Dict[str, Any]], body: Any) -> Optional[str]:
        """
        从订阅请求参数中提取媒体类型，用于细分订阅功能级权限校验。

        :param query: 查询参数字典
        :param body: 请求体对象
        :return: 媒体类型字符串；未提供时返回 None
        """
        candidates: list[Any] = []
        if isinstance(body, dict):
            candidates.extend((body.get("type"), body.get("mtype")))
        if isinstance(query, dict):
            candidates.extend((query.get("type_name"), query.get("mtype"), query.get("type")))
        for candidate in candidates:
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
        return None

    def get_tool_message(self, **kwargs: Any) -> Optional[str]:
        """
        生成包含脱敏、有界主要参数的结构化 API 调用提示。
        """
        operation_id = summarize_input(kwargs.get("operation_id") or "未知操作", max_chars=_TOOL_MESSAGE_OPERATION_MAX_CHARS)
        message = f"调用 MoviePilot API：{operation_id}"
        parameters = {
            field_name: field_value
            for field_name in ("path_params", "query", "body")
            if (field_value := kwargs.get(field_name)) is not None
            and not (isinstance(field_value, dict) and not field_value)
        }
        if not parameters:
            return message
        return f"{message}，主要参数：{summarize_input(parameters, max_chars=_TOOL_MESSAGE_PARAMETER_MAX_CHARS)}"

    def _get_run_timeout_seconds(self, **kwargs: Any) -> Optional[float]:
        """
        将 search.torrents 的总工具等待时间限制为五分钟。
        """
        if kwargs.get("operation_id") == "search.torrents":
            return _SEARCH_TORRENTS_TOOL_TIMEOUT_SECONDS
        return super()._get_run_timeout_seconds(**kwargs)

    def get_mcp_input_schema(self) -> dict[str, Any]:
        """
        返回本级别白名单 operation 的精确 MCP JSON Schema。
        """
        return deepcopy(_tier_mcp_input_schema(self.tier))

    def parse_arguments(self, arguments: Any) -> dict[str, Any]:
        """
        网关参数由 operation 合同在执行时精确校验，这里只做浅复制。

        :param arguments: 原始调用参数
        :return: 参数浅复制
        """
        return dict(arguments)

    def canonical_arguments(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """
        用缓存的 operation 合同生成实际执行与确认指纹共用的参数。

        插件配置是整份替换；宿主脱敏占位不能作为原始凭据写入。

        :param arguments: 待规范化的原始网关参数
        :return: 与执行语义一致的参数副本
        :raises ValueError: 参数不符合合同或插件配置包含脱敏占位
        """
        normalized = canonical_api_arguments(arguments, _load_api_mcp_input_schema())
        if (
            normalized.get("operation_id") == "plugin.config.update"
            and contains_redacted_placeholder(normalized.get("body"))
        ):
            raise ValueError("插件配置包含脱敏占位符，不能写回；请在插件配置界面修改")
        return normalized

    def get_operation_input_contract(self, operation_id: str) -> dict[str, Any]:
        """
        返回单个 operation 的有界参数合同，供失败回执指导调用方重试。
        """
        return api_input_contract(operation_id, _load_api_mcp_input_schema())

    def _invalid_input_result(self, operation_id: str, error: Exception) -> str:
        """
        把参数合同错误转换为不包含原始请求值的纠错回执。
        """
        return json.dumps(
            {
                "success": False,
                "error": "invalid_input",
                "operation_id": operation_id,
                "message": (
                    f"{operation_id} 的输入不符合已声明合同（{str(error)}）。"
                    "请按 input_contract 只提交允许字段并补齐 required 字段后重试。"
                ),
                "input_contract": self.get_operation_input_contract(operation_id),
            },
            ensure_ascii=False,
        )

    def confirmation_reason(self, arguments: Any) -> Optional[str]:
        """
        本级别中声明需要确认的操作，以及读取未脱敏系统配置，均要求二次确认。

        :param arguments: 已去掉确认令牌字段的调用参数
        :return: 需要确认时返回原因说明；未知或不属于本级别的操作交由执行阶段拒绝
        """
        operation_id = str(arguments.get("operation_id") or "")
        spec = resolve_api_operation(operation_id)
        if spec is None or api_operation_tier(spec) is not self.tier:
            return None
        if requests_system_setting_secrets(arguments):
            return f"{operation_id} 将返回未脱敏的系统配置密钥"
        if spec.confirmation is ConfirmationMode.REQUIRED:
            return f"{operation_id} 会修改 MoviePilot 状态（影响：{spec.effect.value}，恢复方式：{spec.recovery.value}）"
        return None

    def _wrong_tier_result(self, spec: ApiOperationSpec) -> Optional[str]:
        """
        操作不属于本工具级别时返回指引改用正确工具的回执。
        """
        operation_tier = api_operation_tier(spec)
        if operation_tier is self.tier:
            return None
        return json.dumps(
            {
                "success": False,
                "error": "wrong_tool_tier",
                "operation_id": spec.operation_id,
                "message": (
                    f"{spec.operation_id} 属于 {operation_tier.value} 级别，"
                    f"请改用 {API_TOOL_NAME_BY_TIER[operation_tier]} 工具调用。"
                ),
                "tool": API_TOOL_NAME_BY_TIER[operation_tier],
            },
            ensure_ascii=False,
        )

    async def _resolve_superuser_integration_identity(self) -> tuple[str, Optional[str], bool]:
        """
        为已验证的管理员集成解析一个真实持久化超级管理员身份。
        """
        from app.application.security.auth import build_superuser_token_payload

        payload = await self.run_blocking("db", build_superuser_token_payload)
        if payload.sub is None:
            raise ApiExecutionError("管理员集成身份没有持久化用户 ID")
        return str(payload.sub), payload.username, bool(payload.super_user)

    async def _resolve_personal_key_identity(self) -> tuple[str, Optional[str], bool, dict[str, Any]]:
        """
        按个人密钥固定的用户主键实时复核账号，并与密钥约束取交集。

        :return: ``(用户 ID, 用户名, 有效超级管理员, 有效网页权限)``
        :raises ApiExecutionError: 账号缺失、被替换或停用
        """
        execution_user_id = self._agent_context.get("execution_user_id")
        if not isinstance(execution_user_id, int):
            raise ApiExecutionError("个人 MCP 密钥未绑定执行用户")
        if self._data is None:
            raise ApiExecutionError("数据上下文未装配，无法校验个人 MCP 密钥用户")
        user = await self._data.users.async_get_by_id(execution_user_id)
        expected_identity = self._agent_context.get("execution_user_identity")
        if user is None:
            raise ApiExecutionError("个人 MCP 密钥对应的用户已删除")
        if isinstance(expected_identity, str) and expected_identity and user.notification_identity != expected_identity:
            raise ApiExecutionError("个人 MCP 密钥对应的用户已被替换")
        if not user.is_active:
            raise ApiExecutionError("当前 MoviePilot 用户已停用，请联系管理员启用该用户后重试。")
        raw_scopes = self._agent_context.get("mcp_key_scopes")
        effective_super, effective_permissions = effective_mcp_permissions(
            bool(user.is_superuser),
            getattr(user, "permissions", None),
            read_only=bool(self._agent_context.get("mcp_key_read_only")),
            scopes=raw_scopes if isinstance(raw_scopes, (list, tuple)) else None,
        )
        self._agent_context["is_admin"] = effective_super
        return str(user.id), user.name, effective_super, dict(effective_permissions)

    def _check_personal_key_authorization(
        self,
        spec: ApiOperationSpec,
        *,
        is_admin: bool,
        permissions: dict[str, Any],
        query: Optional[Dict[str, Any]],
        body: Any,
    ) -> Optional[str]:
        """
        按个人密钥的只读、操作白名单和实时网页权限校验操作；拒绝时返回回执。
        """
        operation_id = spec.operation_id
        if bool(self._agent_context.get("mcp_key_read_only")) and api_operation_tier(spec) is not ApiTier.READ:
            return _permission_denied(f"权限不足：当前个人 MCP API 密钥为只读模式，禁止执行操作 {operation_id}")
        raw_operations = self._agent_context.get("mcp_key_operations")
        operations = tuple(raw_operations) if isinstance(raw_operations, (list, tuple)) else None
        if not mcp_key_allows_operation(operations, operation_id):
            return _permission_denied(f"权限不足：当前个人 MCP API 密钥的操作白名单不包含 {operation_id}")
        allowed, denial_reason = authorize_web_operation(
            is_superuser=is_admin,
            permissions=normalize_web_permissions(permissions),
            operation_id=operation_id,
            media_type=self._extract_request_media_type(query=query, body=body),
        )
        return None if allowed else _permission_denied(denial_reason)

    async def _build_executor(self, spec: ApiOperationSpec, *, query: Any, body: Any) -> tuple[MoviePilotApiExecutor, Optional[str]]:
        """
        解析调用身份并构造执行器；身份或授权不通过时返回拒绝回执。

        :param spec: 当前操作规格
        :param query: 查询参数
        :param body: 请求体
        :return: ``(执行器, 拒绝回执)``；放行时回执为 None
        :raises ApiExecutionError: 身份无法解析
        """
        if self._is_personal_key_session():
            user_id, username, is_admin, permissions = await self._resolve_personal_key_identity()
            denied = self._check_personal_key_authorization(
                spec, is_admin=is_admin, permissions=permissions, query=query, body=body,
            )
            context = ApiExecutionContext(user_id=user_id, username=username, is_admin=is_admin, session_id=self._session_id)
        else:
            if not await self.is_admin_user():
                raise ApiExecutionError("MCP 业务 API 仅接受管理员集成或个人 MCP API 密钥")
            user_id, username, is_admin = await self._resolve_superuser_integration_identity()
            denied = None
            if spec.required_role is PrincipalRole.SYSTEM_ADMIN and not is_admin:
                denied = _permission_denied("该操作需要系统管理员身份")
            context = ApiExecutionContext(
                user_id=user_id,
                username=username,
                is_admin=is_admin,
                session_id=self._session_id,
                public_read_only=spec.operation_id in API_UNBOUND_READ_OPERATIONS,
            )
        if self._executor is not None:
            return self._executor, denied
        return MoviePilotApiExecutor(context=context), denied

    def _decorate_result(self, operation_id: str, result: str) -> str:
        """
        为参数拒绝补充输入合同，并把调度执行的同步回执标记为待定。
        """
        try:
            payload = json.loads(result)
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict) and payload.get("error") == "api_error" and payload.get("status_code") in {400, 422}:
            payload["operation_id"] = operation_id
            payload["message"] = f"{operation_id} 被 API 拒绝，请根据 input_contract 修正输入后重试。"
            payload["input_contract"] = self.get_operation_input_contract(operation_id)
            return json.dumps(payload, ensure_ascii=False)
        if (
            operation_id == "scheduler.run"
            and inspect_tool_result(result) is ExecutionOutcome.SUCCEEDED
            and isinstance(payload, dict)
            and payload.get("success") is True
        ):
            payload["execution_outcome"] = "pending"
            return json.dumps(payload, ensure_ascii=False)
        return result

    async def run(
        self,
        operation_id: str,
        path_params: Optional[Dict[str, Any]] = None,
        query: Optional[Dict[str, Any]] = None,
        body: Any = None,
        **kwargs: Any,
    ) -> str:
        """
        执行一个属于本级别的白名单 MoviePilot API 操作。

        :param operation_id: 稳定 API 操作标识
        :param path_params: 路径参数
        :param query: 查询参数
        :param body: JSON 请求体
        :return: 结构化业务结果或安全错误消息
        """
        spec = resolve_api_operation(operation_id)
        if spec is None:
            return json.dumps(
                {"success": False, "error": "unknown_operation", "message": f"未允许的 MoviePilot API 操作：{operation_id}"},
                ensure_ascii=False,
            )
        wrong_tier = self._wrong_tier_result(spec)
        if wrong_tier is not None:
            return wrong_tier
        kwargs.pop(CONFIRMATION_TOKEN_FIELD, None)
        try:
            body = coerce_string_body(body)
            arguments: dict[str, Any] = {"operation_id": operation_id, **kwargs}
            for field_name, field_value in (("path_params", path_params), ("query", query), ("body", body)):
                if field_value is not None:
                    arguments[field_name] = field_value
            self.canonical_arguments(arguments)
        except (TypeError, ValueError) as error:
            return self._invalid_input_result(operation_id, error)
        try:
            executor, denied = await self._build_executor(spec, query=query, body=body)
            if denied is not None:
                return denied
            result = await executor.execute(operation_id, path_params=path_params, query=query, body=body)
            return self._decorate_result(operation_id, result)
        except ApiExecutionError as error:
            failure: dict[str, Any] = {"success": False, "error": "operation_unavailable", "message": str(error)}
            if error.external_may_continue:
                failure["execution_outcome"] = "unknown"
                failure["message"] += "；操作可能已生效，请先只读核验实际状态，避免重复执行。"
            return json.dumps(failure, ensure_ascii=False)


_API_TOOL_USAGE = (
    "顶层仅允许 operation_id、path_params、query、body 与可选 confirmation_token。"
    "调用前先读取对应领域 Skill 资源，并根据错误回执中的 input_contract 修正输入。"
    "禁止任意 URL、命令、认证端点、请求头和令牌。"
)


class MoviePilotApiReadTool(MoviePilotApiTool):
    """
    只读业务 API 网关：查询媒体、订阅、下载、站点、插件等状态，不修改任何数据。
    """

    tier: ClassVar[ApiTier] = ApiTier.READ

    name: str = Field(default=API_TOOL_NAME_BY_TIER[ApiTier.READ], description="对外稳定工具名称")
    description: str = Field(
        default=(
            "调用只读的白名单 MoviePilot 业务 API（查询类操作，不修改数据）。"
            "示例：{\"operation_id\":\"media.detail\",\"path_params\":{\"media_id\":\"27205\"},"
            "\"query\":{\"media_source\":\"tmdb\",\"type_name\":\"电影\"}}；"
            "{\"operation_id\":\"subscription.execution.list\",\"query\":{\"limit\":10}}。"
            "读取包含密钥的系统配置需要二次确认。" + _API_TOOL_USAGE
        ),
        description="工具用途、输入约束和调用边界说明",
    )


class MoviePilotApiWriteTool(MoviePilotApiTool):
    """
    写入业务 API 网关：新增或修改订阅、下载、整理、配置等可恢复状态。
    """

    tier: ClassVar[ApiTier] = ApiTier.WRITE

    name: str = Field(default=API_TOOL_NAME_BY_TIER[ApiTier.WRITE], description="对外稳定工具名称")
    tags: list[str] = Field(
        default=[ToolTag.Write, ToolTag.Media, ToolTag.Subscription, ToolTag.Download, ToolTag.Site, ToolTag.Plugin],
        description="工具的能力和权限分类标签，初始化时会统一归一化",
    )
    description: str = Field(
        default=(
            "调用会修改状态的白名单 MoviePilot 业务 API（新增、更新、触发任务等可恢复写入）。"
            "声明需要确认的操作首次调用会返回 confirmation_required，"
            "核对后携带返回的 confirmation_token 以相同参数重试。" + _API_TOOL_USAGE
        ),
        description="工具用途、输入约束和调用边界说明",
    )


class MoviePilotApiDangerousTool(MoviePilotApiTool):
    """
    危险业务 API 网关：删除、重启、安装插件等不可逆或需人工恢复的操作。
    """

    tier: ClassVar[ApiTier] = ApiTier.DANGEROUS

    name: str = Field(default=API_TOOL_NAME_BY_TIER[ApiTier.DANGEROUS], description="对外稳定工具名称")
    tags: list[str] = Field(
        default=[ToolTag.Write, ToolTag.Media, ToolTag.Subscription, ToolTag.Download, ToolTag.Site, ToolTag.Plugin],
        description="工具的能力和权限分类标签，初始化时会统一归一化",
    )
    description: str = Field(
        default=(
            "调用危险的白名单 MoviePilot 业务 API（删除、重启、安装或替换插件等不可逆操作）。"
            "需要确认的操作首次调用返回 confirmation_required，"
            "必须向用户说明影响并取得同意后，携带 confirmation_token 以相同参数重试。" + _API_TOOL_USAGE
        ),
        description="工具用途、输入约束和调用边界说明",
    )


__all__ = [
    "API_TOOL_NAMES",
    "API_TOOL_NAME_BY_TIER",
    "MoviePilotApiDangerousTool",
    "MoviePilotApiInput",
    "MoviePilotApiReadTool",
    "MoviePilotApiTool",
    "MoviePilotApiWriteTool",
    "api_tool_name_for_operation",
]
