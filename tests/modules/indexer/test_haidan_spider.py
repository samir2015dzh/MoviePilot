# -*- coding: utf-8 -*-
"""
验证海胆站点种子搜索和结果解析。
"""

# MediaType 使用历史惰性导出入口，Pylint 无法静态解析。
# pylint: disable=no-name-in-module

import pytest

from app.modules.indexer.spider import haidan as haidan_module
from app.modules.indexer.spider.haidan import HaiDanSpider
from app.schemas import MediaType


def _build_indexer() -> dict:
    """
    构造海胆 API Spider 所需的最小站点配置。
    """
    return {
        "id": "haidan",
        "name": "海胆之家",
        "domain": "https://www.haidan.cc/",
        "cookie": "haidan-cookie",
        "ua": "MoviePilot-Test",
        "proxy": False,
    }


@pytest.fixture()
def haidan_spider(monkeypatch):
    """
    构造不依赖真实数据库配置的 HaiDanSpider。
    """
    monkeypatch.setattr(haidan_module, "get_configured_system_config", lambda: None)
    return HaiDanSpider(_build_indexer())


def test_movie_search_keeps_movie_categories(haidan_spider):
    """
    电影搜索应提交电影分区。
    """
    params = haidan_spider._HaiDanSpider__get_params("流浪地球", MediaType.MOVIE)

    assert "cat=401%2C404%2C405" in params or "cat=401,404,405" in params


def test_parse_result_reads_item_category(haidan_spider):
    """
    分类字段取自每条种子，并按影视分区标记媒体类型。
    """
    result = {
        "code": 0,
        "data": {
            "3": {"name": "流浪地球", "category": 401, "size": "1024"},
            "4": {"name": "剧集 S01", "category": 402, "size": "1024"},
        },
    }

    torrents = haidan_spider._HaiDanSpider__parse_result(result)

    assert [torrent["category"] for torrent in torrents] == [
        MediaType.MOVIE.value,
        MediaType.TV.value,
    ]
