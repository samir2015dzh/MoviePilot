"""
验证媒体推荐处理链的来源调用与结果组合。
"""

import asyncio
from typing import Generator
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.chain.recommend import RecommendChain
from app.runtime.cache import TTLCache

SYNC_EMPTY_CACHE_CASES = [
    ("tmdb_movies", "app.chain.recommend.TmdbChain", "tmdb_discover"),
    ("tmdb_tvs", "app.chain.recommend.TmdbChain", "tmdb_discover"),
    ("tmdb_trending", "app.chain.recommend.TmdbChain", "tmdb_trending"),
    ("bangumi_calendar", "app.chain.recommend.BangumiChain", "calendar"),
    ("douban_movie_showing", "app.chain.recommend.DoubanChain", "movie_showing"),
    ("douban_movies", "app.chain.recommend.DoubanChain", "douban_discover"),
    ("douban_tvs", "app.chain.recommend.DoubanChain", "douban_discover"),
    ("douban_movie_top250", "app.chain.recommend.DoubanChain", "movie_top250"),
    ("douban_tv_weekly_chinese", "app.chain.recommend.DoubanChain", "tv_weekly_chinese"),
    ("douban_tv_weekly_global", "app.chain.recommend.DoubanChain", "tv_weekly_global"),
    ("douban_tv_animation", "app.chain.recommend.DoubanChain", "tv_animation"),
    ("douban_movie_hot", "app.chain.recommend.DoubanChain", "movie_hot"),
    ("douban_tv_hot", "app.chain.recommend.DoubanChain", "tv_hot"),
]

ASYNC_EMPTY_CACHE_CASES = [
    ("async_tmdb_movies", "app.chain.recommend.TmdbChain"),
    ("async_tmdb_tvs", "app.chain.recommend.TmdbChain"),
    ("async_tmdb_trending", "app.chain.recommend.TmdbChain"),
    ("async_bangumi_calendar", "app.chain.recommend.BangumiChain"),
    ("async_douban_movie_showing", "app.chain.recommend.DoubanChain"),
    ("async_douban_movies", "app.chain.recommend.DoubanChain"),
    ("async_douban_tvs", "app.chain.recommend.DoubanChain"),
    ("async_douban_movie_top250", "app.chain.recommend.DoubanChain"),
    ("async_douban_tv_weekly_chinese", "app.chain.recommend.DoubanChain"),
    ("async_douban_tv_weekly_global", "app.chain.recommend.DoubanChain"),
    ("async_douban_tv_animation", "app.chain.recommend.DoubanChain"),
    ("async_douban_movie_hot", "app.chain.recommend.DoubanChain"),
    ("async_douban_tv_hot", "app.chain.recommend.DoubanChain"),
]


def clear_recommend_cache() -> None:
    """
    清理推荐缓存，避免缓存装饰器状态影响用例。
    """
    TTLCache(region=RecommendChain.recommend_cache_region).clear()


@pytest.fixture(autouse=True)
def isolated_recommend_cache() -> Generator[None, None, None]:
    """
    每个用例前后都清空推荐缓存。
    """
    clear_recommend_cache()
    yield
    clear_recommend_cache()


@pytest.mark.parametrize(
    ("method_name", "chain_target", "backend_method"),
    SYNC_EMPTY_CACHE_CASES,
)
def test_sync_recommend_methods_do_not_cache_empty_result(
    method_name: str,
    chain_target: str,
    backend_method: str,
) -> None:
    """
    同步推荐来源返回空列表时不应缓存。
    """
    chain = RecommendChain()
    recommend_method = getattr(chain, method_name)

    with patch(chain_target) as backend_chain:
        backend_call = getattr(backend_chain.return_value, backend_method)
        backend_call.side_effect = [[], []]

        assert recommend_method(page=1) == []
        assert recommend_method(page=1) == []

    assert backend_call.call_count == 2


@pytest.mark.parametrize(("method_name", "chain_target"), ASYNC_EMPTY_CACHE_CASES)
def test_async_recommend_methods_do_not_cache_empty_result(
    method_name: str,
    chain_target: str,
) -> None:
    """
    异步推荐来源返回空列表时不应缓存。
    """
    chain = RecommendChain()
    recommend_method = getattr(chain, method_name)

    with patch(chain_target) as backend_chain:
        backend_chain.return_value.async_run_module = AsyncMock(side_effect=[[], []])

        assert asyncio.run(recommend_method(page=1)) == []
        assert asyncio.run(recommend_method(page=1)) == []

    assert backend_chain.return_value.async_run_module.call_count == 2


def test_tmdb_discover_sync_async_share_request_and_projection() -> None:
    """
    TMDB 推荐双入口应复用同一发现请求和结果投影。
    """
    chain = RecommendChain()
    candidate = Mock()
    candidate.to_dict.return_value = {"media_id": "tmdb-1"}

    with patch("app.chain.recommend.TmdbChain") as source_chain:
        source_chain.return_value.tmdb_discover.return_value = [candidate]
        source_chain.return_value.async_run_module = AsyncMock(return_value=[candidate])

        sync_result = chain.tmdb_movies(
            with_genres="18", vote_average=7.5, vote_count=100, page=2
        )
        async_result = asyncio.run(chain.async_tmdb_movies(
            with_genres="18", vote_average=7.5, vote_count=100, page=2
        ))

    sync_request = source_chain.return_value.tmdb_discover.call_args.kwargs
    async_request = dict(source_chain.return_value.async_run_module.call_args.kwargs)
    assert async_request.pop("raise_exception") is False
    assert source_chain.return_value.async_run_module.call_args.args == (
        "async_tmdb_discover",
    )
    assert sync_request == async_request
    assert sync_result == async_result == [{"media_id": "tmdb-1"}]


def test_bangumi_calendar_sync_async_share_page_projection() -> None:
    """
    Bangumi 日历双入口应复用同一分页与字典投影规则。
    """
    chain = RecommendChain()
    candidates = []
    for index in range(5):
        candidate = Mock()
        candidate.to_dict.return_value = {"media_id": str(index)}
        candidates.append(candidate)

    with patch("app.chain.recommend.BangumiChain") as source_chain:
        source_chain.return_value.calendar.return_value = candidates
        source_chain.return_value.async_run_module = AsyncMock(return_value=candidates)

        sync_result = chain.bangumi_calendar(page=2, count=2)
        async_result = asyncio.run(chain.async_bangumi_calendar(page=2, count=2))

    assert sync_result == async_result == [
        {"media_id": "2"},
        {"media_id": "3"},
    ]


def test_douban_discover_sync_async_share_request_and_projection() -> None:
    """
    豆瓣推荐双入口应复用媒体类型、分页和结果投影。
    """
    chain = RecommendChain()
    candidate = Mock()
    candidate.to_dict.return_value = {"media_id": "douban-1"}

    with patch("app.chain.recommend.DoubanChain") as source_chain:
        source_chain.return_value.douban_discover.return_value = [candidate]
        source_chain.return_value.async_run_module = AsyncMock(return_value=[candidate])

        sync_result = chain.douban_movies(sort="U", tags="喜剧", page=3, count=12)
        clear_recommend_cache()
        async_result = asyncio.run(chain.async_douban_movies(
            sort="U", tags="喜剧", page=3, count=12
        ))

    sync_request = source_chain.return_value.douban_discover.call_args.kwargs
    async_request = source_chain.return_value.async_run_module.call_args.kwargs
    assert source_chain.return_value.async_run_module.call_args.args == (
        "async_douban_discover",
    )
    assert sync_request == async_request
    assert sync_result == async_result == [{"media_id": "douban-1"}]
