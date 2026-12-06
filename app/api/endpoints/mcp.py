"""
提供 MCP 工具发现、调用、资源读取以及流式会话的 HTTP 接入。

支持实例级全局 ``API_TOKEN``（管理员级集成）以及用户个人 ``mpm_`` MCP API 密钥：
个人密钥每次请求实时校验用户启用状态、最新网页权限与密钥级只读/分类子集/操作白名单
约束，受限密钥仅可发现和调用权限范围内的业务 API 网关工具。业务 API 网关按读 / 写 /
危险分为三个工具，需要确认的调用必须携带一次性确认令牌重试才会执行；所有暴露工具均
输出 MCP 行为注解（``annotations``），并对个人密钥调用记录脱敏审计日志。
"""

import json
from typing import Annotated, Any, Dict, List, Optional, Union

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from app.agent.policy.api import (
    API_TOOL_NAME_BY_TIER,
    API_TOOL_NAMES,
    ApiTier,
    api_operation_tier,
    resolve_api_operation,
)
from app.agent.policy.confirmation import CONFIRMATION_TOKEN_FIELD, DEFAULT_CONFIRMATION_GATE
from app.agent.resources import ResourceNotFoundError, list_resources, read_resource
from app.agent.tools.manager import ToolDefinition, moviepilot_tool_manager
from app.agent.tools.projection import filter_api_schema_for_user, project_tool_schema
from app.api.dependencies.mcpkey import McpAccessPrincipal, verify_mcp_access
from app.api.response import (
    RAW_RESPONSE_OPENAPI_KEY,
    CompatibleCountParam,
    CompatiblePageParam,
    ResponseAPIRouter,
)
from app.application.security.mcpkey import mcp_key_allows_operation
from app.domain.authorization import authorize_web_operation
from app.runtime.log import logger
from app.runtime.priority import interactive_execution
from app.runtime.version import get_app_version
from app.schemas.mcp import MCP_JSONRPC_REQUEST_SCHEMA as _SchemaMCP_JSONRPC_REQUEST_SCHEMA
from app.schemas.mcp import McpJsonRpcError as _SchemaMcpJsonRpcError
from app.schemas.mcp import McpJsonRpcResponse as _SchemaMcpJsonRpcResponse
from app.schemas.mcp import McpJsonSchema as _SchemaMcpJsonSchema
from app.schemas.mcp import McpToolInfo as _SchemaMcpToolInfo
from app.schemas.mcp import ToolCallData as _SchemaToolCallData
from app.schemas.mcp import ToolCallRequest as _SchemaToolCallRequest
from app.schemas.response import Response as _SchemaResponse

router = ResponseAPIRouter()

# MCP 协议版本
MCP_PROTOCOL_VERSIONS = ["2025-11-25", "2025-06-18", "2024-11-05"]
# 默认使用最新版本
MCP_PROTOCOL_VERSION = MCP_PROTOCOL_VERSIONS[0]
# 受限个人 MCP 密钥（非管理员、只读、分类子集或操作白名单）仅开放受实时权限约束的业务 API 网关。
MCP_NON_ADMIN_ALLOWED_TOOLS = API_TOOL_NAMES
# 只读个人密钥只开放只读网关。
MCP_READ_ONLY_ALLOWED_TOOLS = frozenset({API_TOOL_NAME_BY_TIER[ApiTier.READ]})
# 确认为纯只读且不修改外部状态的工具。
_READ_ONLY_MCP_TOOLS = frozenset({API_TOOL_NAME_BY_TIER[ApiTier.READ], "knowledge_search", "knowledge_read"})
# 可能执行破坏性写入或外部副作用的工具。
_DESTRUCTIVE_MCP_TOOLS = frozenset(
    {
        API_TOOL_NAME_BY_TIER[ApiTier.DANGEROUS],
        "database_operation",
        "downloader_operation",
        "mediaserver_operation",
    }
)

# 客户端 schema 模式：默认 full 保持完整 oneOf 合同；compact 为显式 opt-in，
# 把序列化后超出客户端压缩阈值的工具 schema 投影为顶层对象合同（见 projection 模块）。
MCP_SCHEMA_MODE_FULL = "full"
MCP_SCHEMA_MODE_COMPACT = "compact"
MCP_SCHEMA_MODES = (MCP_SCHEMA_MODE_FULL, MCP_SCHEMA_MODE_COMPACT)
MCP_SCHEMA_MODE_HEADER = "X-MCP-Schema-Mode"

