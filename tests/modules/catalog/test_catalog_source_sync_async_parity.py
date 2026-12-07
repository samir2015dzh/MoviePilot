"""
目录来源 Module 同步/异步决策一致性测试。
"""

import asyncio
from copy import deepcopy
from typing import Any, Optional
from unittest.mock import AsyncMock, Mock

import pytest

from app.domain.context import MediaInfo
from app.domain.meta.metabase import MetaBase
from app.modules.douban import DoubanModule
from app.schemas.types import MediaSource, MediaType


def _meta(
    name: str, *, media_type: MediaType = MediaType.TV, year: str = "2023"
) -> MetaBase:
    """
    构造带稳定标题、类型、年份和季号的识别元数据。
    """
    meta = MetaBase(name)
    meta.name = name
    meta.cn_name = name
    meta.type = media_type
    meta.year = year
    meta.begin_season = 2
    return meta


def _signature(media: Optional[MediaInfo]) -> Optional[tuple[Any, ...]]:
    """
    提取同步和异步结果必须一致的统一媒体字段。
    """
    if media is None:
        return None
    return (
        media.media_source,
        media.media_id,
        media.type,
        media.title,
        media.year,
        media.season,
    )


@pytest.mark.parametrize(
    ("media_source", "expected"),
    [
        (MediaSource.Douban, True),
        (MediaSource.TMDB, False),
    ],
)
def test_douban_video_recognition_sync_async_decision_parity(
    media_source: MediaSource,
    expected: bool,
) -> None:
    """
    豆瓣影视来源准入、原生 ID 规范化和详情投影在双 ABI 下应一致。
    """
    info = {
        "id": "200",
        "title": "测试电影",
        "type": "movie",
        "year": "2024",
    }
    module = DoubanModule()
    module.douban_info = Mock(return_value=deepcopy(info))
    module.async_douban_info = AsyncMock(return_value=deepcopy(info))

    sync_result = module.recognize_media(
        mtype=MediaType.MOVIE,
        media_source=media_source,
        media_id="200",
    )
    async_result = asyncio.run(
        module.async_recognize_media(
            mtype=MediaType.MOVIE,
            media_source=media_source,
            media_id="200",
        )
    )

    assert bool(sync_result) is expected
    assert _signature(sync_result) == _signature(async_result)
    if expected:
        module.douban_info.assert_called_once_with(
            doubanid="200", mtype=MediaType.MOVIE
        )
        module.async_douban_info.assert_awaited_once_with(
            doubanid="200", mtype=MediaType.MOVIE
        )
    else:
        module.douban_info.assert_not_called()
        module.async_douban_info.assert_not_awaited()
