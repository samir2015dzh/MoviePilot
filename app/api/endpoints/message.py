"""
提供消息历史与通知回调接口。
"""

from __future__ import annotations

import time
from typing import Annotated, Any, List, Optional, Union

from fastapi import Depends, Request
from starlette.responses import PlainTextResponse

from app.adapters.external.wechat import WXBizMsgCrypt
from app.adapters.web.security.access import verify_apitoken, verify_token
from app.api.context import get_background_task_registry, resolve_background_task_registry
from app.api.dependencies.auth import get_current_active_superuser, get_current_active_user
from app.api.dependencies.message import get_message_query_service
from app.api.principal import ApiPrincipal
from app.api.response import (
    CompatibleCountParam,
    CompatiblePageParam,
    PositiveCountParam,
    PositivePageParam,
    ResponseAPIRouter,
)
from app.application import commands as command_application
from app.application.configuration import (
    get_configured_system_config,
)
from app.application.messaging.message import MessageQueryService, MessageViewer
from app.application.notification import get_notification_configs, get_user_notification_types
from app.chain.message import MessageChain
from app.runtime.events import eventmanager
from app.runtime.log import logger
from app.runtime.tasks import TaskRegistry
from app.schemas.message import CommandInfo as _SchemaCommandInfo
from app.schemas.message import CommandRunData as _SchemaCommandRunData
from app.schemas.message import CommandRunRequest as _SchemaCommandRunRequest
from app.schemas.message import MessageClearBefore as _SchemaMessageClearBefore
from app.schemas.message import MessageClearData as _SchemaMessageClearData
from app.schemas.message import MessageClearScope as _SchemaMessageClearScope
from app.schemas.message import MessageHistoryItem as _SchemaMessageHistoryItem
from app.schemas.response import Response as _SchemaResponse
from app.schemas.token import TokenPayload as _SchemaTokenPayload
from app.schemas.types import NotificationChannel, SystemConfigKey

router = ResponseAPIRouter()

def _message_viewer(token_data: _SchemaTokenPayload) -> MessageViewer:
    """
    把访问令牌载荷转换为消息读取主体。

    :param token_data: 已验证的访问令牌载荷
    :return: 用于确定可见范围的读取主体
    """
    super_user = bool(token_data.super_user)
    return MessageViewer(
        super_user=super_user,
        userid=str(token_data.sub or ""),
        visible_mtypes=None if super_user else get_user_notification_types(),
    )


def _normalize_notification_clear_timestamp(value: Any) -> int:
    """
    规范化通知清理时间戳。
    """
    try:
        normalized_value = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return normalized_value if normalized_value > 0 else 0


def _get_notification_clear_before() -> _SchemaMessageClearBefore:
    """
    读取通知中心清理时间配置。
    """
    value = get_configured_system_config().get(SystemConfigKey.NotificationClearBefore)
    if isinstance(value, dict):
        return _SchemaMessageClearBefore(
            all=_normalize_notification_clear_timestamp(value.get("all")),
            system=_normalize_notification_clear_timestamp(value.get("system")),
            media=_normalize_notification_clear_timestamp(value.get("media")),
        )
    return _SchemaMessageClearBefore(
        all=_normalize_notification_clear_timestamp(value),
    )


def _format_notification_clear_time(value: int) -> Optional[str]:
    """
    将清理时间戳转换为消息表使用的时间字符串。
    """
    if not value:
        return None
    timestamp = value / 1000 if value > 10000000000 else value
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(timestamp))


def start_message_chain(body: Any, form: Any, args: Any) -> None:
    """
    启动链式任务
    """
    MessageChain().process(body=body, form=form, args=args)


@router.post("/", summary="接收用户消息", response_model=_SchemaResponse[None])
async def user_message(
    task_registry: Annotated[TaskRegistry, Depends(get_background_task_registry)],
    request: Request,
    _: _SchemaTokenPayload = Depends(verify_apitoken),
) -> _SchemaResponse[None]:
    """
    用户消息响应；推荐通过 X-API-KEY 请求头传递 API_TOKEN，查询参数 token 仅保留兼容。
    """
    body = await request.body()
    form = await request.form()
    args = request.query_params
    source = args.get("source")
    content_type = request.headers.get("content-type") or ""
    body_text = body.decode("utf-8", errors="replace")
    image_markers = [
        marker
        for marker in (
            '"photo"',
            '"document"',
            '"files"',
            '"attachments"',
            '"url_private"',
            '"image/"',
            '"image_url"',
        )
        if marker in body_text
    ]
    logger.info(
        "消息入口收到请求: source=%s, content_type=%s, body_bytes=%s, form_keys=%s, image_markers=%s",
        source,
        content_type,
        len(body),
        list(form.keys()) if form else [],
        image_markers,
    )
    resolve_background_task_registry(task_registry).create_sync(
        start_message_chain, body, form, args, owner="api.message.user"
    )
    return _SchemaResponse(success=True)