MCP_JSONRPC_ERROR_RESPONSES: dict[int | str, dict[str, object]] = {
    400: {"model": _SchemaMcpJsonRpcError, "description": "JSON-RPC 请求错误"},
    401: {"model": _SchemaMcpJsonRpcError, "description": "JSON-RPC 认证失败"},
    403: {"model": _SchemaMcpJsonRpcError, "description": "JSON-RPC 访问被拒绝"},
    404: {"model": _SchemaMcpJsonRpcError, "description": "JSON-RPC 方法不存在"},
    409: {"model": _SchemaMcpJsonRpcError, "description": "JSON-RPC 请求冲突"},
    422: {"model": _SchemaMcpJsonRpcError, "description": "JSON-RPC 参数校验失败"},
    429: {"model": _SchemaMcpJsonRpcError, "description": "JSON-RPC 请求过于频繁"},
    500: {"model": _SchemaMcpJsonRpcError, "description": "JSON-RPC 内部错误"},
}


def _is_restricted_user_principal(principal: Optional[McpAccessPrincipal]) -> bool:
    """
    判断本次 MCP 调用是否属于受限个人密钥主体：非管理员、经密钥降权或声明了操作白名单。
    """
    return (
        principal is not None
        and principal.mode == "user_key"
        and (not principal.is_admin or bool(principal.operations))
    )


def _allowed_tool_names(principal: Optional[McpAccessPrincipal]) -> Optional[frozenset[str]]:
    """
    返回受限主体可见的工具名称集合；不受限时返回 None。
    """
    if not _is_restricted_user_principal(principal) or principal is None:
        return None
    return MCP_READ_ONLY_ALLOWED_TOOLS if principal.read_only else MCP_NON_ADMIN_ALLOWED_TOOLS


def _build_tool_annotations(tool_name: str) -> Dict[str, bool]:
    """
    为对外暴露的 MCP 工具生成符合规范的行为提示注解。

    :param tool_name: 对外暴露的工具名称
    :return: 包含 ``readOnlyHint``、``destructiveHint``、``idempotentHint`` 与 ``openWorldHint`` 的字典
    """
    if tool_name in _READ_ONLY_MCP_TOOLS:
        return {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True}
    if tool_name in _DESTRUCTIVE_MCP_TOOLS:
        return {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True}
    return {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True}


def _is_operation_visible_for_principal(operation_id: str, principal: McpAccessPrincipal) -> bool:
    """
    判断单个业务 API 操作对受限个人 MCP 密钥是否可见。
    """
    spec = resolve_api_operation(operation_id)
    if spec is None:
        return False
    if principal.read_only and api_operation_tier(spec) is not ApiTier.READ:
        return False
    if not mcp_key_allows_operation(principal.operations, operation_id):
        return False
    allowed, _reason = authorize_web_operation(principal.is_admin, principal.effective_permissions, operation_id)
    return allowed


def list_exposed_tools(principal: Optional[McpAccessPrincipal] = None) -> List[ToolDefinition]:
    """
    获取当前 MCP 主体可见的工具列表；受限个人密钥按实时网页权限与密钥约束裁剪。

    :param principal: 当前 MCP 认证主体；为空时默认按管理员集成视图返回
    :return: 当前主体允许发现的工具定义列表
    """
    tools: List[ToolDefinition] = moviepilot_tool_manager.list_tools()
    allowed_names = _allowed_tool_names(principal)
    if allowed_names is None or principal is None or principal.user is None:
        return tools

    active_principal = principal

    def _is_allowed(op_id: str) -> bool:
        """
        判定单个业务 API 操作对当前受限主体是否可见。
        """
        return _is_operation_visible_for_principal(op_id, active_principal)

    scoped_tools: List[ToolDefinition] = []
    for tool in tools:
        if tool.name not in allowed_names:
            continue
        input_schema = filter_api_schema_for_user(tool.input_schema, is_allowed=_is_allowed)
        if not input_schema.get("oneOf"):
            continue
        scoped_tools.append(ToolDefinition(name=tool.name, description=tool.description, input_schema=input_schema))
    return scoped_tools


