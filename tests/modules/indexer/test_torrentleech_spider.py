"""
验证 TorrentLeech 搜索地址、分类投影和代理配置。
"""

import asyncio
from typing import Any, Optional

import pytest

from app.modules.indexer.spider import torrentleech as torrentleech_module
from app.modules.indexer.spider.torrentleech import TorrentLeech
from app.schemas.types import MediaType


class _FakeResponse:
    """
    构造 TorrentLeech 搜索测试使用的最小 JSON 响应。
    """

    status_code = 200

    def __init__(self, torrents: Optional[list[dict[str, Any]]] = None):
        """
        保存回放的种子列表。

        :param torrents: 接口返回的 torrentList 内容
        """
        self._torrents = torrents if torrents is not None else []

    def json(self) -> dict[str, Any]:
        """
        返回 TorrentLeech 列表接口结构。

        :return: 包含 torrentList 的响应字典
        """
        return {"torrentList": self._torrents}


def _build_indexer(proxy: bool = False) -> dict[str, Any]:
    """
    构造 TorrentLeech 搜索所需的最小站点配置。

    :param proxy: 是否启用站点代理
    :return: 站点索引配置
    """
    return {
        "id": "torrentleech",
        "name": "TorrentLeech",
        "domain": "https://www.torrentleech.org/",
        "ua": "MoviePilot-Test",
        "proxy": proxy,
        "timeout": 30 if proxy else None,
        "category": {
            "movie": [{"id": 8, "cat": "Movies"}, {"id": 9, "cat": "Movies"}],
            "tv": [{"id": 26, "cat": "TV"}, {"id": 32, "cat": "TV"}],
        },
    }


def _movie_torrents() -> list[dict[str, Any]]:
    """
    构造一条电影分类和一条其他分类的接口记录。

    :return: TorrentLeech 种子记录
    """
    return [
        {
            "fid": 101,
            "filename": "movie.torrent",
            "name": "Movie 2026",
            "categoryID": 8,
            "addedTimestamp": 1767225600,
            "size": 2048,
            "seeders": 5,
            "leechers": 2,
            "completed": 9,
            "download_multiplier": 0,
            "imdbID": "tt1234567",
        },
        {
            "fid": 102,
            "filename": "other.torrent",
            "name": "Other 2026",
            "categoryID": 99,
            "addedTimestamp": 1767225600,
            "size": 1024,
        },
    ]


def _capture_sync_requests(monkeypatch: pytest.MonkeyPatch, response: Any) -> list[dict[str, Any]]:
    """
    替换同步请求出口并记录请求地址与代理参数。

    :param monkeypatch: 隔离 HTTP 客户端的测试夹具
    :param response: 回放的响应对象
    :return: 每次请求的地址与客户端参数记录
    """
    calls: list[dict[str, Any]] = []

    class _FakeRequestUtils:
        """
        记录构造参数并回放响应的同步请求替身。
        """

        def __init__(self, **kwargs: Any):
            """
            保存请求客户端参数。
            """
            self._kwargs = kwargs

        def get_res(self, url: str) -> Any:
            """
            记录请求地址并返回预设响应。
            """
            calls.append({"url": url, **self._kwargs})
            return response

    monkeypatch.setattr(torrentleech_module, "RequestUtils", _FakeRequestUtils)
    return calls


def test_typed_search_uses_configured_categories_and_marks_results(monkeypatch):
    """
    电影搜索按资源分类构造精确查询，命中分类的结果标记为电影，其余标记为未知。
    """
    calls = _capture_sync_requests(monkeypatch, _FakeResponse(_movie_torrents()))

    error, torrents = TorrentLeech(_build_indexer()).search("Movie 2026", MediaType.MOVIE)

    assert error is False
    assert calls[0]["url"] == (
        "https://www.torrentleech.org/torrents/browse/list/categories/8,9/"
        "exact/1/query/Movie%202026"
    )
    assert [torrent["category"] for torrent in torrents] == [
        MediaType.MOVIE.value,
        MediaType.UNKNOWN.value,
    ]
    assert torrents[0] == {
        "title": "Movie 2026",
        "enclosure": "https://www.torrentleech.org/download/101/movie.torrent",
        "pubdate": torrents[0]["pubdate"],
        "size": 2048,
        "seeders": 5,
        "peers": 2,
        "grabs": 9,
        "downloadvolumefactor": 0,
        "uploadvolumefactor": 1,
        "page_url": "https://www.torrentleech.org/torrent/101",
        "imdbid": "tt1234567",
        "category": MediaType.MOVIE.value,
    }
    assert torrents[0]["pubdate"]


@pytest.mark.parametrize("mtype", [None, MediaType.COLLECTION])
def test_search_without_mapped_category_uses_generic_url(monkeypatch, mtype):
    """
    未指定或无分类映射的媒体类型搜索全部分类，且结果不附加分类标记。
    """
    calls = _capture_sync_requests(monkeypatch, _FakeResponse(_movie_torrents()[:1]))

    error, torrents = TorrentLeech(_build_indexer()).search("Movie 2026", mtype)

    assert error is False
    assert calls[0]["url"] == "https://www.torrentleech.org/torrents/browse/list/query/Movie%202026"
    assert len(torrents) == 1
    assert "category" not in torrents[0]


def test_proxy_indexer_browse_uses_next_page_and_site_timeout(monkeypatch):
    """
    空关键词按从 1 开始的页码浏览，启用代理的站点使用全局代理和站点超时。
    """
    monkeypatch.setattr(
        torrentleech_module,
        "get_runtime_setting",
        lambda key, default=None: {"http": "http://proxy.local:7890"} if key == "PROXY" else default,
    )
    calls = _capture_sync_requests(monkeypatch, _FakeResponse([]))

    error, torrents = TorrentLeech(_build_indexer(proxy=True)).search("", page=1)

    assert (error, torrents) == (False, [])
    assert calls[0]["url"] == "https://www.torrentleech.org/torrents/browse/list/page/2"
    assert calls[0]["proxies"] == {"http": "http://proxy.local:7890"}
    assert calls[0]["timeout"] == 30


def test_async_browse_uses_same_page_contract(monkeypatch):
    """
    异步浏览与同步浏览使用相同的页码换算和结果解析。
    """
    calls: list[str] = []

    class _FakeAsyncRequestUtils:
        """
        记录异步请求地址并回放响应的替身。
        """

        def __init__(self, **_kwargs: Any):
            """
            忽略请求客户端参数。
            """

        async def get_res(self, url: str) -> Any:
            """
            记录请求地址并返回预设响应。
            """
            calls.append(url)
            return _FakeResponse(_movie_torrents()[:1])

    monkeypatch.setattr(torrentleech_module, "AsyncRequestUtils", _FakeAsyncRequestUtils)

    error, torrents = asyncio.run(TorrentLeech(_build_indexer()).async_search("", page=None))

    assert error is False
    assert calls == ["https://www.torrentleech.org/torrents/browse/list/page/1"]
    assert [torrent["title"] for torrent in torrents] == ["Movie 2026"]
