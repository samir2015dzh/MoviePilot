"""
验证站点索引、字幕与缓存适配器对缺失配置及可选后端的处理。
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.application.rss import RssHelper
from app.modules.indexer.spider.hddolby import HddolbySpider
from app.modules.themoviedb.cache import TmdbCache


def test_hddolby_unconfigured_search_does_not_open_connection(monkeypatch):
    """
    未配置搜索地址时同步和异步入口均返回失败，不创建网络客户端。
    """
    spider = HddolbySpider({})
    request = Mock(side_effect=AssertionError("未配置地址不应发起请求"))
    monkeypatch.setattr("app.modules.indexer.spider.hddolby.RequestUtils", request)
    monkeypatch.setattr("app.modules.indexer.spider.hddolby.AsyncRequestUtils", request)
    assert spider.search("Demo") == (True, [])
    assert asyncio.run(spider.async_search("Demo")) == (True, [])
    request.assert_not_called()


def test_rss_link_without_site_module_is_a_readable_error(monkeypatch):
    """
    没有 RSS 协议 Module 时明确失败，不发送无法确定目标的请求。
    """
    helper = RssHelper()
    monkeypatch.setattr("app.startup.composition.site._SiteModuleCatalog.get_running_modules", staticmethod(lambda _method: []))
    http = Mock()
    browser = Mock()
    monkeypatch.setattr("app.application.rss._require_rss_ports", Mock(return_value=(http, browser, Mock())))
    assert helper.get_rss_link("https://site.test", "cookie", "ua") == ("", "获取 https://site.test RSS链接失败：RSS 站点协议 Module 不可用")
    assert http.mock_calls == []
    assert browser.mock_calls == []


def test_tmdb_cache_without_file_backend_does_not_persist():
    """
    文件后端尚未装配时恢复和保存均停止，保留内存缓存而不访问空对象。
    """
    cache = object.__new__(TmdbCache)
    cache._cache = SimpleNamespace(is_redis=Mock(return_value=False))
    cache._file_cache = None
    cache._legacy_file_cache = None
    assert cache._restore() is None
    assert cache.save(force=True) is None


@pytest.mark.parametrize("value", [{}, [], "invalid", None])
def test_tmdb_cache_invalid_entry_returns_miss(value, monkeypatch):
    """
    空字典与非字典缓存条目均按未命中处理，不把无效类型交给识别调用方。
    """
    cache = object.__new__(TmdbCache)
    cache._cache = SimpleNamespace(get=Mock(return_value=value), is_redis=Mock(return_value=False))
    cache._file_cache = None
    cache._legacy_file_cache = None
    cache._expires_at = {}
    monkeypatch.setattr(cache, "_TmdbCache__get_key", Mock(return_value="demo"))
    assert cache.get(SimpleNamespace()) == {}
