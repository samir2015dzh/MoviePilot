"""
验证订阅查询服务的数据投影和筛选条件。
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.application.subscription.contract import (
    SubscriptionIdentity,
)
from app.application.subscription.query import SubscriptionQueryService
from app.chain.subscribe.facade import SubscribeChain
from app.domain.context import MediaInfo
from app.schemas.types import MediaSource, MediaType


@pytest.mark.asyncio
async def test_subscription_history_count_preserves_owner_scope() -> None:
    """
    订阅历史总数必须复用列表的媒体类型和 owner 范围。
    """
    repository = Mock()
    history_repository = AsyncMock()
    history_repository.async_count_by_type.return_value = 8
    history_repository.async_count_by_type_and_username.return_value = 3
    service = SubscriptionQueryService(
        repository,
        history_repository=history_repository,
    )

    assert await service.count_history(MediaType.MOVIE.value) == 8
    assert await service.count_history(
        MediaType.MOVIE.value,
        username="alice",
    ) == 3
    history_repository.async_count_by_type.assert_awaited_once_with(
        MediaType.MOVIE.value
    )
    history_repository.async_count_by_type_and_username.assert_awaited_once_with(
        MediaType.MOVIE.value,
        "alice",
    )


def test_subscription_query_service_builds_complete_exists_identity() -> None:
    """
    存在性查询必须保留媒体、季和剧集组全部身份维度。
    """
    repository = Mock()
    repository.exists.return_value = True
    service = SubscriptionQueryService(repository)
    media = MediaInfo(
        type=MediaType.TV,
        title="Demo",
        media_source=MediaSource.TMDB,
        media_id="123",
        episode_group="group-1",
    )

    assert service.exists(media, SimpleNamespace(begin_season=2)) is True
    repository.exists.assert_called_once_with(
        SubscriptionIdentity(
            media_source=MediaSource.TMDB,
            media_id="123",
            type=MediaType.TV.value,
            season=2,
            episode_group="group-1",
        )
    )


def test_subscription_query_service_filters_source_fields() -> None:
    """
    来源查询不透传展示字段。
    """
    repository = Mock()
    expected = SimpleNamespace(id=1)
    repository.get_by.return_value = expected
    service = SubscriptionQueryService(repository)

    result = service.get_by_source({
        "id": 1,
        "name": "Demo",
        "type": MediaType.TV.value,
        "season": 1,
        "media_source": MediaSource.TMDB,
        "media_id": "123",
    })

    assert result is expected
    repository.get_by.assert_called_once_with(
        SubscriptionIdentity(
            media_source=MediaSource.TMDB,
            media_id="123",
            type=MediaType.TV.value,
            season=1,
        )
    )


def test_get_by_source_upgrades_legacy_tmdbid_identity() -> None:
    """
    v2 下载记录只有 tmdbid 时，应补成 themoviedb + media_id 再查订阅。
    """
    repository = Mock()
    expected = SimpleNamespace(id=22)
    repository.get_by.return_value = expected
    service = SubscriptionQueryService(repository)

    result = service.get_by_source({
        "id": 22,
        "name": "阿滋漫画大王",
        "type": MediaType.TV.value,
        "season": 1,
        "tmdbid": 12143,
        "imdbid": "tt0339955",
        "tvdbid": 79077,
    })

    assert result is expected
    repository.get_by.assert_called_once_with(
        SubscriptionIdentity(
            media_source=MediaSource.TMDB,
            media_id="12143",
            type=MediaType.TV.value,
            season=1,
        )
    )


def test_get_by_source_skips_incomplete_legacy_identity() -> None:
    """
    来源既无 media_id 也无旧 tmdbid 时，不得把半对身份传给仓储。
    """
    repository = Mock()
    service = SubscriptionQueryService(repository)

    assert service.get_by_source({
        "type": MediaType.TV.value,
        "season": 1,
        "name": "Demo",
    }) is None
    repository.get_by.assert_not_called()


def test_subscribe_chain_facade_delegates_query_slices() -> None:
    """
    SubscribeChain 保持公开方法签名并仅负责来源解析和结果转发。
    """
    service = Mock()
    service.exists.return_value = True
    service.get_by_source.return_value = SimpleNamespace(id=7)
    media = MediaInfo(
        type=MediaType.MOVIE,
        title="Demo",
        media_source=MediaSource.TMDB,
        media_id="123",
    )
    source = (
        'Subscribe|{"type":"电影","season":null,'
        '"media_source":"themoviedb","media_id":"123"}'
    )

    with patch.object(SubscribeChain, "_subscription_query", return_value=service):
        chain = object.__new__(SubscribeChain)
        assert chain.exists(media) is True
        assert chain.get_subscribe_by_source(source).id == 7

    service.exists.assert_called_once_with(media, None)
    service.get_by_source.assert_called_once_with({
        "type": "电影",
        "season": None,
        "media_source": "themoviedb",
        "media_id": "123",
    })
