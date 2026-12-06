"""
验证媒体服务器仪表盘区分成功空结果与查询失败。
"""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from fastapi import HTTPException

from app.api.endpoints.mediaserver import latest, library, playing
from app.chain.mediaserver import MediaServerChain
from app.modules.emby.emby import Emby
from app.schemas.mediaserver import MediaServerField, MediaServerPlayItem, MediaServerQueryOptions


@pytest.mark.parametrize(
    ("endpoint", "chain_method", "kwargs"),
    [
        (latest, "latest", {"server": "home", "count": 20}),
        (playing, "playing", {"server": "home", "count": 12}),
        (library, "librarys", {"server": "home", "hidden": True}),
    ],
)
def test_dashboard_media_endpoints_preserve_successful_empty_results(
    endpoint,
    chain_method,
    kwargs,
):
    """
    媒体服务器成功返回空列表时，Dashboard 接口应保留真实空结果。
    """
    with patch("app.api.endpoints.mediaserver.MediaServerChain") as chain_cls:
        getattr(chain_cls.return_value, chain_method).return_value = []

        result = endpoint(
            **kwargs,
            userinfo=SimpleNamespace(username="alice"),
        )

    assert result == []


@pytest.mark.parametrize(
    ("endpoint", "chain_method", "kwargs"),
    [
        (latest, "latest", {"server": "home", "count": 20}),
        (playing, "playing", {"server": "home", "count": 12}),
        (library, "librarys", {"server": "home", "hidden": True}),
    ],
)
def test_dashboard_media_endpoints_report_upstream_failures(
    endpoint,
    chain_method,
    kwargs,
):
    """
    媒体服务器请求失败时，Dashboard 接口不得把 None 折叠为空列表。
    """
    with patch("app.api.endpoints.mediaserver.MediaServerChain") as chain_cls:
        getattr(chain_cls.return_value, chain_method).return_value = None

        with pytest.raises(HTTPException) as exc_info:
            endpoint(
                **kwargs,
                userinfo=SimpleNamespace(username="alice"),
            )

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "媒体服务器请求失败"


@pytest.mark.parametrize(
    ("method_name", "run_method"),
    [
        ("latest", "mediaserver_latest"),
        ("playing", "mediaserver_playing"),
        ("librarys", "mediaserver_librarys"),
    ],
)
def test_media_server_chain_preserves_none_from_provider(method_name, run_method):
    """
    媒体服务器处理链应保留提供方失败状态，交由接口层转换为明确错误。
    """
    chain = MediaServerChain.__new__(MediaServerChain)
    chain.run_module = lambda method, **kwargs: None

    result = getattr(chain, method_name)(server="home")

    assert result is None


@pytest.mark.parametrize("page", [None, 1])
def test_latest_queries_local_username_and_requests_user_state(page):
    """
    最新入库按当前 MoviePilot 用户名查询并请求观看状态，不附带跳转链接投影，缺失值不补零。

    :param page: 无分页或第一页查询
    """
    rows = [
        MediaServerPlayItem(id="series", item_type="Series", played=False, unplayed_count=8),
        MediaServerPlayItem(id="unknown", item_type="Series"),
    ]
    with patch("app.api.endpoints.mediaserver.MediaServerChain") as chain_cls:
        chain_cls.return_value.latest.return_value = rows
        result = latest(server="home", count=20, page=page, userinfo=SimpleNamespace(username="alice"))

    options = chain_cls.return_value.latest.call_args.kwargs
    assert options["username"] == "alice"
    assert "user_token" not in options
    assert options["query"].includes(MediaServerField.USER_STATE)
    assert result[0].unplayed_count == 8
    assert result[1].unplayed_count is None
    assert result[1].played is None


@pytest.mark.parametrize(
    ("endpoint", "chain_method", "kwargs"),
    [
        (playing, "playing", {"server": "home", "count": 12}),
        (library, "librarys", {"server": "home", "hidden": True}),
    ],
)
def test_playing_and_library_query_local_username(endpoint, chain_method, kwargs):
    """
    正在观看和媒体库列表一律按 MoviePilot 用户名查询，不附带用户级令牌。
    """
    with patch("app.api.endpoints.mediaserver.MediaServerChain") as chain_cls:
        getattr(chain_cls.return_value, chain_method).return_value = []
        result = endpoint(**kwargs, userinfo=SimpleNamespace(username="alice"))

    assert result == []
    options = getattr(chain_cls.return_value, chain_method).call_args.kwargs
    assert options["username"] == "alice"
    assert "user_token" not in options


def _fake_http_response(payload, status_code: int = 200):
    """
    构造满足 requests 布尔语义与关闭协议的轻量响应替身。
    """
    response = SimpleNamespace(
        status_code=status_code,
        json=Mock(return_value=payload),
        close=Mock(),
    )
    return response if status_code < 400 else type(
        "_ErrorResponse",
        (),
        {
            "status_code": status_code,
            "json": Mock(return_value=payload),
            "close": Mock(),
            "__bool__": lambda _self: False,
        },
    )()


def test_emby_resume_and_librarys_match_username_then_admin(monkeypatch):
    """
    Emby 使用管理员 API 密钥按用户名匹配用户（匹配不上由 get_user 回退管理员）。
    """
    module_path = "app.modules.emby.emby"
    client = Emby.__new__(Emby)
    client._host = "http://media.test/"
    client._apikey = "admin-key"
    client._playhost = None
    client._sync_libraries = []
    client.user = "admin-id"
    client.serverid = "srv-1"
    client.get_user = Mock(return_value="matched-or-admin-id")
    client.get_user_library_folders = Mock(return_value=[])

    calls: list[tuple[str, dict]] = []

    def fake_get_res(url: str, params=None):
        calls.append((url, dict(params or {})))
        if url.endswith("/Views"):
            return _fake_http_response({"Items": [{"Id": "lib-a", "Name": "电影", "CollectionType": "movies"}]})
        if url.endswith("/Items/Resume"):
            return _fake_http_response({"Items": []})
        return _fake_http_response({})

    http = Mock()
    http.get_res.side_effect = fake_get_res
    monkeypatch.setattr(f"{module_path}.RequestUtils", Mock(return_value=http))

    libraries = client.get_librarys(username="alice", query=MediaServerQueryOptions(fields=frozenset()))
    resumes = client.get_resume(num=5, username="alice", query=MediaServerQueryOptions(fields=frozenset()))

    assert libraries is not None and len(libraries) == 1
    assert resumes == []
    assert client.get_user.call_count == 2
    assert all(params.get("api_key") == "admin-key" for _, params in calls)
    assert any("Users/matched-or-admin-id/Views" in url for url, _ in calls)
    assert any("Users/matched-or-admin-id/Items/Resume" in url for url, _ in calls)


def test_emby_authenticate_supports_empty_password(monkeypatch):
    """
    Emby 辅助登录认证支持空密码账号，并返回访问令牌。
    """
    module_path = "app.modules.emby.emby"
    client = Emby.__new__(Emby)
    client._host = "http://media.test/"
    client._apikey = "admin-key"

    http = Mock()
    http.post_res.return_value = _fake_http_response(
        {"AccessToken": "tok-nopwd", "User": {"Id": "uid-nopwd", "Name": "kid"}}
    )
    monkeypatch.setattr(f"{module_path}.RequestUtils", Mock(return_value=http))

    assert client.authenticate("kid", "") == "tok-nopwd"
    sent_body = http.post_res.call_args.kwargs["data"]
    assert '"Username": "kid"' in sent_body
    assert '"Pw": ""' in sent_body
