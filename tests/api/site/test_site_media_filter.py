"""
验证站点媒体类型限制与资源筛选。
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

import app.chain.search.provider as search_provider
import app.chain.torrents as torrents_chain
from app.api.endpoints import site as site_endpoint
from app.application.site.protocol import is_music_only_indexer
from app.schemas.types import MediaType


@pytest.mark.parametrize(
    ("indexer", "media_type", "expected"),
    [
        ({"media_type": "tv"}, MediaType.TV, True),
        ({"media_type": "tv"}, MediaType.MOVIE, False),
        ({"category": {"movie": [{"id": "1"}]}}, MediaType.TV, False),
        ({"category": {"movie": [{"id": "1"}]}}, MediaType.MOVIE, True),
        ({"category": {}}, MediaType.MOVIE, True),
        ({"media_type": "music"}, MediaType.MOVIE, False),
        ({"media_type": "music"}, MediaType.TV, False),
        ({"category": {"music": [{"id": "3"}]}}, MediaType.MOVIE, False),
        ({"category": {"music": [{"id": "3"}]}}, MediaType.TV, False),
        ({"category": {"movie": [{"id": "1"}], "music": [{"id": "3"}]}}, MediaType.MOVIE, True),
    ],
)
def test_indexer_supports_requested_media_type(indexer, media_type, expected):
    """
    站点媒体声明和分类配置应生成正确的媒体类型兼容结果。
    """
    assert site_endpoint._indexer_supports_media_type(indexer, media_type) is expected


@pytest.mark.parametrize(
    ("media_type", "expected_ids"),
    [
        ("movie", [1, 3, 4]),
        ("tv", [2, 3, 4]),
    ],
)
def test_read_sites_by_media_type_filters_configured_active_sites(monkeypatch, media_type, expected_ids):
    """
    按媒体类型查询时应保留兼容启用站点，并维持数据库优先级顺序。
    """
    sites = [
        SimpleNamespace(id=1, domain="movie.example", is_active=True),
        SimpleNamespace(id=2, domain="tv.example", is_active=True),
        SimpleNamespace(id=3, domain="mixed.example", is_active=True),
        SimpleNamespace(id=4, domain="generic.example", is_active=True),
        SimpleNamespace(id=5, domain="inactive.example", is_active=False),
    ]
    indexers = [
        {"id": 1, "category": {"movie": [{"id": "1"}]}},
        {"id": 2, "media_type": "tv"},
        {"id": 3, "category": {"movie": [{"id": "1"}], "tv": [{"id": "3"}]}},
        {"id": 4, "category": {}},
        {"id": 5, "media_type": "tv"},
    ]

    async def list_sites_from_query(**filters):
        """
        模拟站点查询端口在数据库层应用启用状态和站点标识筛选。
        """
        site_ids = set(filters["site_ids"])
        domains = set(filters["domains"])
        return [
            site
            for site in sites
            if site.is_active is filters["is_active"]
            and (site.id in site_ids or site.domain in domains)
        ]

    list_sites = AsyncMock(side_effect=list_sites_from_query)
    get_indexers = AsyncMock(return_value=indexers)
    monkeypatch.setattr(
        site_endpoint,
        "SitesHelper",
        lambda: SimpleNamespace(async_get_indexers=get_indexers),
    )

    result = asyncio.run(
        site_endpoint.read_sites_by_media_type(
            media_type,
            query=SimpleNamespace(list_ordered=list_sites),
        )
    )

    assert [site.id for site in result] == expected_ids
    list_sites.assert_awaited_once_with(
        is_active=True,
        site_ids=expected_ids if media_type != "tv" else [2, 3, 4, 5],
        domains=[],
        page=None,
        count=None,
    )
    get_indexers.assert_awaited_once()


def test_read_sites_by_media_type_rejects_unknown_type():
    """
    未知媒体类型应返回明确的客户端参数错误。
    """
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            site_endpoint.read_sites_by_media_type(
                "podcast",
                query=SimpleNamespace(list_ordered=AsyncMock()),
            )
        )

    assert error.value.status_code == 400
    assert error.value.detail == "不支持的媒体类型"


def test_site_mapping_uses_async_query_port():
    """
    异步站点映射不得在事件循环内调用同步数据库查询。
    """
    sites = [
        SimpleNamespace(domain="one.example", name="One"),
        SimpleNamespace(domain="two.example", name="Two"),
    ]
    query = SimpleNamespace(
        list_ordered=AsyncMock(return_value=sites),
        list_sync=pytest.fail,
    )

    result = asyncio.run(site_endpoint.site_mapping(query=query))

    assert result.success is True
    assert result.data == {
        "one.example": "One",
        "two.example": "Two",
    }
    query.list_ordered.assert_awaited_once()


@pytest.mark.parametrize(
    ("indexer", "expected"),
    [
        ({"media_type": "music"}, True),
        ({"media_type": " Music "}, True),
        ({"category": {"music": [{"id": "3"}]}}, True),
        ({"category": {"music": [{"id": "3"}], "movie": []}}, True),
        ({"category": {"movie": [{"id": "1"}], "music": [{"id": "3"}]}}, False),
        ({"category": {"tv": [{"id": "2"}], "music": [{"id": "3"}]}}, False),
        ({"category": {}}, False),
        ({"category": {"music": []}}, False),
        ({"media_type": "movie"}, False),
        ({}, False),
    ],
)
def test_is_music_only_indexer(indexer, expected):
    """
    资源包声明音乐类型或只有音乐分组的站点才算纯音乐站点；混合站点和通用站点不受影响。
    """
    assert is_music_only_indexer(indexer) is expected


INDEXERS = [
    {"id": 1, "category": {"movie": [{"id": "1"}]}},
    {"id": 2, "media_type": "music"},
    {"id": 3, "category": {"music": [{"id": "3"}]}},
    {"id": 4, "category": {}},
]


def test_search_skips_music_only_indexers():
    """
    搜索的站点集合不包含纯音乐站点，指定站点时也一样。
    """
    select = search_provider._SearchProviderSyncOwner._select_indexers
    assert [item["id"] for item in select(INDEXERS, [])] == [1, 4]
    assert [item["id"] for item in select(INDEXERS, [2, 3, 4])] == [4]


def test_refresh_skips_music_only_indexers(monkeypatch):
    """
    订阅刷新的站点集合不包含纯音乐站点。
    """
    monkeypatch.setattr(torrents_chain, "SitesHelper", lambda: SimpleNamespace(get_indexers=lambda: INDEXERS))
    assert [item["id"] for item in torrents_chain.TorrentsChain.refresh_indexers([1, 2, 3])] == [1]
    monkeypatch.setattr(torrents_chain, "get_configured_system_config", lambda: {})
    assert [item["id"] for item in torrents_chain.TorrentsChain.refresh_indexers(None)] == [1, 4]
