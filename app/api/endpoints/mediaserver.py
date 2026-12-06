"""
提供媒体服务器配置对应的媒体库、条目与播放信息查询接口。
"""

from typing import Any, List, Optional

from fastapi import Depends, HTTPException, status

from app.adapters.web.security.access import verify_token
from app.api.dependencies.history import get_mediaserver_query_service
from app.api.response import (
    COLLECTION_PAGINATION_OPENAPI_KEY,
    CompatibleCountParam,
    CompatiblePageParam,
    ResponseAPIRouter,
)
from app.application.configuration import get_configured_system_config
from app.application.mediaserver import (
    MEDIA_SERVER_EXISTENCE_QUERY,
    MediaServerQueryService,
    get_mediaserver_configs,
)
from app.application.playback import (
    BINDABLE_MEDIA_SERVER_TYPES,
    delete_user_mediaserver_credential,
    get_user_mediaserver_credential,
    list_user_mediaserver_bindings,
    save_user_mediaserver_credential,
)
from app.chain.download import DownloadChain
from app.chain.mediaserver import MediaServerChain
from app.domain.context import MediaInfo
from app.domain.metainfo import MetaInfo
from app.schemas.common import ServiceClientInfo as _SchemaServiceClientInfo
from app.schemas.context import MediaInfo as _SchemaMediaInfo
from app.schemas.media import build_media_key, resolve_media_identity
from app.schemas.mediaserver import MediaServerAccountBinding as _SchemaMediaServerAccountBinding
from app.schemas.mediaserver import MediaServerAccountBindRequest as _SchemaMediaServerAccountBindRequest
from app.schemas.mediaserver import MediaServerExistingEpisodes as _SchemaMediaServerExistingEpisodes
from app.schemas.mediaserver import MediaServerExistsData as _SchemaMediaServerExistsData
from app.schemas.mediaserver import MediaServerField, MediaServerQueryOptions, NotExistMediaInfo
from app.schemas.mediaserver import MediaServerLibrary as _SchemaMediaServerLibrary
from app.schemas.mediaserver import MediaServerPlayData as _SchemaMediaServerPlayData
from app.schemas.mediaserver import MediaServerPlayItem as _SchemaMediaServerPlayItem
from app.schemas.mediaserver import NotExistMediaInfo as _SchemaNotExistMediaInfo
from app.schemas.response import Response as _SchemaResponse
from app.schemas.token import TokenPayload as _SchemaTokenPayload
from app.schemas.types import MediaSource, MediaType, SystemConfigKey

router = ResponseAPIRouter()


@router.get(
    "/episodes",
    summary="查询电视剧全部可播放单集",
    response_model=_SchemaResponse[dict[int, dict[int, str]]],
)
def episode_ids(
    itemid: str,
    _: _SchemaTokenPayload = Depends(verify_token),
    server: Optional[str] = None,
) -> _SchemaResponse[dict[int, dict[int, str]]]:
    """
    按媒体服务器的季集编号返回所有已入库单集的条目标识。

    :param itemid: 媒体服务器中的电视剧系列条目标识
    :param server: 可选媒体服务器配置名，精确绑定搜索结果来源
    :param _: 已验证的访问令牌
    :return: 季号到集号及其可播放条目标识的映射
    """
    find_options = {"server": server} if server else {}
    result = MediaServerChain().find_item(
        itemid, **find_options, query=MediaServerQueryOptions(fields=frozenset())
    )
    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到已入库电视剧")
    chain = MediaServerChain()
    server, item = result
    item_id = item.item_id or itemid
    seasons = chain.episodes(server=server, item_id=item_id, query=MediaServerQueryOptions(fields=frozenset()))
    if seasons is None:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="媒体服务器剧集查询失败")
    result_map: dict[int, dict[int, str]] = {}
    for season_info in seasons:
        season = season_info.season
        if season is None:
            continue
        episode_ids = chain.get_season_episode_ids(server=server, item_id=item_id, season=season)
        existing_numbers = {int(number) for number in season_info.episodes or []}
        available = {
            int(episode): str(episode_id)
            for episode, episode_id in episode_ids.items()
            if episode_id and (not existing_numbers or int(episode) in existing_numbers)
        }
        if available:
            result_map[season] = available
    return _SchemaResponse(success=True, data=result_map)


# 最新入库和继续观看均读取用户状态；普通展示投影不额外查询播放信息。
_CARD_QUERY = MediaServerQueryOptions(fields=frozenset({MediaServerField.YEAR, MediaServerField.IMAGES, MediaServerField.LINK}))
_RESUME_QUERY = _CARD_QUERY.with_fields(MediaServerField.USER_STATE)
_LATEST_QUERY = _CARD_QUERY.with_fields(MediaServerField.USER_STATE)
_LIBRARY_QUERY = MediaServerQueryOptions(fields=frozenset({
    MediaServerField.PATH, MediaServerField.IMAGES, MediaServerField.COUNTS, MediaServerField.LINK,
}))


