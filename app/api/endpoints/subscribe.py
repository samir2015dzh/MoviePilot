"""
提供订阅查询、创建、修改和控制接口。
"""

from datetime import date
from typing import Annotated, Any, List, Optional

from fastapi import Depends, Header, HTTPException, Query, Request, Response

from app.adapters.web.security.access import (
    validate_api_credential_identity,
    verify_apitoken,
)
from app.api.context import (
    get_background_task_registry,
    get_sync_subscription_repository,
    resolve_background_task_registry,
)
from app.api.dependencies.auth import (
    get_current_active_user,
    get_current_active_user_async,
)
from app.api.dependencies.subscription import (
    get_delete_subscribe_command,
    get_delete_subscriptions_by_identity_command,
    get_subscription_execution_status_service,
    get_subscription_mutation_service,
    get_subscription_query_service,
)
from app.api.endpoints.submaintenance import (
    check_subscribes,
    refresh_subscribes,
    reset_subscribes,
    search_subscribe,
    search_subscribes,
)
from app.api.endpoints.submaintenance import (
    router as subscribe_maintenance_router,
)
from app.api.principal import ApiPrincipal
from app.api.response import (
    COLLECTION_TOTAL_HEADER,
    COLLECTION_TOTAL_OPENAPI_KEY,
    CompatibleCountParam,
    CompatiblePageParam,
    PositiveCountParam,
    PositivePageParam,
    ResponseAPIRouter,
    resolve_compatible_pagination,
)
from app.application.configuration import (
    get_api_runtime_config_snapshot,
)
from app.application.subscription.contract import (
    SubscriptionIdentity,
    SubscriptionIdentityConflictError,
    SubscriptionQueryPort,
)
from app.application.subscription.delete import (
    DeleteSubscribeCommand,
    SubscribeDeletionActor,
)
from app.application.subscription.identity import (
    DeleteSubscriptionsByIdentityCommand,
)
from app.application.subscription.mutation import (
    SubscriptionActor,
    SubscriptionMutationService,
)
from app.application.subscription.query import SubscriptionQueryService
from app.application.subscription.status import SubscriptionExecutionStatusService
from app.chain.subscribe.calendar import SubscribeCalendarChain
from app.chain.subscribe.facade import SubscribeChain
from app.domain.metainfo import MetaInfo
from app.runtime.execution import run_in_threadpool
from app.runtime.log import logger
from app.runtime.tasks import TaskRegistry
from app.schemas.calendar import SubscribeCalendarPage as _SchemaSubscribeCalendarPage
from app.schemas.common import IdData as _SchemaIdData
from app.schemas.media import normalize_media_source, resolve_media_identity
from app.schemas.response import Response as _SchemaResponse
from app.schemas.subscribe import SubscrbieInfo as _SchemaSubscrbieInfo
from app.schemas.subscribe import Subscribe as _SchemaSubscribe
from app.schemas.subscribe import SubscribeDeletionResult as _SchemaSubscribeDeletionResult
from app.schemas.subscribe import SubscriptionExecutionStatus as _SchemaSubscriptionExecutionStatus
from app.schemas.types import (
    MediaSource,
    MediaType,
)

router = ResponseAPIRouter()
router.routes.extend(subscribe_maintenance_router.routes)

__all__ = [
    "check_subscribes",
    "refresh_subscribes",
    "reset_subscribes",
    "search_subscribe",
    "search_subscribes",
]


def _public_subscription_message(message: Optional[object]) -> str:
    """
    延迟加载订阅错误转换器，避免启动阶段增加宿主模块。
    """
    from app.runtime.errors import public_error_message

    return public_error_message(message, context="subscription")


async def _attach_execution_status(
    subscribes: list[_SchemaSubscribe],
    status_service: object,
) -> list[_SchemaSubscribe]:
    """
    批量附加当前执行状态，保持无执行记录时的旧响应形状。
    """
    loader = getattr(status_service, "for_subscriptions", None)
    if not callable(loader):
        return subscribes
    statuses = await loader(tuple(item.id for item in subscribes if item.id is not None))
    for subscribe in subscribes:
        if subscribe.id is not None and (status := statuses.get(subscribe.id)) is not None:
            subscribe.execution_status = _SchemaSubscriptionExecutionStatus.model_validate(status)
    return subscribes