def resolve_schema_mode(request: Request) -> str:
    """
    读取客户端的 schema 模式；未声明或取值不支持时保持默认 full。
    """
    raw = request.headers.get(MCP_SCHEMA_MODE_HEADER) or ""
    mode = raw.strip().lower()
    return mode if mode in MCP_SCHEMA_MODES else MCP_SCHEMA_MODE_FULL


def list_client_tools(
    schema_mode: str = MCP_SCHEMA_MODE_FULL,
    principal: Optional[McpAccessPrincipal] = None,
) -> List[ToolDefinition]:
    """
    按客户端 schema 模式与认证主体返回工具；compact 模式下投影超出客户端阈值的 schema。

    :param schema_mode: 客户端声明的 schema 模式，支持 ``full`` 与 ``compact``
    :param principal: 当前 MCP 认证主体；为空时默认按管理员集成视图返回
    :return: 适配当前客户端与身份的工具定义列表
    """
    tools = list_exposed_tools(principal)
    if schema_mode != MCP_SCHEMA_MODE_COMPACT:
        return tools

    client_tools: List[ToolDefinition] = []
    projected_names: List[str] = []
    for tool in tools:
        schema, projected = project_tool_schema(tool.input_schema)
        if not projected:
            client_tools.append(tool)
            continue
        projected_names.append(tool.name)
        client_tools.append(
            ToolDefinition(name=tool.name, description=tool.description, input_schema=schema)
        )
    if projected_names:
        logger.debug(f"MCP schema compact 投影：{', '.join(projected_names)}")
    return client_tools


def _log_personal_key_audit(
    principal: Optional[McpAccessPrincipal],
    *,
    tool_name: str,
    arguments: Dict[str, Any],
    outcome: str,
) -> None:
    """
    为个人 MCP 密钥工具调用输出脱敏结构化审计日志，绝不记录密钥明文或业务参数内容。
    """
    if principal is None or principal.mode != "user_key" or principal.user is None:
        return
    operation_id = arguments.get("operation_id") if tool_name in API_TOOL_NAMES else None
    scopes_label = ",".join(principal.scopes) if principal.scopes else "inherit"
    logger.info(
        f"MCP 个人密钥审计：key_id={principal.key_id}, user_id={principal.user.id}, "
        f"username={principal.user.name}, tool={tool_name}, operation_id={operation_id or '-'}, "
        f"read_only={principal.read_only}, scopes={scopes_label}, outcome={outcome}"
    )


def _confirmation_principal(principal: Optional[McpAccessPrincipal]) -> str:
    """
    返回确认令牌绑定的调用主体标识；个人密钥按密钥区分，管理员集成共用一个标识。
    """
    if principal is not None and principal.mode == "user_key" and principal.key_id:
        return f"user_key:{principal.key_id}"
    return "admin_integration"


def _check_confirmation(
    tool_name: str,
    arguments: Dict[str, Any],
    principal: Optional[McpAccessPrincipal],
) -> Optional[str]:
    """
    对需要二次确认的调用校验确认令牌；未确认时返回挑战回执，确认通过返回 None。

    :param tool_name: 工具名称
    :param arguments: 已移除确认令牌的调用参数
    :param principal: 当前 MCP 认证主体
    :return: 需要确认时的 JSON 回执；无需确认或确认通过时为 None
    """
    tool_instance = moviepilot_tool_manager.get_strict_tool(tool_name)
    reason_factory = getattr(tool_instance, "confirmation_reason", None)
    reason = reason_factory(arguments) if callable(reason_factory) else None
    if not reason:
        return None
    token = arguments.pop(CONFIRMATION_TOKEN_FIELD, None)
    principal_key = _confirmation_principal(principal)
    if isinstance(token, str) and DEFAULT_CONFIRMATION_GATE.consume(
        token, principal=principal_key, tool_name=tool_name, arguments=arguments,
    ):
        return None
    challenge = DEFAULT_CONFIRMATION_GATE.issue(
        principal=principal_key, tool_name=tool_name, arguments=arguments, reason=reason,
    )
    payload: Dict[str, Any] = {
        "success": False,
        "error": "confirmation_required" if token is None else "confirmation_invalid",
        "message": (
            f"该调用需要确认：{reason}。请向用户说明影响并取得同意后，"
            f"在参数中加入 {CONFIRMATION_TOKEN_FIELD} 并以完全相同的其余参数重试。"
        ),
        "tool": tool_name,
        CONFIRMATION_TOKEN_FIELD: challenge.token,
        "expires_in_seconds": challenge.expires_in_seconds,
        "execution_outcome": "not_executed",
    }
    if tool_name in API_TOOL_NAMES:
        payload["operation_id"] = arguments.get("operation_id")
    return json.dumps(payload, ensure_ascii=False)


