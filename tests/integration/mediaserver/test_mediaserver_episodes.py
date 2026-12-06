"""
验证电视剧季集清单只返回媒体服务器中实际存在的单集条目标识。
"""

from unittest.mock import Mock

import pytest

from app.api.endpoints import mediaserver
from app.schemas.mediaserver import MediaServerItem, MediaServerSeasonInfo


def test_episode_route_returns_only_available_season_episode_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证季集清单跳过缺集，并保留特别篇及实际媒体服务器条目标识。"""
    requested_seasons: list[int] = []
    chain = mediaserver.MediaServerChain
    monkeypatch.setattr(
        chain,
        "find_item",
        lambda _self, item_id, *, query: (
            "Emby",
            MediaServerItem(server="emby", item_id="series-id", title="测试剧集", item_type="Series"),
        ),
    )
    monkeypatch.setattr(
        chain,
        "episodes",
        lambda _self, *, server, item_id, query: [
            MediaServerSeasonInfo(season=0, episodes=[1]),
            MediaServerSeasonInfo(season=1, episodes=[1, 3]),
        ],
    )

    def season_episode_ids(_self, *, server: str, item_id: str, season: int) -> dict[int, str]:
        """記錄請求的季號並返回媒體服務器中的實際集 ID。"""
        assert item_id == "series-id"
        requested_seasons.append(season)
        return {0: {1: "special-id"}, 1: {1: "episode-1", 2: "missing-episode", 3: "episode-3"}}[season]

    monkeypatch.setattr(chain, "get_season_episode_ids", season_episode_ids)

    result = mediaserver.episode_ids("series-id")

    assert requested_seasons == [0, 1]
    assert result.data == {0: {1: "special-id"}, 1: {1: "episode-1", 3: "episode-3"}}


def test_episode_inventory_returns_only_existing_media_server_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    验证剧集清单使用媒体服务器原生季集编号并保留每一集的实际条目标识。
    """
    chain = Mock()
    chain.find_item.return_value = (
        "Emby",
        MediaServerItem(server="emby", item_id="series-id", item_type="Series"),
    )
    chain.episodes.return_value = [
        MediaServerSeasonInfo(season=1, episodes=[1, 3]),
        MediaServerSeasonInfo(season=2, episodes=[1]),
    ]
    chain.get_season_episode_ids.side_effect = [{1: "s1e1", 2: "s1e2", 3: "s1e3"}, {1: "s2e1"}]
    monkeypatch.setattr(mediaserver, "MediaServerChain", lambda: chain)

    response = mediaserver.episode_ids("series-id")

    assert response.success
    assert response.data == {1: {1: "s1e1", 3: "s1e3"}, 2: {1: "s2e1"}}