def start_subscribe_add(
    title: str,
    year: str,
    mtype: MediaType,
    media_source: MediaSource,
    media_id: str,
    season: int,
    username: str,
) -> None:
    """
    启动订阅任务
    """
    SubscribeChain().add(
        title=title,
        year=year,
        mtype=mtype,
        media_source=media_source,
        media_id=media_id,
        season=season,
        username=username,
    )


def build_subscribe_event_payload(subscribe: Any) -> dict[str, Any]:
    """
    从 ORM 已加载字段构造订阅事件快照，避免异步接口里属性懒加载触发隐式 IO。
    """
    payload = subscribe.to_dict()
    return payload if isinstance(payload, dict) else {}


def can_access_subscribe(subscribe: Any, current_user: ApiPrincipal) -> bool:
    """
    判断当前用户是否可访问订阅及其历史记录。

    超级用户拥有全局订阅管理能力；普通用户只能访问 username 精确匹配自己的订阅。
    空 username 表示无法归属的 legacy 订阅，只能由超级用户管理。
    """
    if not subscribe:
        return False
    if current_user.is_superuser:
        return True
    username = subscribe.username
    return bool(username) and username == current_user.name


def select_accessible_subscribe(subscribes: List[Any], current_user: ApiPrincipal) -> Any:
    """
    从候选订阅中选择当前用户可访问的第一条记录。
    """
    for subscribe in subscribes or []:
        if can_access_subscribe(subscribe, current_user):
            return subscribe
    return None


