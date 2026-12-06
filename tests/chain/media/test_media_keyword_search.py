"""
验证媒体名称搜索入口的要素投影与同步异步一致性。
"""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from app.chain.media import MediaChain
from app.domain.context import MediaInfo
from app.schemas.types import MediaSource, MediaType


def _chain() -> MediaChain:
    """
    绕过运行时组合根构造可局部注入搜索边界的媒体链。

    :return: 未连接真实模块的媒体链实例
    """
    return object.__new__(MediaChain)


@pytest.mark.parametrize("empty", [False, True])
def test_media_search_sync_async_share_keyword_projection(empty: bool) -> None:
    """
    双入口应把类型、季集和年份语法投影到同一元数据，并只把剥离后的标题交给目录搜索。

    :param empty: 目录搜索是否返回空结果
    """
    chain = _chain()
    source = (MediaSource.TMDB,)
    medias = [] if empty else [MediaInfo(type=MediaType.TV, title="示例剧")]
    chain.search_medias = Mock(return_value=medias or None)
    chain.async_search_medias = AsyncMock(return_value=medias or None)

    sync_meta, sync_result = chain.search("电视剧 示例剧 第2季 第3集 2024", media_source=source)
    async_meta, async_result = asyncio.run(
        chain.async_search("电视剧 示例剧 第2季 第3集 2024", media_source=source)
    )

    for meta in (sync_meta, async_meta):
        assert meta is not None
        assert meta.name == "示例剧"
        assert meta.type == MediaType.TV
        assert meta.begin_season == 2
        assert meta.begin_episode == 3
        assert meta.year == "2024"
    assert sync_result == async_result == medias
    sync_call = chain.search_medias.call_args.kwargs
    async_call = chain.async_search_medias.await_args.kwargs
    assert sync_call["media_source"] == async_call["media_source"] == source
    assert sync_call["meta"] is sync_meta
    assert async_call["meta"] is async_meta


def test_media_search_without_syntax_keeps_original_keyword() -> None:
    """
    普通标题不得被推断出类型、季集或年份，元数据名称应保留原始检索词。
    """
    chain = _chain()
    found = [MediaInfo(type=MediaType.MOVIE, title="Example Movie")]
    chain.search_medias = Mock(return_value=found)

    meta, result = chain.search("Example Movie")

    assert result is found
    assert meta.name == "Example Movie"
    assert meta.begin_season is None
    assert meta.begin_episode is None
    assert chain.search_medias.call_args.kwargs["media_source"] is None


def test_media_search_keeps_unparsable_title_as_chinese_name() -> None:
    """
    元数据无法解析出名称时应退回原始检索文本，空结果也须返回可回显查询词的元数据。
    """
    chain = _chain()
    chain.search_medias = Mock(return_value=None)

    meta, result = chain.search("2024")

    assert result == []
    assert meta.name == "2024"
    assert meta.cn_name == "2024"


def test_media_search_sync_async_propagate_provider_errors() -> None:
    """
    目录搜索异常不得被任一入口伪装为空结果。
    """
    chain = _chain()
    chain.search_medias = Mock(side_effect=RuntimeError("sync search failed"))
    chain.async_search_medias = AsyncMock(side_effect=RuntimeError("async search failed"))

    with pytest.raises(RuntimeError, match="sync search failed"):
        chain.search("Title")
    with pytest.raises(RuntimeError, match="async search failed"):
        asyncio.run(chain.async_search("Title"))
