"""
验证 Emby 媒体库条目数量查询。
"""

from unittest.mock import patch

from app.modules.emby.emby import Emby


class _FakeResponse:
    """
    模拟媒体服务器 HTTP 响应。
    """

    def __init__(self, payload: dict, status_code: int = 200):
        """
        保存响应数据和状态码。
        """
        self._payload = payload
        self.status_code = status_code

    def json(self) -> dict:
        """
        返回模拟的 JSON 数据。
        """
        return self._payload


def test_emby_items_count_uses_recursive_type_filter():
    """
    Emby 应通过递归类型过滤查询媒体库总数。
    """
    client = Emby.__new__(Emby)
    client._host = "http://media.local/"
    client._apikey = "token"
    client.user = "user-id"

    with patch("app.modules.emby.emby.RequestUtils") as request_utils_cls:
        request_utils_cls.return_value.get_res.return_value = _FakeResponse(
            {"TotalRecordCount": 23}
        )
        result = client.get_items_count("library-id")

    assert result == 23
    args = request_utils_cls.return_value.get_res.call_args.args
    assert args[0] == "http://media.local/emby/Users/user-id/Items"
    assert args[1]["Recursive"] == "true"
    assert args[1]["IncludeItemTypes"] == "Movie,Series"
    assert args[1]["Limit"] == 0
