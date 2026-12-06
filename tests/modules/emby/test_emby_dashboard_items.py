"""
验证 Emby 服务标识发现及仪表盘条目只返回展示数据、不返回跳转链接。
"""

from typing import Any
from unittest.mock import Mock, patch

from app.modules.emby.emby import Emby


class _FakeResponse:
    """
    提供 Emby 接口响应的最小 json 封装。
    """

    def __init__(self, payload: Any):
        """
        保存测试预置的响应体。
        """
        self._payload = payload

    def json(self) -> Any:
        """
        返回测试预置的响应体。
        """
        return self._payload


def _build_client() -> Emby:
    """
    构造绕过真实初始化的 Emby 实例。
    """
    client = Emby.__new__(Emby)
    client._host = "http://emby.local/"
    client._playhost = None
    client._apikey = "api-key"
    client._sync_libraries = []
    client.user = "user-id"
    client.serverid = "server-id"
    return client


def test_get_server_id_falls_back_to_emby_prefixed_system_info() -> None:
    """
    兼容 Emby 反代只暴露 /emby/System/Info 的场景，避免生成 serverId 为空。
    """
    client = _build_client()
    client.serverid = None

    with patch("app.modules.emby.emby.RequestUtils") as request_utils_cls:
        request_utils_cls.return_value.get_res.side_effect = [
            None,
            _FakeResponse({"Id": "server-id"}),
        ]

        server_id = client.get_server_id()

    assert server_id == "server-id"
    assert request_utils_cls.return_value.get_res.call_args_list[0].args[0] == "http://emby.local/System/Info"
    assert request_utils_cls.return_value.get_res.call_args_list[1].args[0] == "http://emby.local/emby/System/Info"


def test_get_latest_returns_item_and_server_ids() -> None:
    """
    最近入库条目返回 Emby item_id 和 server_id 作为展示标识，不再携带跳转链接。
    """
    client = _build_client()
    client.get_user_library_folders = Mock(return_value=[])

    with patch("app.modules.emby.emby.RequestUtils") as request_utils_cls:
        request_utils_cls.return_value.get_res.return_value = _FakeResponse(
            [
                {
                    "Id": "emby-item-id",
                    "ServerId": "item-server-id",
                    "Name": "测试电影",
                    "Type": "Movie",
                    "ProductionYear": 2026,
                }
            ]
        )

        items = client.get_latest()

    assert items[0].id == "emby-item-id"
    assert items[0].item_id == "emby-item-id"
    assert items[0].server_id == "item-server-id"
    assert "link" not in items[0].model_dump()


def test_get_librarys_returns_item_and_server_ids() -> None:
    """
    媒体库卡片返回 Emby 媒体库标识和 server_id，不再携带跳转链接。
    """
    client = _build_client()

    with (
        patch.object(client, "_Emby__get_emby_librarys") as librarys,
        patch.object(client, "_Emby__get_local_image_by_id") as image_by_id,
        patch.object(client, "get_items_count", return_value=0),
    ):
        librarys.return_value = [
            {
                "Id": "library-id",
                "ServerId": "library-server-id",
                "Name": "电影库",
                "CollectionType": "movies",
            }
        ]
        image_by_id.return_value = "http://emby.local/image"

        items = client.get_librarys()

    assert items[0].id == "library-id"
    assert items[0].item_id == "library-id"
    assert items[0].server_id == "library-server-id"
    assert "link" not in items[0].model_dump()
