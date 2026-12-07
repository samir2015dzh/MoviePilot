"""
验证搜索计划对非 TMDB 媒体输入的标题与季号归一化。
"""

from app.chain.search.plan import SearchPlanOwner
from app.domain.context import MediaInfo
from app.schemas.types import MediaSource, MediaType


def test_prepare_media_input_normalizes_non_tmdb_title_and_season():
    """
    豆瓣等非 TMDB 输入应从标题中拆出季号，并写回清理后的名称。
    """
    mediainfo = MediaInfo(
        type=MediaType.TV,
        title="测试剧集 第二季",
        media_source=MediaSource.Douban,
        media_id="123",
    )

    prepared = SearchPlanOwner._prepare_media_input(mediainfo)

    assert prepared is mediainfo
    assert prepared.title == "测试剧集"
    assert prepared.season == 2


def test_prepare_media_input_keeps_tmdb_title():
    """
    TMDB 输入已有规范标题，不做标题拆分。
    """
    mediainfo = MediaInfo(type=MediaType.TV, title="测试剧集 第二季", tmdb_id=1)

    prepared = SearchPlanOwner._prepare_media_input(mediainfo)

    assert prepared.title == "测试剧集 第二季"
    assert prepared.season is None
