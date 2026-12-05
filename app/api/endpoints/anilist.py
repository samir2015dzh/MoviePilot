"""
提供 AniList 动漫搜索和详情查询接口。
"""

from typing import Annotated, Optional

from fastapi import Depends, Query

from app.adapters.web.security.access import verify_token
from app.api.response import ResponseAPIRouter
from app.chain.anilist import AniListChain
from app.domain.context import MediaInfo
from app.schemas.context import MediaInfo as _SchemaMediaInfo
from app.schemas.context import MediaPerson as _SchemaMediaPerson
from app.schemas.token import TokenPayload as _SchemaTokenPayload

router = ResponseAPIRouter()

PageParam = Annotated[int, Query(ge=1)]
CountParam = Annotated[int, Query(ge=1, le=50)]


def _serialize_medias(medias: list[MediaInfo]) -> list[_SchemaMediaInfo]:
    """
    将内部媒体对象转换为 REST 响应模型。

    :param medias: 统一媒体信息列表
    :return: REST 媒体响应列表
    """
    return [_SchemaMediaInfo(**media.to_dict()) for media in medias]


@router.get(
    "/credits/{anilist_id}",
    summary="查询 AniList 配音演员",
    response_model=list[_SchemaMediaPerson],
)
async def anilist_credits(
    anilist_id: int,
    page: PageParam = 1,
    count: CountParam = 20,
    _: _SchemaTokenPayload = Depends(verify_token),
) -> list[_SchemaMediaPerson]:
    """
    查询 AniList 动画的日语配音演员
    """
    return await AniListChain().async_credits(
        anilist_id=anilist_id, page=page, count=count
    )


@router.get(
    "/recommend/{anilist_id}",
    summary="查询 AniList 相关推荐",
    response_model=list[_SchemaMediaInfo],
)
async def anilist_recommendations(
    anilist_id: int,
    page: PageParam = 1,
    count: CountParam = 20,
    _: _SchemaTokenPayload = Depends(verify_token),
) -> list[_SchemaMediaInfo]:
    """
    查询 AniList 动画相关推荐
    """
    medias = await AniListChain().async_recommendations(
        anilist_id=anilist_id, page=page, count=count
    )
    return _serialize_medias(medias)


@router.get(
    "/person/{person_id}",
    summary="查询 AniList 人物详情",
    response_model=_SchemaMediaPerson,
)
async def anilist_person(
    person_id: int,
    _: _SchemaTokenPayload = Depends(verify_token),
) -> Optional[_SchemaMediaPerson]:
    """
    根据 AniList 人物 ID 查询详情
    """
    return await AniListChain().async_person_detail(person_id=person_id)


@router.get(
    "/person/credits/{person_id}",
    summary="查询 AniList 人物作品",
    response_model=list[_SchemaMediaInfo],
)
async def anilist_person_credits(
    person_id: int,
    page: PageParam = 1,
    count: CountParam = 20,
    _: _SchemaTokenPayload = Depends(verify_token),
) -> list[_SchemaMediaInfo]:
    """
    查询 AniList 人物参与的动画作品
    """
    medias = await AniListChain().async_person_credits(
        person_id=person_id, page=page, count=count
    )
    return _serialize_medias(medias)


@router.get(
    "/{anilist_id}",
    summary="查询 AniList 动画详情",
    response_model=_SchemaMediaInfo,
)
async def anilist_info(
    anilist_id: int,
    _: _SchemaTokenPayload = Depends(verify_token),
) -> _SchemaMediaInfo:
    """
    根据 AniList 媒体 ID 查询动画详情
    """
    info = await AniListChain().async_info(anilist_id)
    if not info:
        return _SchemaMediaInfo()
    return _SchemaMediaInfo(**MediaInfo(anilist_info=info).to_dict())