def _key_statically_denies(
    tool_name: str,
    arguments: Dict[str, Any],
    principal: Optional[McpAccessPrincipal],
) -> bool:
    """
    判断个人密钥的只读模式或操作白名单是否必然拒绝本次业务网关调用。

    这两项与执行阶段使用同一规则且不依赖请求参数，命中时跳过确认直接交由工具拒绝，
    避免为注定无法执行的操作签发确认令牌；实时网页权限可能依赖媒体类型，仍在确认后校验。
    """
    if principal is None or principal.mode != "user_key" or tool_name not in API_TOOL_NAMES:
        return False
    spec = resolve_api_operation(str(arguments.get("operation_id") or ""))
    if spec is None:
        return False
    if principal.read_only and api_operation_tier(spec) is not ApiTier.READ:
        return True
    return not mcp_key_allows_operation(principal.operations, spec.operation_id)


async def _execute_mcp_tool(
    tool_name: str,
    arguments: Dict[str, Any],
    principal: Optional[McpAccessPrincipal] = None,
) -> str:
    """
    按当前 MCP 主体身份、权限边界与确认要求分派一次工具执行。

    :param tool_name: 请求调用的工具名称
    :param arguments: 工具参数字典
    :param principal: 当前 MCP 认证主体；为空时沿用全局管理员集成路径
    :return: 格式化后的工具结果文本
    :raises ValueError: 工具对当前主体不可见
    """
    allowed_names = _allowed_tool_names(principal)
    if allowed_names is not None and tool_name not in allowed_names:
        _log_personal_key_audit(principal, tool_name=tool_name, arguments=arguments, outcome="denied_scope")
        raise ValueError(f"工具 '{tool_name}' 未找到")

    call_arguments = dict(arguments) if isinstance(arguments, dict) else {}
    challenge = None
    if not _key_statically_denies(tool_name, call_arguments, principal):
        challenge = _check_confirmation(tool_name, call_arguments, principal)
    call_arguments.pop(CONFIRMATION_TOKEN_FIELD, None)
    if challenge is not None:
        _log_personal_key_audit(principal, tool_name=tool_name, arguments=call_arguments, outcome="confirmation_required")
        return challenge

    # 外部 Agent 的 MCP 调用属于交互式执行：宿主 API 请求继承优先级，新启动的非关键后台服务有限避让。
    with interactive_execution():
        if (
            principal is not None
            and principal.mode == "user_key"
            and principal.user is not None
            and principal.key_id is not None
            and tool_name in API_TOOL_NAMES
        ):
            result_text = await moviepilot_tool_manager.call_user_api_tool(
                tool_name=tool_name,
                user_id=principal.user.id,
                username=principal.user.name,
                owner=principal.user.notification_identity,
                is_admin=principal.is_admin,
                permissions=principal.effective_permissions,
                key_id=principal.key_id,
                arguments=call_arguments,
                read_only=principal.read_only,
                scopes=principal.scopes,
                operations=principal.operations,
            )
            outcome = "denied_permission" if '"permission_denied"' in result_text else "executed"
            _log_personal_key_audit(principal, tool_name=tool_name, arguments=call_arguments, outcome=outcome)
            return result_text

        result_text = await moviepilot_tool_manager.call_tool(tool_name, call_arguments)
        _log_personal_key_audit(principal, tool_name=tool_name, arguments=call_arguments, outcome="executed")
        return result_text


def create_jsonrpc_response(request_id: Union[str, int, None], result: Any) -> Dict[str, Any]:
    """
    创建 JSON-RPC 成功响应
    """
    response = {"jsonrpc": "2.0", "id": request_id, "result": result}
    return response


