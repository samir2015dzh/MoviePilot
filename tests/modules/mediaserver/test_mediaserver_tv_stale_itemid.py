"""
验证媒体服务器缓存条目标识失效时的剧集查询回退。
"""

from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.modules.emby.emby import Emby
from app.schemas.types import MediaSource


class _FakeResponse:
    """
    提供媒体服务器接口响应的最小json封装。
    """

    def __init__(self, payload: dict):
        """
        保存模拟接口的响应内容与状态，避免实际网络请求。
        """
        self._payload = payload
        self.status_code = 200

    def json(self):
        """
        返回测试预置的响应体。
        """
        return self._payload

    def close(self):
        """
        保留响应释放接缝，测试替身不持有网络资源。
        """


def test_emby_tv_episodes_fallback_when_cached_item_id_missing() -> None:
    """
    Emby缓存ID失效时，应重新搜索剧集ID后再查询集信息。
    """
    client = Emby.__new__(Emby)
    client._host = "http://emby.local/"
    client._apikey = "api-key"
    client.user = "user-id"
    client.get_iteminfo = Mock(
        side_effect=[
            None,
            SimpleNamespace(media_source=MediaSource.TMDB, media_id="12345"),
        ]
    )
    client._Emby__get_emby_series_id_by_name = Mock(return_value="new-series-id")

    with patch("app.modules.emby.emby.RequestUtils") as request_utils_cls:
        request_utils_cls.return_value.get_res.return_value = _FakeResponse(
            {"Items": [{"ParentIndexNumber": 1, "IndexNumber": 1}]}
        )

        item_id, episodes = client.get_tv_episodes(
            item_id="old-series-id",
            title="测试剧集",
            year="2026",
            media_source=MediaSource.TMDB,
            media_id="12345",
        )

    assert item_id == "new-series-id"
    assert episodes == {1: [1]}
    client._Emby__get_emby_series_id_by_name.assert_called_once_with("测试剧集", "2026")
