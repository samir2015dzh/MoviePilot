"""
验证站点分类选择与类型映射，以及 API 站点多选分类优先级和同步、异步请求体。
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.modules.indexer.spider import (
    hddolby,
    mtorrent,
    resolve_category_media_type,
    select_media_categories,
    yema,
)
from app.schemas.types import MediaType


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("selection", [None, "", "single", "multiple"])
@pytest.mark.parametrize(
    ("module", "spider_class", "selected_ids", "default_ids"),
    [
        (mtorrent, mtorrent.MTorrentSpider, ["402", "403"], mtorrent.MTorrentSpider._movie_category),
        (hddolby, hddolby.HddolbySpider, [402, 403], hddolby.HddolbySpider._movie_category),
        (yema, yema.YemaSpider, [5, 6], yema.YemaSpider._movie_category),
    ],
)
def test_search_requests_use_explicit_categories_before_media_type(
    monkeypatch, asynchronous, selection, module, spider_class, selected_ids, default_ids,
):
    """
    单选和多选都优先于电影预置分类，空分类保持旧行为及各站分页单位。
    """
    if module is not yema:
        monkeypatch.setattr(module, "get_configured_system_config", lambda: None)
    spider = spider_class({
        "id": 1, "name": "测试站点", "domain": "https://site.example/",
        "apikey": "offline-key", "ua": "MoviePilot-Test", "proxy": False,
    })
    ids = selected_ids[:1] if selection == "single" else selected_ids
    cat = ",".join(str(category) for category in ids) if selection else selection
    expected_ids = ids if selection else default_ids
    payload = {"success": True, "data": []} if module is not mtorrent else {"code": "0", "data": {"data": []}}
    response = SimpleNamespace(status_code=200, json=lambda: payload)
    request = AsyncMock(return_value=response) if asynchronous else Mock(return_value=response)
    transport = module.AsyncRequestUtils if asynchronous else module.RequestUtils
    monkeypatch.setattr(transport, "post_res", request)

    arguments = {"keyword": "关键词", "mtype": MediaType.MOVIE, "page": 2, "cat": cat}
    result = asyncio.run(spider.async_search(**arguments)) if asynchronous else spider.search(**arguments)

    assert result == (False, [])
    requests = [call.kwargs["json"] for call in request.call_args_list]
    if module is yema:
        assert [body["categoryId"] for body in requests] == expected_ids
        assert all(body["pageParam"] == {"current": 3, "pageSize": 40} for body in requests)
        assert all(body["keyword"] == "关键词" for body in requests)
    else:
        assert len(requests) == 1
        assert requests[0]["categories"] == expected_ids
        page_key = "pageNumber" if module is mtorrent else "page_number"
        assert requests[0][page_key] == (3 if module is mtorrent else 2)
        assert requests[0]["keyword"] == "关键词"


_SITE_CATEGORY = {
    "movie": [{"id": 401}, {"id": 404}, {"cat": "无 ID"}],
    "tv": [{"id": 402}, {"id": 404}, "invalid"],
}


@pytest.mark.parametrize(
    ("category", "mtype", "expected_ids"),
    [
        (None, MediaType.MOVIE, []),
        ({}, None, []),
        (_SITE_CATEGORY, MediaType.MOVIE, [401, 404, None]),
        (_SITE_CATEGORY, MediaType.TV, [402, 404, None]),
        (_SITE_CATEGORY, None, [401, 404, None, 402, 404, None]),
        ({"movie": [{"id": 401}]}, MediaType.TV, []),
    ],
)
def test_select_media_categories_follows_media_type(category, mtype, expected_ids):
    """
    指定影视类型只取对应分组，未指定类型合并电影与剧集分组，缺失配置返回空列表。
    """
    cats = select_media_categories(category, mtype)

    assert [cat.get("id") if isinstance(cat, dict) else None for cat in cats] == expected_ids


@pytest.mark.parametrize(
    ("category_value", "category", "expected"),
    [
        (401, _SITE_CATEGORY, MediaType.MOVIE),
        ("402", _SITE_CATEGORY, MediaType.TV),
        ("404", _SITE_CATEGORY, MediaType.UNKNOWN),
        ("999", _SITE_CATEGORY, MediaType.UNKNOWN),
        (None, _SITE_CATEGORY, MediaType.UNKNOWN),
        ("401", None, MediaType.UNKNOWN),
    ],
)
def test_resolve_category_media_type_requires_unique_match(category_value, category, expected):
    """
    分类 ID 只在唯一命中电影或剧集分组时确定类型，缺失、未命中或同时命中均为未知。
    """
    assert resolve_category_media_type(category_value, category) is expected