@router.post("/web", summary="接收WEB消息", response_model=_SchemaResponse[None])
async def web_message(
    request: Request,
    text: Optional[str] = None,
    current_user: ApiPrincipal = Depends(get_current_active_user),
) -> _SchemaResponse[None]:
    """
    接收并处理当前登录用户的 WEB 消息，按真实登录用户身份绑定权限。
    """
    images = None
    content_type = request.headers.get("content-type") or ""
    if "application/json" in content_type:
        try:
            payload = await request.json()
        except Exception:
            payload = None
        if isinstance(payload, dict):
            text = payload.get("text", text)
            image = payload.get("image")
            images = payload.get("images")
            if image:
                if isinstance(images, list):
                    images = [*images, image]
                else:
                    images = [image]
            elif isinstance(images, str):
                images = [images]

    MessageChain().handle_message(
        channel=NotificationChannel.Web,
        source=current_user.name,
        userid=str(current_user.id),
        username=current_user.name,
        text=text or "",
        images=images,
        is_channel_admin=bool(current_user.is_superuser),
    )
    return _SchemaResponse(success=True)


@router.get(
    "/web",
    summary="获取消息历史（兼容入口）",
    response_model=List[_SchemaMessageHistoryItem],
    deprecated=True,
)
@router.get(
    "/history",
    summary="获取消息历史",
    response_model=List[_SchemaMessageHistoryItem],
)
async def get_message_history(
    token_data: _SchemaTokenPayload = Depends(verify_token),
    service: MessageQueryService = Depends(get_message_query_service),
    page: PositivePageParam = 1,
    count: PositiveCountParam = 20,
) -> List[_SchemaMessageHistoryItem]:
    """
    分页获取消息历史记录，包含接收消息与发送通知。

    超级用户返回全部记录；其他用户只返回发送范围为全部用户的通知，以及本人产生的记录。

    旧路径 GET /api/v1/message/web 作为兼容入口保留相同行为；仅查询系统已发送通知时使用 GET /api/v1/message/notification。

    :param token_data: 已验证的访问令牌载荷，用于确定可见范围
    :param service: 消息历史查询服务
    :param page: 页码，从 1 开始，最小为 1；直接调用传入 None 时默认第 1 页
    :param count: 每页最多返回条数，最小为 1；直接调用传入 None 时默认 20 条
    :return: 按登记时间和主键倒序排列的消息历史列表
    """
    messages = await service.list_history(
        page=page if page is not None else 1,
        count=count if count is not None else 20,
        viewer=_message_viewer(token_data),
    )
    return [_SchemaMessageHistoryItem(**message) for message in messages]


@router.get("/notification", summary="获取通知消息", response_model=List[_SchemaMessageHistoryItem])
async def get_notification_message(
    token_data: _SchemaTokenPayload = Depends(verify_token),
    service: MessageQueryService = Depends(get_message_query_service),
    page: PositivePageParam = 1,
    count: PositiveCountParam = 20,
) -> List[_SchemaMessageHistoryItem]:
    """
    获取清理水位之后系统发送的通知消息列表，仅包含发送方向（action=1）记录。

    超级用户返回全部通知；其他用户只返回发送范围为全部用户的通知，以及本人产生的记录。

    :param token_data: 已验证的访问令牌载荷，用于确定可见范围
    :param service: 消息历史查询服务
    :param page: 页码，从 1 开始，最小为 1；直接调用传入 None 时默认第 1 页
    :param count: 每页最多返回条数，最小为 1；直接调用传入 None 时默认 20 条
    :return: 按登记时间和主键倒序排列的系统通知消息列表
    """
    clear_before = _get_notification_clear_before()
    messages = await service.list_notifications(
        page=page if page is not None else 1,
        count=count if count is not None else 20,
        all_clear_before=_format_notification_clear_time(clear_before.all),
        system_clear_before=_format_notification_clear_time(clear_before.system),
        media_clear_before=_format_notification_clear_time(clear_before.media),
        viewer=_message_viewer(token_data),
    )
    return [_SchemaMessageHistoryItem(**message) for message in messages]


