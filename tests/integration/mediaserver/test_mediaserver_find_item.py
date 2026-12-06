"""覆盖媒体服务器条目定位与媒体数量统计在 Chain 中的分发契约。"""

from types import SimpleNamespace
from unittest.mock import Mock

from app.chain.mediaserver import MediaServerChain
from app.schemas.dashboard import Statistic
from app.schemas.mediaserver import MediaServerQueryOptions


def test_find_item_skips_stale_ids_and_finds_matching_enabled_server(monkeypatch):
    """跨服务器查找会跳过失效条目，并返回首个 ID 精确匹配的实例。"""
    chain = object.__new__(MediaServerChain)
    configs = [SimpleNamespace(name=""), SimpleNamespace(name="Server A"), SimpleNamespace(name="Server B")]
    monkeypatch.setattr("app.chain.mediaserver.get_mediaserver_configs", lambda: configs)
    matched_item = SimpleNamespace(item_id=None, id="wanted")
    lookup = Mock(
        side_effect=[
            SimpleNamespace(item_id="stale", id="other"),
            matched_item,
        ]
    )
    monkeypatch.setattr(chain, "iteminfo", lookup)

    assert chain.find_item("", query=MediaServerQueryOptions(fields=frozenset())) is None
    result = chain.find_item("wanted")

    assert result == ("Server B", matched_item)
    assert [call.kwargs for call in lookup.call_args_list] == [
        {"server": "Server A", "item_id": "wanted", "query": None},
        {"server": "Server B", "item_id": "wanted", "query": None},
    ]


def test_find_item_honors_explicit_server_and_query(monkeypatch):
    """显式服务器查找只访问指定实例，并将投影参数传给查询。"""
    chain = object.__new__(MediaServerChain)
    query = MediaServerQueryOptions(fields=frozenset())
    item = SimpleNamespace(item_id=None, id="wanted")
    lookup = Mock(return_value=item)
    monkeypatch.setattr(chain, "iteminfo", lookup)
    monkeypatch.setattr(
        "app.chain.mediaserver.get_mediaserver_configs",
        Mock(side_effect=AssertionError("explicit server should skip config lookup")),
    )

    assert chain.find_item("wanted", server="Server A", query=query) == ("Server A", item)
    lookup.assert_called_once_with(server="Server A", item_id="wanted", query=query)


def test_find_item_returns_none_when_no_server_matches(monkeypatch):
    """所有已启用服务器都未返回同一条目标时返回空结果。"""
    chain = object.__new__(MediaServerChain)
    monkeypatch.setattr(
        "app.chain.mediaserver.get_mediaserver_configs",
        lambda: [SimpleNamespace(name="Server A")],
    )
    monkeypatch.setattr(
        chain,
        "iteminfo",
        lambda **_kwargs: SimpleNamespace(item_id="stale", id="other"),
    )

    assert chain.find_item("wanted") is None


def test_media_count_sums_movies_and_series_across_statistics(monkeypatch):
    """媒体总数按各统计项的电影与剧集数量求和，缺失统计时返回 None。"""
    chain = object.__new__(MediaServerChain)
    run_module = Mock(side_effect=[
        [Statistic(movie_count=3, tv_count=4), Statistic(movie_count=None, tv_count=2)],
        [],
    ])
    monkeypatch.setattr(chain, "run_module", run_module)

    assert chain.media_count("Server A") == 9
    assert chain.media_count("Server A") is None
    assert all(
        call.args == ("media_statistic",) and call.kwargs == {"server": "Server A"}
        for call in run_module.call_args_list
    )
