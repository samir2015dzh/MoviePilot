"""
验证 Emby 系媒体服务器模块对实例客户端的查询委托与结果整形。
"""

from unittest.mock import Mock

import pytest

from app.modules.emby import EmbyModule
from app.modules.jellyfin import JellyfinModule
from app.schemas.mediaserver import (
    MediaServerField,
    MediaServerQueryOptions,
    MediaServerSeasonInfo,
)

_MODULE_CLASSES = [EmbyModule, JellyfinModule]


def _module_with_service(monkeypatch: pytest.MonkeyPatch, module_class: type, service: object | None):
    """
    构造模块并把实例查找固定为给定客户端。
    """
    module = module_class()
    monkeypatch.setattr(module, "get_instance", lambda _server=None: service)
    return module


@pytest.mark.parametrize("module_class", _MODULE_CLASSES)
def test_tv_episodes_groups_seasons_and_distinguishes_missing_instance(monkeypatch, module_class) -> None:
    """
    剧集分季查询按季整形；实例缺失返回 None，无分集数据返回空列表。
    """
    query = MediaServerQueryOptions(fields=frozenset({MediaServerField.IDENTITY}))
    service = Mock()
    service.get_tv_episodes.return_value = ("series-1", {1: [1, 2], 2: [3]})
    module = _module_with_service(monkeypatch, module_class, service)

    seasons = module.mediaserver_tv_episodes("video", 101, query=query)

    assert seasons == [
        MediaServerSeasonInfo(season=1, episodes=[1, 2]),
        MediaServerSeasonInfo(season=2, episodes=[3]),
    ]
    service.get_tv_episodes.assert_called_once_with(item_id="101", query=query)

    service.get_tv_episodes.return_value = ("series-1", {})
    assert module.mediaserver_tv_episodes("video", "series-1") == []

    missing = _module_with_service(monkeypatch, module_class, None)
    assert missing.mediaserver_tv_episodes("video", "series-1") is None


@pytest.mark.parametrize("module_class", _MODULE_CLASSES)
@pytest.mark.parametrize("method, client_method", [
    ("mediaserver_latest", "get_latest"),
    ("mediaserver_playing", "get_resume"),
])
def test_user_lists_forward_user_binding_only_when_given(
    monkeypatch, module_class, method: str, client_method: str,
) -> None:
    """
    最近入库与继续观看只在提供用户令牌或远端用户标识时才透传它们。
    """
    service = Mock()
    getattr(service, client_method).return_value = ["item"]
    module = _module_with_service(monkeypatch, module_class, service)

    assert getattr(module, method)(server="video", count=5, username="alice") == ["item"]
    getattr(service, client_method).assert_called_once_with(num=5, username="alice")

    getattr(service, client_method).reset_mock()
    getattr(module, method)(
        server="video", count=3, username=None, user_token="token-1", remote_user_id="remote-1",
    )
    getattr(service, client_method).assert_called_once_with(
        num=3, username=None, user_token="token-1", remote_user_id="remote-1",
    )

    missing = _module_with_service(monkeypatch, module_class, None)
    assert getattr(missing, method)(server="video") is None