def create_jsonrpc_error(
    request_id: Union[str, int, None], code: int, message: str, data: Any = None
) -> Dict[str, Any]:
    """
    创建 JSON-RPC 错误响应
    """
    error_detail: Dict[str, object] = {"code": code, "message": message}
    error = {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": error_detail,
    }
    if data is not None:
        error_detail["data"] = data
    return error


async def _dispatch_jsonrpc_method(
    method: Any,
    params: Dict[str, Any],
    request_id: Union[str, int, None],
    schema_mode: str = MCP_SCHEMA_MODE_FULL,
    principal: Optional[McpAccessPrincipal] = None,
) -> Union[JSONResponse, Response]:
    """
    分派一个已经通过基础格式校验的 MCP JSON-RPC 方法。
    """
    if method == "initialize":
        result = await handle_initialize(params)
        return JSONResponse(content=create_jsonrpc_response(request_id, result))
    if method == "notifications/initialized":
        if request_id is None:
            return Response(status_code=204)
        return JSONResponse(
            status_code=400,
            content=create_jsonrpc_error(request_id, -32600, "initialized must be a notification"),
        )
    if method == "tools/list":
        result = await handle_tools_list(schema_mode, principal=principal)
        return JSONResponse(content=create_jsonrpc_response(request_id, result))
    if method == "tools/call":
        result = await handle_tools_call(params, principal=principal)
        return JSONResponse(content=create_jsonrpc_response(request_id, result))
    if method == "resources/list":
        return JSONResponse(content=create_jsonrpc_response(request_id, handle_resources_list()))
    if method == "resources/templates/list":
        return JSONResponse(content=create_jsonrpc_response(request_id, {"resourceTemplates": []}))
    if method == "resources/read":
        try:
            result = handle_resources_read(params)
        except ResourceNotFoundError as error:
            return JSONResponse(content=create_jsonrpc_error(request_id, -32002, "Resource not found", str(error)))
        return JSONResponse(content=create_jsonrpc_response(request_id, result))
    if method == "ping":
        return JSONResponse(content=create_jsonrpc_response(request_id, {}))
    return JSONResponse(content=create_jsonrpc_error(request_id, -32601, f"Method not found: {method}"))


@router.post(
    "",
    summary="MCP JSON-RPC 端点",
    response_model=_SchemaMcpJsonRpcResponse,
    openapi_extra={
        RAW_RESPONSE_OPENAPI_KEY: True,
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": _SchemaMCP_JSONRPC_REQUEST_SCHEMA}},
        },
    },
    responses={
        **MCP_JSONRPC_ERROR_RESPONSES,
        204: {"description": "JSON-RPC 通知已接收"},
    },
)
async def mcp_jsonrpc(
    request: Request,
    principal: Annotated[Optional[McpAccessPrincipal], Depends(verify_mcp_access)] = None,
) -> Union[JSONResponse, Response]:
    """
    MCP 标准 JSON-RPC 2.0 端点

    处理所有 MCP 协议消息（初始化、工具列表、工具调用等）
    """
    try:
        body = await request.json()
    except Exception as e:
        logger.error(f"解析请求体失败: {e}")
        return JSONResponse(
            status_code=400,
            content=create_jsonrpc_error(None, -32700, "Parse error", str(e)),
        )

    # 验证 JSON-RPC 格式
    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0":
        return JSONResponse(
            status_code=400,
            content=create_jsonrpc_error(
                body.get("id") if isinstance(body, dict) else None, -32600, "Invalid Request"
            ),
        )

    method = body.get("method")
    params = body.get("params", {})
    request_id = body.get("id")

    try:
        return await _dispatch_jsonrpc_method(
            method,
            params,
            request_id,
            schema_mode=resolve_schema_mode(request),
            principal=principal,
        )

    except ValueError as e:
        logger.warning(f"MCP 请求参数错误: {e}")
        return JSONResponse(
            status_code=400,
            content=create_jsonrpc_error(request_id, -32602, "Invalid params", str(e)),
        )
    except Exception as e:
        logger.error(f"处理 MCP 请求失败: {e}", exc_info=True)
        return JSONResponse(
            status_code=500,
            content=create_jsonrpc_error(request_id, -32603, "Internal error", str(e)),
        )


