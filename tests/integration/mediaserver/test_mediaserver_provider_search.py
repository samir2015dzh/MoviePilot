"""覆盖媒体服务器搜索在 Chain 与各服务端适配器之间的分发契约。"""

from types import SimpleNamespace
from unittest.mock import Mock

from app.chain.mediaserver import MediaServerChain
from app.modules.emby import EmbyModule
from app.schemas.dashboard import Statistic
from app.schemas.mediaserver import MediaServerPlayItem, MediaServerQueryOptions
from app.schemas.types import MediaType


def test_emby_module_tags_search_results_with_config_name(monkeypatch):
    """Emby 模块将实例搜索结果标记为对应的配置名称。"""
    module = object.__new__(EmbyModule)
    first_item = MediaServerPlayItem(item_id="first", type=MediaType.TV.value)
    second_item = MediaServerPlayItem(item_id="second", type=MediaType.MOVIE.value)
    first_server = Mock(search_library=Mock(return_value=[first_item]))
    second_server = Mock(search_library=Mock(return_value=[second_item]))
    monkeypatch.setattr(
        EmbyModule,
        "get_instances",
        lambda _self: {"Server A": first_server, "Server B": second_server},
    )

    results = module.mediaserver_search("keyword", [MediaType.TV.value], 12)

    assert [(item.server, item.item_id) for item in results] == [
        ("Server A", "first"),
        ("Server B", "second"),
    ]
    first_server.search_library.assert_called_once_with("keyword", [MediaType.TV.value], 12, library_id=None)
    second_server.search_library.assert_called_once_with("keyword", [MediaType.TV.value], 12, library_id=None)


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


def test_search_library_handles_empty_results_defaults_and_limit_bounds(monkeypatch):
    """搜索会跳过空关键字、填充默认类型并限制适配器请求数量。"""
    chain = object.__new__(MediaServerChain)
    missing_id = MediaServerPlayItem(type=MediaType.TV.value)
    run_module = Mock(side_effect=[None, [missing_id]])
    monkeypatch.setattr(chain, "run_module", run_module)

    assert chain.search_library("  ", limit=20) == []
    assert chain.search_library(" keyword ", types=[], limit=0) == []
    assert chain.search_library("keyword", types=[MediaType.TV.value], limit=100) == []

    assert [call.kwargs for call in run_module.call_args_list] == [
        {"keyword": "keyword", "types": [MediaType.MOVIE.value, MediaType.TV.value], "limit": 1},
        {"keyword": "keyword", "types": [MediaType.TV.value], "limit": 50},
    ]
    assert all(call.args == ("mediaserver_search",) for call in run_module.call_args_list)


def test_search_library_signs_deduplicates_and_limits_results(monkeypatch):
    """搜索结果按服务器和条目标识去重、签名图片并遵守返回上限。"""
    chain = object.__new__(MediaServerChain)
    first_item = MediaServerPlayItem(
        item_id="same", server="Server A", type=MediaType.TV.value, image="poster-a"
    )
    duplicate_item = MediaServerPlayItem(
        item_id="same", server="Server A", type=MediaType.TV.value, image="duplicate-poster"
    )
    second_item = MediaServerPlayItem(
        item_id="movie", server="Server A", type=MediaType.MOVIE.value, image="poster-b"
    )
    other_server_item = MediaServerPlayItem(
        item_id="same", server="Server B", type=MediaType.TV.value, image="poster-c"
    )
    invalid_id_item = MediaServerPlayItem(type=MediaType.TV.value)
    invalid_type_item = MediaServerPlayItem(
        item_id="unknown", server="Server A", type="未知"
    )
    run_module = Mock(
        return_value=[
            first_item,
            duplicate_item,
            second_item,
            other_server_item,
            invalid_id_item,
            invalid_type_item,
        ]
    )
    sign_image = Mock(side_effect=lambda image: f"signed:{image}")
    monkeypatch.setattr(chain, "run_module", run_module)
    monkeypatch.setattr(chain, "_sign_image_url", sign_image)

    results = chain.search_library("  keyword  ", limit=2)

    assert results == [first_item, second_item]
    assert [item.image for item in results] == ["signed:poster-a", "signed:poster-b"]
    assert [call.args for call in sign_image.call_args_list] == [
        ("poster-a",),
        ("poster-b",),
        ("poster-c",),
    ]
    run_module.assert_called_once_with(
        "mediaserver_search",
        keyword="keyword",
        types=[MediaType.MOVIE.value, MediaType.TV.value],
        limit=2,
    )


def test_search_library_forwards_server_and_library_scope(monkeypatch):
    """指定媒体服务器和媒体库时，搜索只在该范围内向适配器请求。"""
    chain = object.__new__(MediaServerChain)
    run_module = Mock(return_value=[])
    monkeypatch.setattr(chain, "run_module", run_module)

    assert chain.search_library("keyword", limit=5, server="Server A", library_id="lib-1") == []
    assert chain.search_library("keyword", limit=5, server="", library_id="") == []

    assert [call.kwargs for call in run_module.call_args_list] == [
        {
            "keyword": "keyword",
            "types": [MediaType.MOVIE.value, MediaType.TV.value],
            "limit": 5,
            "server": "Server A",
            "library_id": "lib-1",
        },
        {"keyword": "keyword", "types": [MediaType.MOVIE.value, MediaType.TV.value], "limit": 5},
    ]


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