@router.delete(
    "/notification",
    summary="清理通知消息",
    response_model=_SchemaResponse[_SchemaMessageClearData],
)
async def clear_notification_message(
    scope: _SchemaMessageClearScope = _SchemaMessageClearScope.All,
    _: Any = Depends(get_current_active_superuser),
) -> _SchemaResponse[dict[str, Any]]:
    """
    记录通知中心清理时间，后续通知历史查询会在服务端过滤。
    """
    clear_before = _get_notification_clear_before()
    value = clear_before.model_dump()
    value[scope.value] = int(time.time() * 1000)
    await get_configured_system_config().async_set(SystemConfigKey.NotificationClearBefore, value)
    return _SchemaResponse(success=True, data={"clear_before": value})


def wechat_verify(
    echostr: str,
    msg_signature: str,
    timestamp: Union[str, int],
    nonce: str,
    source: Optional[str] = None,
) -> Any:
    """
    微信验证响应
    """
    # 获取服务配置
    client_configs = get_notification_configs(include_disabled=True)
    if not client_configs:
        return "未找到对应的消息配置"
    client_config = next(
        (
            config
            for config in client_configs
            if config.type == "wechat"
            and config.enabled
            and (config.config or {}).get("WECHAT_MODE", "app") != "bot"
            and (not source or config.name == source)
        ),
        None,
    )
    if not client_config:
        return "未找到对应的消息配置"
    config = client_config.config or {}
    try:
        wxcpt = WXBizMsgCrypt(
            sToken=config.get("WECHAT_TOKEN"),
            sEncodingAESKey=config.get("WECHAT_ENCODING_AESKEY"),
            sReceiveId=config.get("WECHAT_CORPID"),
        )
        ret, sEchoStr = wxcpt.VerifyURL(
            sMsgSignature=msg_signature,
            sTimeStamp=timestamp,
            sNonce=nonce,
            sEchoStr=echostr,
        )
        if ret == 0:
            # 验证URL成功，将sEchoStr返回给企业号
            return PlainTextResponse(sEchoStr)
        return "微信验证失败"
    except Exception as err:
        logger.error(f"微信请求验证失败: {str(err)}", exc_info=True)
        return "消息验证失败，请稍后重试"


@router.get(
    "/",
    summary="回调请求验证",
    response_model=None,
    responses={
        200: {
            "description": "消息平台原生验证响应",
            "content": {
                "text/plain": {"schema": {"type": "string"}},
            },
        }
    },
)
def incoming_verify(
    token: Optional[str] = None,
    echostr: Optional[str] = None,
    msg_signature: Optional[str] = None,
    timestamp: Optional[Union[str, int]] = None,
    nonce: Optional[str] = None,
    source: Optional[str] = None,
    _: _SchemaTokenPayload = Depends(verify_apitoken),
) -> Any:
    """
    企业微信回调地址验证响应
    """
    logger.info(
        f"收到验证请求: echostr={echostr}, "
        f"msg_signature={msg_signature}, timestamp={timestamp}, nonce={nonce}"
    )
    if echostr and msg_signature and timestamp and nonce:
        return wechat_verify(echostr, msg_signature, timestamp, nonce, source)
    return "缺少微信回调验证参数"


@router.get(
    "/commands",
    summary="获取可用斜杠命令",
    response_model=_SchemaResponse[list[_SchemaCommandInfo]],
)
async def list_commands(
    _: ApiPrincipal = Depends(get_current_active_superuser),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> _SchemaResponse[list[dict[str, Any]]]:
    """
    获取当前已注册且可展示的斜杠命令，仅限超级管理员。

    :return: 按分类排序的命令列表
    """
    return _SchemaResponse(success=True, data=command_application.build_command_items())


@router.post(
    "/commands/run",
    summary="执行斜杠命令",
    response_model=_SchemaResponse[_SchemaCommandRunData],
)
async def run_command(
    payload: _SchemaCommandRunRequest,
    _: ApiPrincipal = Depends(get_current_active_superuser),
) -> _SchemaResponse[Any]:
    """
    触发已注册的斜杠命令；命令异步执行，回执不指定渠道收件人。

    :param payload: 包含命令及参数的请求正文
    :return: 命令触发结果；命令为空或未注册时返回失败信息
    """
    try:
        data = command_application.dispatch_command(
            payload.command,
            user_id=None,
            publish_event=eventmanager.send_event,
        )
    except ValueError as error:
        return _SchemaResponse(success=False, message=str(error))
    return _SchemaResponse(success=True, message=data.get("message") or "", data=data)