def _require_mediaserver_result(result: Optional[List[Any]]) -> List[Any]:
    """
    保留媒体服务器成功空列表，并把提供方失败转换为明确的网关错误。
    """
    if result is None:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="媒体服务器请求失败",
        )
    return result


@router.get(
    "/play/{itemid:path}",
    summary="在线播放",
    response_model=_SchemaResponse[_SchemaMediaServerPlayData],
)
def play_item(
    itemid: str, _: _SchemaTokenPayload = Depends(verify_token)
) -> _SchemaResponse[dict[str, Any]]:
    """
    获取媒体服务器播放页面地址
    """
    if not itemid:
        return _SchemaResponse(success=False, message="参数错误")
    configs = get_mediaserver_configs()
    if not configs:
        return _SchemaResponse(success=False, message="未配置媒体服务器")
    media_chain = MediaServerChain()
    for config in configs:
        name = config.name
        if not name:
            continue
        item = media_chain.iteminfo(
            server=name,
            item_id=itemid,
            query=MediaServerQueryOptions(fields=frozenset()),
        )
        if item:
            play_url = media_chain.get_play_url(server=name, item_id=itemid)
            if play_url:
                return _SchemaResponse(
                    success=True,
                    data={
                        "url": play_url,
                        "item_id": item.item_id or itemid,
                        "server_id": item.server_id,
                        "server_type": item.server,
                    },
                )
    return _SchemaResponse(success=False, message="未找到播放地址")


@router.get(
    "/exists",
    summary="查询本地是否存在（数据库）",
    response_model=_SchemaResponse[_SchemaMediaServerExistsData],
)
async def exists_local(
    title: Optional[str] = None,
    year: Optional[str] = None,
    mtype: Optional[str] = None,
    media_source: Optional[MediaSource] = None,
    media_id: Optional[str] = None,
    season: Optional[int] = None,
    service: MediaServerQueryService = Depends(get_mediaserver_query_service),
    _: _SchemaTokenPayload = Depends(verify_token),
) -> Any:
    """
    判断本地是否存在
    """
    if bool(media_source) != bool(media_id):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="media_source 和 media_id 必须同时提供",
        )
    meta = MetaInfo(title) if title else None
    if season is None:
        season = meta.begin_season if meta else None
    # 返回对象
    ret_info = {}
    # 本地数据库是否存在
    found = await service.find_item(
        title=meta.name if meta else None,
        year=year,
        mtype=mtype,
        media_source=media_source,
        media_id=media_id,
        season=season,
    )
    if found and found.item_id:
        ret_info = {"id": found.item_id}
        # 条目标识只在所属服务器内唯一；旧缓存缺少服务器名称时省略该键，不输出空值
        if found.server:
            ret_info["server"] = found.server
    return _SchemaResponse(success=True, data={"item": ret_info})


@router.post(
    "/exists_remote",
    summary="查询已存在的剧集信息（媒体服务器）",
    response_model=_SchemaMediaServerExistingEpisodes,
)
def exists(media_in: _SchemaMediaInfo, _: _SchemaTokenPayload = Depends(verify_token)) -> Any:
    """
    根据媒体信息查询媒体库已存在的剧集信息
    """
    # 转化为媒体信息对象
    mediainfo = MediaInfo()
    mediainfo.from_dict(media_in.model_dump())
    existsinfo = MediaServerChain().media_exists(
        mediainfo=mediainfo, query=MEDIA_SERVER_EXISTENCE_QUERY
    )
    if not existsinfo:
        return {}
    seasons = existsinfo.seasons or {}
    if media_in.season is not None:
        return {media_in.season: seasons.get(media_in.season) or []}
    return seasons