@router.get(
    "/",
    summary="查询所有订阅",
    response_model=List[_SchemaSubscribe],
    openapi_extra={COLLECTION_TOTAL_OPENAPI_KEY: True},
)
async def read_subscribes(
    response: Response = None,  # type: ignore[assignment]
    query: SubscriptionQueryService = Depends(get_subscription_query_service),
    status_service: SubscriptionExecutionStatusService = Depends(get_subscription_execution_status_service),
    current_user: ApiPrincipal = Depends(get_current_active_user_async),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> Any:
    """
    查询所有订阅
    """
    username = None if current_user.is_superuser else current_user.name
    page, count = resolve_compatible_pagination(page, count)
    if response is not None:
        response.headers[COLLECTION_TOTAL_HEADER] = str(await query.count_public(username))
    subscribes = await query.list_public(username, page=page, count=count)
    return await _attach_execution_status(subscribes, status_service)


@router.get("/calendar", summary="查询日期窗口内的订阅日历", response_model=_SchemaSubscribeCalendarPage)
async def subscribe_calendar(
    request: Request,
    start: Annotated[date, Query(description="开始日期（包含），格式 YYYY-MM-DD")],
    end: Annotated[date, Query(description="结束日期（不包含），窗口最多 93 天")],
    page: Annotated[int, Query(ge=1, description="从 1 开始的页码")] = 1,
    count: Annotated[int, Query(ge=1, le=200, description="每页最多返回的日历条目数")] = 50,
    query: SubscriptionQueryService = Depends(get_subscription_query_service),
    current_user: ApiPrincipal = Depends(get_current_active_user_async),
) -> _SchemaSubscribeCalendarPage:
    """
    只返回指定播出日期内的精简日历事件，避免客户端逐订阅查询所有季集详情。

    :param start: 日期窗口开始，包含当天
    :param request: 用于探测翻月或离开页面后断开的旧请求
    :param end: 日期窗口结束，不包含当天，跨度不超过 93 天
    :param page: 从 1 开始的页码
    :param count: 每页条目上限，最多 200 条
    :param query: 注入的订阅查询服务
    :param current_user: 当前登录用户，普通用户仅可查询自己的订阅
    :return: 按真实播出日期排序的精简日历条目与窗口总数
    """
    if not 0 < (end - start).days <= 93:
        raise HTTPException(status_code=422, detail="日历日期窗口必须大于 0 且不超过 93 天")
    username = None if current_user.is_superuser else current_user.name
    subscribes = await query.list_public(username)
    return await SubscribeCalendarChain().window(subscribes, start, end, page, count, request.is_disconnected)


@router.get(
    "/list",
    summary="查询所有订阅（API_TOKEN）",
    response_model=List[_SchemaSubscribe],
    openapi_extra={COLLECTION_TOTAL_OPENAPI_KEY: True},
)
async def list_subscribes(
    _: Annotated[str, Depends(verify_apitoken)],
    response: Response = None,  # type: ignore[assignment]
    query: SubscriptionQueryService = Depends(get_subscription_query_service),
    status_service: SubscriptionExecutionStatusService = Depends(get_subscription_execution_status_service),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> Any:
    """
    通过 API_TOKEN 及当前管理员身份校验后查询全部用户的订阅。

    认证依赖必须放在最外层 Annotated 中，避免被可空联合类型隐藏。

    :param _: 由 ?token= 或 X-API-KEY 传入并已通过校验的凭据
    :return: 按可选分页返回的订阅列表
    """
    page, count = resolve_compatible_pagination(page, count)
    if response is not None:
        response.headers[COLLECTION_TOTAL_HEADER] = str(await query.count_public())
    subscribes = await query.list_public(page=page, count=count)
    return await _attach_execution_status(subscribes, status_service)


@router.post(
    "/",
    summary="新增订阅",
    response_model=_SchemaResponse[_SchemaIdData],
)
async def create_subscribe(
    *,
    subscribe_in: _SchemaSubscribe,
    current_user: ApiPrincipal = Depends(get_current_active_user_async),
) -> _SchemaResponse[dict[str, Any]]:
    """
    新增订阅
    """
    # 类型转换
    if subscribe_in.type and str(subscribe_in.type).strip():
        raw_type = str(subscribe_in.type).strip()
        mtype = MediaType.from_agent(raw_type)
        if mtype is None:
            try:
                mtype = MediaType(raw_type)
            except ValueError:
                return _SchemaResponse(
                    success=False,
                    message=f"订阅媒体类型无效：{raw_type}",
                )
    else:
        mtype = None
    # 非 TMDB 来源的标题可能自带季标记，入库前统一拆分。
    if normalize_media_source(subscribe_in.media_source) not in (None, MediaSource.TMDB):
        meta = MetaInfo(subscribe_in.name or "")
        subscribe_in.name = meta.name
        if subscribe_in.season is None:
            subscribe_in.season = meta.begin_season
    # 空标题由订阅识别链按显式媒体身份补全，但调用契约始终使用字符串。
    title = subscribe_in.name or ""
    subscribe_dict = subscribe_in.to_public_write_payload()
    identity_fields = {"media_source", "media_id"}.intersection(subscribe_in.model_fields_set)
    if identity_fields:
        media_source, media_id = resolve_media_identity(
            media_source=subscribe_in.media_source,
            media_id=subscribe_in.media_id,
        )
        if media_source and media_id:
            subscribe_dict["media_source"] = media_source
            subscribe_dict["media_id"] = media_id
        elif subscribe_in.media_source is None and subscribe_in.media_id is None:
            # 完整空对表示订阅暂无可用身份，与只提交其中一个字段语义不同。
            subscribe_dict["media_source"] = None
            subscribe_dict["media_id"] = None
        else:
            return _SchemaResponse(
                success=False,
                message="新增订阅时必须同时提供有效的 media_source 和 media_id",
            )
    subscribe_dict["username"] = current_user.name
    sid, message = await SubscribeChain().async_add(
        mtype=mtype,
        title=title,
        exist_ok=True,
        owner_scope=not current_user.is_superuser,
        **subscribe_dict,
    )
    return _SchemaResponse(
        success=bool(sid),
        message=(_public_subscription_message(message) if message else ""),
        data={"id": sid},
    )


def _sanitize_subscribe_core_fields(
    subscribe_dict: dict[str, Any],
    subscribe: Any,
) -> Optional[str]:
    """
    保护订阅的核心 name / type 字段不被局部编辑误传空白清空，并归一化英文媒体类型。

    :return: 校验失败时返回中文错误信息，通过返回 None
    """
    if "name" in subscribe_dict and not str(subscribe_dict.get("name") or "").strip():
        if getattr(subscribe, "name", None):
            subscribe_dict["name"] = subscribe.name
        else:
            subscribe_dict.pop("name", None)
    if "type" not in subscribe_dict:
        return None
    raw_type = str(subscribe_dict.get("type") or "").strip()
    if not raw_type:
        if getattr(subscribe, "type", None):
            subscribe_dict["type"] = subscribe.type
        else:
            subscribe_dict.pop("type", None)
        return None
    normalized_type = MediaType.from_agent(raw_type)
    if normalized_type is None:
        try:
            normalized_type = MediaType(raw_type)
        except ValueError:
            return f"订阅媒体类型无效：{raw_type}"
    subscribe_dict["type"] = normalized_type.value
    return None


@router.put("/", summary="更新订阅", response_model=_SchemaResponse[None])
async def update_subscribe(
    *,
    subscribe_in: _SchemaSubscribe,
    mutation: SubscriptionMutationService = Depends(get_subscription_mutation_service),
    current_user: ApiPrincipal = Depends(get_current_active_user_async),
) -> Any:
    """
    更新订阅信息
    """
    actor = SubscriptionActor(
        name=current_user.name,
        is_superuser=current_user.is_superuser,
    )
    if subscribe_in.id is None:
        return _SchemaResponse(success=False, message="订阅不存在")
    subscribe_id = subscribe_in.id
    subscribe = await mutation.get_accessible(subscribe_id, actor)
    if not subscribe:
        return _SchemaResponse(success=False, message="订阅不存在")
    subscribe_dict = subscribe_in.to_public_write_payload(exclude_unset=True)
    if core_error := _sanitize_subscribe_core_fields(subscribe_dict, subscribe):
        return _SchemaResponse(success=False, message=core_error)
    identity_fields = {"media_source", "media_id"}.intersection(subscribe_in.model_fields_set)
    if identity_fields:
        media_source, media_id = resolve_media_identity(
            media_source=subscribe_in.media_source,
            media_id=subscribe_in.media_id,
        )
        if media_source and media_id:
            subscribe_dict["media_source"] = media_source
            subscribe_dict["media_id"] = media_id
        elif subscribe_in.media_source is None and subscribe_in.media_id is None:
            # 只有两个身份键都显式为空时才清空；全部省略则保留存量身份。
            subscribe_dict["media_source"] = None
            subscribe_dict["media_id"] = None
        else:
            return _SchemaResponse(
                success=False,
                message="更新媒体身份时必须同时提供有效的 media_source 和 media_id",
            )
    subscribe_dict["username"] = subscribe.username
    total_episode_updated = "total_episode" in subscribe_in.model_fields_set
    if (
        total_episode_updated
        and subscribe_in.total_episode
        and subscribe_in.total_episode > (subscribe.total_episode or 0)
    ):
        # 扩大目标范围时，新增加的集数尚无下载事实，应同步计入缺失集数。
        subscribe_dict["lack_episode"] = (subscribe.lack_episode or 0) + (
            subscribe_in.total_episode - (subscribe.total_episode or 0)
        )
    # 是否手动修改过总集数
    if total_episode_updated and subscribe_in.total_episode != subscribe.total_episode:
        subscribe_dict["manual_total_episode"] = 1
    # 更新到数据库
    try:
        change = await mutation.update(
            subscribe_id,
            subscribe_dict,
            actor,
            existing=subscribe,
        )
    except SubscriptionIdentityConflictError:
        return _SchemaResponse(success=False, message="目标媒体身份已有订阅，当前修改已取消")
    except ValueError as error:
        logger.error(f"订阅分类设置无效：{error}", exc_info=True)
        return _SchemaResponse(
            success=False,
            message="订阅分类设置无效，请重新选择分类后重试",
        )
    if not change:
        return _SchemaResponse(success=False, message="订阅不存在")
    return _SchemaResponse(success=True)


@router.put("/status/{subid}", summary="更新订阅状态", response_model=_SchemaResponse[None])
async def update_subscribe_status(
    subid: int,
    state: str,
    mutation: SubscriptionMutationService = Depends(get_subscription_mutation_service),
    current_user: ApiPrincipal = Depends(get_current_active_user_async),
) -> Any:
    """
    更新订阅状态
    """
    valid_states = ["R", "P", "S"]
    if state not in valid_states:
        return _SchemaResponse(success=False, message="无效的订阅状态")
    actor = SubscriptionActor(
        name=current_user.name,
        is_superuser=current_user.is_superuser,
    )
    change = await mutation.update_status(subid, state, actor)
    if not change:
        return _SchemaResponse(success=False, message="订阅不存在")
    return _SchemaResponse(success=True)


@router.get("/media/{media_id}", summary="查询订阅", response_model=_SchemaSubscribe)
async def subscribe_media_identity(
    media_id: str,
    media_source: MediaSource,
    season: Optional[int] = None,
    title: Optional[str] = None,
    year: Optional[str] = None,
    mtype: Optional[MediaType] = None,
    episode_group: Optional[str] = None,
    query: SubscriptionQueryService = Depends(get_subscription_query_service),
    current_user: ApiPrincipal = Depends(get_current_active_user_async),
) -> Any:
    """
    按原生身份、共同 TMDB 身份依次查询，最后保留类型、标题和年份的提示回退。
    """
    metadata = MetaInfo(title) if title else None
    normalized_title = metadata.name if metadata else None
    if season is None and metadata:
        season = metadata.begin_season
    subscribes = await query.list_by_media_identity(media_source, media_id)
    if mtype is not None:
        subscribes = [subscribe for subscribe in subscribes if subscribe.type == mtype.value]
    if season is not None:
        subscribes = [subscribe for subscribe in subscribes if subscribe.season == season]
    if episode_group is not None:
        subscribes = [subscribe for subscribe in subscribes if subscribe.episode_group == episode_group]
    result = select_accessible_subscribe(subscribes, current_user)
    if not result and mtype is not None and mtype in (MediaType.MOVIE, MediaType.TV):
        subscribes = await query.list_by_projected_identity(
            SubscriptionIdentity(
                media_source=media_source, media_id=media_id, type=mtype.value,
                season=season, episode_group=episode_group,
            ),
            username=None if current_user.is_superuser else current_user.name,
        )
        result = select_accessible_subscribe(subscribes, current_user)
    if (
        not result
        and mtype in (MediaType.MOVIE, MediaType.TV)
        and normalized_title
    ):
        subscribes = await query.list_by_video_metadata(
            title=normalized_title,
            year=year,
            media_type=mtype,
            season=season,
        )
        if episode_group is not None:
            subscribes = [subscribe for subscribe in subscribes if subscribe.episode_group == episode_group]
        result = select_accessible_subscribe(subscribes, current_user)
    return result if result else _SchemaSubscribe()


@router.delete("/media/{media_id}", summary="删除订阅", response_model=_SchemaResponse[None])
async def delete_subscribe_by_media_identity(
    media_id: str,
    media_source: MediaSource,
    season: Optional[int] = None,
    command: DeleteSubscriptionsByIdentityCommand = Depends(get_delete_subscriptions_by_identity_command),
    current_user: ApiPrincipal = Depends(get_current_active_user_async),
) -> Any:
    """
    根据任意媒体数据源 ID 删除订阅。
    """
    await command.execute(
        media_source,
        media_id,
        season,
        SubscribeDeletionActor(
            username=current_user.name,
            is_superuser=current_user.is_superuser,
        ),
    )
    return _SchemaResponse(success=True)


@router.post("/seerr", summary="OverSeerr/JellySeerr通知订阅", response_model=_SchemaResponse[None])
async def seerr_subscribe(
    request: Request,
    task_registry: Annotated[TaskRegistry, Depends(get_background_task_registry)],
    authorization: Annotated[str | None, Header()] = None,
) -> Any:
    """
    Jellyseerr/Overseerr网络勾子通知订阅
    """
    if not authorization or authorization != get_api_runtime_config_snapshot().api_token:
        raise HTTPException(
            status_code=401,
            detail="授权失败",
            headers={"WWW-Authenticate": "Bearer"},
        )
    await run_in_threadpool(validate_api_credential_identity)
    req_json = await request.json()
    if not req_json:
        raise HTTPException(
            status_code=500,
            detail="报文内容为空",
        )
    notification_type = req_json.get("notification_type")
    if notification_type not in ["MEDIA_APPROVED", "MEDIA_AUTO_APPROVED"]:
        return _SchemaResponse(success=False, message="不支持的通知类型")
    subject = req_json.get("subject")
    media_type = MediaType.MOVIE if req_json.get("media", {}).get("media_type") == "movie" else MediaType.TV
    tmdbId = req_json.get("media", {}).get("tmdbId")
    if not media_type or not tmdbId or not subject:
        return _SchemaResponse(success=False, message="请求参数不正确")
    user_name = req_json.get("request", {}).get("requestedBy_username")
    # 添加订阅
    if media_type == MediaType.MOVIE:
        resolve_background_task_registry(task_registry).create_sync(
            start_subscribe_add,
            mtype=media_type,
            media_source=MediaSource.TMDB,
            media_id=str(tmdbId),
            title=subject,
            year="",
            # 电影不传季号，避免被误判为剧集（S00）并污染通知标题
            season=None,
            username=user_name,
            owner="api.subscribe.seerr",
        )
    else:
        seasons = []
        for extra in req_json.get("extra", []):
            if extra.get("name") == "Requested Seasons":
                seasons = [int(str(sea).strip()) for sea in extra.get("value").split(", ") if str(sea).isdigit()]
                break
        for season in seasons:
            resolve_background_task_registry(task_registry).create_sync(
                start_subscribe_add,
                mtype=media_type,
                media_source=MediaSource.TMDB,
                media_id=str(tmdbId),
                title=subject,
                year="",
                season=season,
                username=user_name,
                owner="api.subscribe.seerr",
            )

    return _SchemaResponse(success=True)


@router.get(
    "/history/{mtype}",
    summary="查询订阅历史",
    response_model=List[_SchemaSubscribe],
    openapi_extra={COLLECTION_TOTAL_OPENAPI_KEY: True},
)
async def subscribe_history(
    mtype: str,
    response: Response,
    page: PositivePageParam = 1,
    count: PositiveCountParam = 30,
    query: SubscriptionQueryService = Depends(get_subscription_query_service),
    current_user: ApiPrincipal = Depends(get_current_active_user_async),
) -> Any:
    """
    分页查询电影或电视剧订阅历史，并通过响应头写入精确总数。

    :param mtype: 订阅媒体类型分类
    :param response: 由 FastAPI 注入的响应对象，用于设置集合总数响应头
    :param page: 页码，从 1 开始，最小为 1；直接调用传入 None 时默认第 1 页
    :param count: 每页最多返回条数，最小为 1；直接调用传入 None 时默认 30 条
    :param query: 订阅查询服务
    :param current_user: 当前已认证用户，非超级用户仅查询本人记录
    :return: 当前分页窗口内的订阅历史列表
    """
    username = None if current_user.is_superuser else current_user.name
    page = page if page is not None else 1
    count = count if count is not None else 30
    results = await query.list_history(
        mtype,
        page=page,
        count=count,
        username=username,
    )
    if response is not None:
        response.headers[COLLECTION_TOTAL_HEADER] = str(await query.count_history(mtype, username=username))
    return results


@router.delete(
    "/history/{history_id}",
    summary="删除订阅历史",
    response_model=_SchemaResponse[_SchemaSubscribeDeletionResult],
)
async def delete_subscribe_history(
    history_id: int,
    mutation: SubscriptionMutationService = Depends(get_subscription_mutation_service),
    current_user: ApiPrincipal = Depends(get_current_active_user_async),
) -> Any:
    """
    删除订阅历史
    """
    actor = SubscriptionActor(
        name=current_user.name,
        is_superuser=current_user.is_superuser,
    )
    status = await mutation.delete_history_with_status(history_id, actor)
    if status == "not_found":
        raise HTTPException(status_code=404, detail="订阅历史不存在")
    if status == "forbidden":
        raise HTTPException(status_code=403, detail="无权删除该订阅历史")
    return _SchemaResponse(
        success=True,
        data=_SchemaSubscribeDeletionResult(status="deleted"),
    )


@router.get(
    "/user/{username}",
    summary="用户订阅",
    response_model=List[_SchemaSubscribe],
    openapi_extra={COLLECTION_TOTAL_OPENAPI_KEY: True},
)
async def user_subscribes(
    username: str,
    response: Response = None,  # type: ignore[assignment]
    query: SubscriptionQueryService = Depends(get_subscription_query_service),
    status_service: SubscriptionExecutionStatusService = Depends(get_subscription_execution_status_service),
    current_user: ApiPrincipal = Depends(get_current_active_user_async),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> Any:
    """
    查询用户订阅
    """
    if not current_user.is_superuser and username != current_user.name:
        return []
    page, count = resolve_compatible_pagination(page, count)
    if response is not None:
        response.headers[COLLECTION_TOTAL_HEADER] = str(await query.count_public(username))
    subscribes = await query.list_public(username, page=page, count=count)
    return await _attach_execution_status(subscribes, status_service)


@router.get(
    "/files/{subscribe_id}",
    summary="订阅相关文件信息",
    response_model=_SchemaSubscrbieInfo,
)
def subscribe_files(
    subscribe_id: int,
    repository: SubscriptionQueryPort = Depends(get_sync_subscription_repository),
    current_user: ApiPrincipal = Depends(get_current_active_user),
) -> Any:
    """
    订阅相关文件信息
    """
    actor = SubscriptionActor(
        name=current_user.name,
        is_superuser=current_user.is_superuser,
    )
    subscribe = repository.get(subscribe_id)
    if subscribe is not None and SubscriptionMutationService.can_access(subscribe, actor):
        return SubscribeChain().subscribe_files_info(subscribe)
    return _SchemaSubscrbieInfo()


@router.get("/{subscribe_id}", summary="订阅详情", response_model=_SchemaSubscribe)
async def read_subscribe(
    subscribe_id: int,
    query: SubscriptionQueryService = Depends(get_subscription_query_service),
    current_user: ApiPrincipal = Depends(get_current_active_user_async),
) -> Any:
    """
    根据订阅编号查询订阅信息
    """
    if not subscribe_id:
        return _SchemaSubscribe()
    subscribe = await query.get_public(subscribe_id)
    return subscribe if subscribe and can_access_subscribe(subscribe, current_user) else _SchemaSubscribe()


@router.delete(
    "/{subscribe_id}",
    summary="删除订阅",
    response_model=_SchemaResponse[_SchemaSubscribeDeletionResult],
)
async def delete_subscribe(
    subscribe_id: int,
    command: DeleteSubscribeCommand = Depends(get_delete_subscribe_command),
    current_user: ApiPrincipal = Depends(get_current_active_user_async),
) -> Any:
    """
    删除订阅信息
    """
    status = await command.execute_with_status(
        subscribe_id,
        SubscribeDeletionActor(
            username=current_user.name,
            is_superuser=current_user.is_superuser,
        ),
    )
    if status == "not_found":
        raise HTTPException(status_code=404, detail="订阅不存在")
    if status == "forbidden":
        raise HTTPException(status_code=403, detail="无权删除该订阅")
    return _SchemaResponse(
        success=True,
        data=_SchemaSubscribeDeletionResult(status="deleted"),
    )
