"""
验证馒头站点搜索分类、API 地址选择和请求行为。
"""

# -*- coding: utf-8 -*-
# 此用例覆盖运行时惰性导出，静态检查无法解析该公开入口。
# pylint: disable=no-name-in-module


import pytest

from app.modules.indexer.spider import mtorrent as mtorrent_module
from app.modules.indexer.spider.mtorrent import MTorrentSpider
from app.schemas import MediaType


def _build_indexer() -> dict:
    """
    构造 M-Team API Spider 所需的最小站点配置。
    """
    return {
        "id": "mteam",
        "name": "馒头",
        "domain": "https://xp.m-team.io/",
        "apikey": "mteam-secret",
        "ua": "MoviePilot-Test",
        "proxy": False,
    }


@pytest.fixture()
def mteam_spider(monkeypatch):
    """
    构造不依赖真实数据库配置的 MTorrentSpider。
    """
    monkeypatch.setattr(mtorrent_module, "get_configured_system_config", lambda: None)
    return MTorrentSpider(_build_indexer())


def test_movie_search_keeps_movie_categories(mteam_spider):
    """
    电影搜索应提交电影分区分类。
    """
    params = mteam_spider._MTorrentSpider__get_params("流浪地球", MediaType.MOVIE)

    assert params["categories"] == MTorrentSpider._movie_category


def test_api_domain_can_come_from_site_resource(mteam_spider):
    """
    站点资源提供 API 主机时应优先使用该配置。
    """
    indexer = {
        **_build_indexer(),
        "api_domain": "https://custom-api.example/api",
    }

    assert mteam_spider._MTorrentSpider__resolve_api_domain(indexer) == "custom-api.example"


def test_parse_result_marks_category_media_type(mteam_spider):
    """
    影视分区种子应标记为对应媒体类型，未知分区标记为未知。
    """
    results = mteam_spider._MTorrentSpider__parse_result([
        {"id": "3", "name": "流浪地球 2160p", "category": "419", "size": "1024", "status": {}},
        {"id": "4", "name": "其他资源", "category": "999", "size": "1024", "status": {}},
    ])

    assert [torrent["category"] for torrent in results] == [
        MediaType.MOVIE.value,
        MediaType.UNKNOWN.value,
    ]


def test_restored_candidate_rebuilds_download_link_from_detail_page_id(mteam_spider):
    """
    重启后按详情页链接里的站内 ID 用当前凭据重建下载链接，检查点不保存 API Key。
    """
    import base64
    import json

    from app.modules.indexer import IndexerModule

    site = {**_build_indexer(), "parser": "mTorrent", "cookie": "", "downloader": "qbit"}
    record = {"site": 1, "title": "Show S01E01", "page_url": "https://xp.m-team.io/detail/12345"}
    torrent = IndexerModule.restore_search_torrent(site=site, record=record)
    encoded = torrent.enclosure[1:torrent.enclosure.index("]")]
    assert json.loads(base64.b64decode(encoded))["params"] == {"id": "12345"}