@router.post(
    "/notexists",
    summary="查询媒体库缺失信息（媒体服务器）",
    response_model=List[_SchemaNotExistMediaInfo],
    openapi_extra={COLLECTION_PAGINATION_OPENAPI_KEY: True},
)
def not_exists(
    media_in: _SchemaMediaInfo, _: _SchemaTokenPayload = Depends(verify_token),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> Any:
    """
    根据媒体信息查询缺失电影/剧集，媒体类型兼容英文与中文值
    """
    # 媒体信息
    meta = MetaInfo(title=media_in.title or "")
    mtype = MediaType.from_agent(media_in.type) or MediaType(media_in.type) if media_in.type else None
    if mtype:
        meta.type = mtype
    if media_in.season is not None:
        meta.begin_season = media_in.season
        meta.type = MediaType.TV
    if media_in.year:
        meta.year = media_in.year
    # 转化为媒体信息对象
    mediainfo = MediaInfo()
    # 复用已解析的类型，避免领域对象再次将 Agent 英文值按中文枚举解析。
    mediainfo.from_dict({**media_in.model_dump(), "type": mtype})
    exist_flag, no_exists = DownloadChain().get_no_exists_info(
        meta=meta, mediainfo=mediainfo
    )
    media_source, media_id = resolve_media_identity(media=mediainfo)
    mediakey = build_media_key(media_source, media_id)
    if mediainfo.type == MediaType.MOVIE:
        # 电影是原子存在性结果。
        return [] if exist_flag else [NotExistMediaInfo()]
    elif no_exists and no_exists.get(mediakey):
        # 电视剧返回缺失的剧集
        return list(no_exists.get(mediakey).values())
    return []


def _browse_user_options(username: Optional[str], server: str) -> dict[str, Any]:
    """
    选择当前用户的浏览身份，已绑定但失效时禁止回退配置账号。

    :param username: 当前已认证 MoviePilot 用户名
    :param server: 目标媒体服务器配置名
    :return: 可传递给媒体查询链的用户名、可选绑定令牌及已持久化的远端用户标识
    :raises HTTPException: 已绑定凭据失效或无法解密时
    """
    credential = get_user_mediaserver_credential(username, server, include_invalid=True)
    if credential is None:
        return {"username": username}
    if credential.invalid or not credential.token:
        raise HTTPException(status_code=403, detail="媒体服务器账号绑定已失效，请重新绑定")
    options: dict[str, Any] = {"username": credential.remote_username, "user_token": credential.token}
    remote_user_id = getattr(credential, "remote_user_id", None)
    if remote_user_id:
        options["remote_user_id"] = remote_user_id
    return options


@router.get("/latest", summary="最新入库条目", response_model=List[_SchemaMediaServerPlayItem])
def latest(
    server: str,
    count: Optional[int] = 20,
    page: Optional[int] = None,
    userinfo: _SchemaTokenPayload = Depends(verify_token),
) -> Any:
    """
    获取媒体服务器最新入库条目；传入 `page` 时按 `count` 分页切片返回，支持客户端无限滚动加载。

    观看状态优先使用当前用户绑定的媒体服务器账号，缺失的未看集数保持 None。
    """
    credential = get_user_mediaserver_credential(userinfo.username, server)
    user_options: dict[str, Any] = {}
    if credential:
        user_options["user_token"] = credential.token
        remote_user_id = getattr(credential, "remote_user_id", None)
        if remote_user_id:
            user_options["remote_user_id"] = remote_user_id
    query_username = credential.remote_username if credential else userinfo.username
    if page is None or page < 1:
        return _require_mediaserver_result(
            MediaServerChain().latest(
                server=server,
                count=count,
                username=query_username,
                query=_LATEST_QUERY,
                **user_options,
            )
        )
    page_size = max(1, min(count or 20, 50))
    offset = (page - 1) * page_size
    max_total = 200
    if offset >= max_total:
        return []
    fetch_count = min(offset + page_size, max_total)
    items = _require_mediaserver_result(
        MediaServerChain().latest(
            server=server,
            count=fetch_count,
            username=query_username,
            query=_LATEST_QUERY,
            **user_options,
        )
    )
    return items[offset : offset + page_size]


@router.get("/playing", summary="正在播放条目", response_model=List[_SchemaMediaServerPlayItem])
def playing(
    server: str,
    count: Optional[int] = 12,
    userinfo: _SchemaTokenPayload = Depends(verify_token),
) -> Any:
    """
    获取媒体服务器正在播放条目；已绑定个人账号时严格使用绑定令牌，未绑定时按用户名回退。
    """
    return _require_mediaserver_result(
        MediaServerChain().playing(
            server=server,
            count=count,
            query=_RESUME_QUERY,
            **_browse_user_options(userinfo.username, server),
        )
    )


@router.get("/library", summary="媒体库列表", response_model=List[_SchemaMediaServerLibrary])
def library(
    server: str,
    hidden: Optional[bool] = False,
    userinfo: _SchemaTokenPayload = Depends(verify_token),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> Any:
    """
    获取媒体服务器媒体库列表；已绑定个人账号时严格使用绑定令牌，未绑定时按用户名回退。
    """
    return _require_mediaserver_result(
        MediaServerChain().librarys(
            server=server,
            hidden=hidden if hidden is not None else False,
            query=_LIBRARY_QUERY,
            **_browse_user_options(userinfo.username, server),
        )
    )


@router.get(
    "/account-bindings",
    summary="查询当前用户的媒体服务器账号绑定状态",
    response_model=_SchemaResponse[List[_SchemaMediaServerAccountBinding]],
)
def list_account_bindings(
    userinfo: _SchemaTokenPayload = Depends(verify_token),
    page: CompatiblePageParam = None,
    count: CompatibleCountParam = None,
) -> _SchemaResponse[List[_SchemaMediaServerAccountBinding]]:
    """
    返回当前登录用户在全部已启用媒体服务器上的账号绑定状态与播放同步模式。

    :param userinfo: 已验证的访问令牌
    :param page: 兼容客户端的分页页码，由统一响应路由按需切片
    :param count: 兼容客户端的每页数量，由统一响应路由按需切片
    :return: 不含任何敏感令牌或密码的绑定状态列表
    """
    _ = page, count
    if not userinfo.username:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="当前登录身份缺少用户名")
    bindings = list_user_mediaserver_bindings(userinfo.username, get_mediaserver_configs())
    return _SchemaResponse(success=True, data=bindings)


@router.post(
    "/account-bindings",
    summary="绑定当前用户的媒体服务器账号",
    response_model=_SchemaResponse[_SchemaMediaServerAccountBinding],
)
def bind_account(
    payload: _SchemaMediaServerAccountBindRequest,
    userinfo: _SchemaTokenPayload = Depends(verify_token),
) -> _SchemaResponse[_SchemaMediaServerAccountBinding]:
    """
    一次性验证用户提供的媒体服务器账号密码，并加密持久化用户级令牌。

    :param payload: 媒体服务器绑定请求体（密码仅用于本次换取令牌，绝不落库）
    :param userinfo: 已验证的访问令牌
    :return: 绑定后的脱敏状态摘要
    :raises HTTPException: 服务器不存在、类型不支持绑定、输入不完整或媒体服务器认证失败时
    """
    if not userinfo.username:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="当前登录身份缺少用户名")
    configs = get_mediaserver_configs()
    conf = next((item for item in configs if item.enabled and item.name == payload.server), None)
    if not conf or not conf.type:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到对应的已启用媒体服务器")
    server_type = conf.type.strip().casefold()
    if server_type not in BINDABLE_MEDIA_SERVER_TYPES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="当前媒体服务器无需单独绑定账号")

    clean_username = (payload.username or "").strip()
    if not clean_username:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="请填写媒体服务器用户名")
    auth_result = MediaServerChain().authenticate_user(
        server=payload.server,
        username=clean_username,
        password=payload.password or "",
    )
    if not auth_result or not auth_result.token:
        # MoviePilot 会话本身有效，此处为远端媒体服务器凭据校验失败，返回 400 避免前端/App 误判登录失效退出
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="媒体服务器账号验证失败，请核对凭据后重试")

    save_user_mediaserver_credential(
        username=userinfo.username,
        server=payload.server,
        token=auth_result.token,
        remote_username=auth_result.username or clean_username or userinfo.username,
        remote_user_id=auth_result.remote_user_id,
        source="manual",
    )
    bindings = list_user_mediaserver_bindings(userinfo.username, configs)
    updated = next((item for item in bindings if item.server == payload.server), None)
    if not updated:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="保存媒体服务器账号绑定失败")
    return _SchemaResponse(success=True, message="媒体服务器账号绑定成功", data=updated)