async def handle_initialize(params: Dict[str, Any]) -> Dict[str, Any]:
    """
    处理初始化请求
    """
    protocol_version = params.get("protocolVersion")
    client_info = params.get("clientInfo", {})

    logger.info(f"MCP 初始化请求: 客户端={client_info.get('name')}, 协议版本={protocol_version}")

    # 版本协商：选择客户端和服务器都支持的版本
    negotiated_version = MCP_PROTOCOL_VERSION
    if protocol_version in MCP_PROTOCOL_VERSIONS:
        # 客户端版本在支持列表中，使用客户端版本
        negotiated_version = protocol_version
        logger.info(f"使用客户端协议版本: {negotiated_version}")
    else:
        # 客户端版本不支持，使用服务器默认版本
        logger.warning(f"协议版本不匹配: 客户端={protocol_version}, 使用服务器版本={negotiated_version}")

    return {
        "protocolVersion": negotiated_version,
        "capabilities": {
            "tools": {
                # 暂不支持工具列表变更通知
                "listChanged": False
            },
            "resources": {
                "subscribe": False,
                "listChanged": False,
            },
            "logging": {},
        },
        "serverInfo": {
            "name": "MoviePilot",
            "version": get_app_version(),
            "description": "MoviePilot MCP Server - 电影自动化管理工具",
        },
        "instructions": (
            "MoviePilot MCP 服务器。业务 API 按风险分为 moviepilot_api_read / moviepilot_api_write / "
            "moviepilot_api_dangerous 三个工具；调用前先通过 resources/read 读取 "
            "moviepilot://skills/moviepilot-api/SKILL.md 等领域 Skill。需要确认的调用会返回 "
            "confirmation_required 与 confirmation_token，取得用户同意后携带令牌以相同参数重试。"
        ),
    }


def handle_resources_list() -> Dict[str, Any]:
    """
    处理资源列表请求，返回全部可公开的 Skill 与文档资源。
    """
    return {"resources": [resource.to_mcp() for resource in list_resources()]}


def handle_resources_read(params: Dict[str, Any]) -> Dict[str, Any]:
    """
    处理资源读取请求。

    :param params: JSON-RPC 参数，必须包含 ``uri``
    :return: 包含单个文本 contents 项的结果
    :raises ValueError: 缺少 uri
    :raises ResourceNotFoundError: 资源不存在或不可公开
    """
    uri = params.get("uri") if isinstance(params, dict) else None
    if not isinstance(uri, str) or not uri:
        raise ValueError("Missing resource uri")
    return {"contents": [read_resource(uri)]}


async def handle_tools_list(
    schema_mode: str = MCP_SCHEMA_MODE_FULL,
    principal: Optional[McpAccessPrincipal] = None,
) -> Dict[str, Any]:
    """
    处理工具列表请求（默认完整合同；compact 模式按客户端预算投影；个人密钥按实时权限裁剪）
    """
    tools = list_client_tools(schema_mode, principal=principal)

    # 转换为 MCP 工具格式并附带行为提示注解
    mcp_tools = []
    for tool in tools:
        mcp_tool = {
            "name": tool.name,
            "description": tool.description,
            "inputSchema": tool.input_schema,
            "annotations": _build_tool_annotations(tool.name),
        }
        mcp_tools.append(mcp_tool)

    return {"tools": mcp_tools}


async def handle_tools_call(
    params: Dict[str, Any],
    principal: Optional[McpAccessPrincipal] = None,
) -> Dict[str, Any]:
    """
    处理工具调用请求
    """
    tool_name = params.get("name")
    arguments = params.get("arguments", {})

    if not tool_name:
        raise ValueError("Missing tool name")

    try:
        result_text = await _execute_mcp_tool(tool_name, arguments, principal=principal)
        return {"content": [{"type": "text", "text": result_text}]}
    except Exception as e:
        logger.error(f"工具调用失败: {tool_name}, 错误: {e}", exc_info=True)
        return {
            "content": [{"type": "text", "text": f"错误: {str(e)}"}],
            "isError": True,
        }


@router.delete(
    "",
    summary="终止 MCP 会话",
    status_code=204,
    response_class=Response,
    response_model=None,
    responses={
        **MCP_JSONRPC_ERROR_RESPONSES,
        204: {"description": "MCP 会话已终止"},
    },
)
async def delete_mcp_session(
    _principal: Annotated[McpAccessPrincipal, Depends(verify_mcp_access)],
) -> Union[JSONResponse, Response]:
    """
    终止 MCP 会话（无状态模式下仅返回成功）
    """
    return Response(status_code=204)


# HTTP 工具管理端点
@router.get(
    "/tools",
    summary="列出所有可用工具",
    response_model=List[_SchemaMcpToolInfo],
)
async def list_tools(
    principal: Annotated[McpAccessPrincipal, Depends(verify_mcp_access)],
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> Any:
    """
    获取当前主体可用的工具列表

    返回每个工具的名称、描述、行为注解和参数定义
    """
    try:
        # 获取当前主体可见的工具定义
        tools = list_exposed_tools(principal)

        # 转换为字典格式
        tools_list = []
        for tool in tools:
            tool_dict = {
                "name": tool.name,
                "description": tool.description,
                "inputSchema": tool.input_schema,
                "annotations": _build_tool_annotations(tool.name),
            }
            tools_list.append(tool_dict)

        return tools_list
    except Exception as e:
        logger.error(f"获取工具列表失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"获取工具列表失败: {str(e)}")


@router.post(
    "/tools/call",
    summary="调用工具",
    response_model=_SchemaResponse[_SchemaToolCallData],
)
async def call_tool(
    request: _SchemaToolCallRequest,
    principal: Annotated[McpAccessPrincipal, Depends(verify_mcp_access)],
) -> Any:
    """
    调用对当前主体开放的指定工具。

    :param request: 工具名称和对应参数
    :param principal: 已通过 MCP 认证的调用主体
    :return: 工具执行结果；工具不可见、不存在或执行异常时返回失败响应
    """
    try:
        result_text = await _execute_mcp_tool(request.tool_name, request.arguments, principal=principal)

        return _SchemaResponse(
            success=True,
            data=_SchemaToolCallData(result=result_text),
        )
    except Exception as e:
        logger.error(f"调用工具 {request.tool_name} 失败: {e}", exc_info=True)
        return _SchemaResponse(success=False, message="调用工具失败")


@router.get(
    "/tools/{tool_name}",
    summary="获取工具详情",
    response_model=_SchemaMcpToolInfo,
)
async def get_tool_info(
    tool_name: str,
    principal: Annotated[McpAccessPrincipal, Depends(verify_mcp_access)],
) -> Any:
    """
    获取对当前主体开放工具的详细信息。

    :param tool_name: 工具登记名称
    :param principal: 已验证的 MCP 调用主体
    :return: 工具名称、中文描述、行为注解和输入 Schema
    :raises HTTPException: 工具不存在或无权查看时为 404，读取失败时为 500
    """
    try:
        # 获取当前主体可见工具
        tools = list_exposed_tools(principal)

        # 查找指定工具
        for tool in tools:
            if tool.name == tool_name:
                return {
                    "name": tool.name,
                    "description": tool.description,
                    "inputSchema": tool.input_schema,
                    "annotations": _build_tool_annotations(tool.name),
                }

        raise HTTPException(status_code=404, detail=f"工具 '{tool_name}' 未找到")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取工具信息失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"获取工具信息失败: {str(e)}")


@router.get(
    "/tools/{tool_name}/schema",
    summary="获取工具参数Schema",
    response_model=_SchemaMcpJsonSchema,
)
async def get_tool_schema(
    tool_name: str,
    principal: Annotated[McpAccessPrincipal, Depends(verify_mcp_access)],
) -> Any:
    """
    读取对当前主体开放工具的输入 JSON Schema。

    :param tool_name: 工具登记名称
    :param principal: 已验证的 MCP 调用主体
    :return: 工具输入 Schema
    :raises HTTPException: 工具不存在或无权查看时为 404，读取失败时为 500
    """
    try:
        # 获取当前主体可见工具
        tools = list_exposed_tools(principal)

        # 查找指定工具
        for tool in tools:
            if tool.name == tool_name:
                return tool.input_schema

        raise HTTPException(status_code=404, detail=f"工具 '{tool_name}' 未找到")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取工具Schema失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"获取工具Schema失败: {str(e)}")