@router.delete(
    "/account-bindings/{server}",
    summary="解绑当前用户的媒体服务器账号",
    response_model=_SchemaResponse[None],
)
def unbind_account(
    server: str,
    userinfo: _SchemaTokenPayload = Depends(verify_token),
) -> _SchemaResponse[None]:
    """
    清除当前用户在指定媒体服务器上绑定的访问令牌，恢复为服务器默认同步模式。

    :param server: 目标媒体服务器配置名称
    :param userinfo: 已验证的访问令牌
    :return: 操作结果响应
    """
    if not userinfo.username:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="当前登录身份缺少用户名")
    removed = delete_user_mediaserver_credential(userinfo.username, server)
    return _SchemaResponse(
        success=True,
        message="已解除媒体服务器账号绑定" if removed else "当前服务器未绑定账号",
    )


@router.get(
    "/clients",
    summary="查询可用媒体服务器",
    response_model=List[_SchemaServiceClientInfo],
)
async def clients(_: _SchemaTokenPayload = Depends(verify_token), page: CompatiblePageParam = None, count: CompatibleCountParam = None) -> Any:
    """
    查询已启用的媒体服务器名称与类型。

    :param _: 已验证的访问令牌
    :param page: 兼容客户端的分页参数，此接口不据此分页
    :param count: 兼容客户端的数量参数，此接口不据此截断
    :return: 已启用媒体服务器的名称和类型列表
    """
    mediaservers: List[dict[str, object]] = get_configured_system_config().get(SystemConfigKey.MediaServers)
    if mediaservers:
        return [
            {"name": d.get("name"), "type": d.get("type")}
            for d in mediaservers
            if d.get("enabled")
        ]
    return []
