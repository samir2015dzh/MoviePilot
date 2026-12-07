"""
验证刮削文档领域生成与 NFO 读写语义。
"""

import importlib
import xml.etree.ElementTree as ET

from app.domain.context import MediaInfo
from app.domain.scraper import MediaScraperHelper, NfoReader
from app.schemas.types import MediaSource, MediaType


def test_nfo_reader_reads_values_after_scraper_consolidation(tmp_path):
    """
    合并后的 scraper 模块应继续读取单值和重复 NFO 元素。
    """
    nfo_path = tmp_path / "movie.nfo"
    nfo_path.write_text(
        "<movie><title>MoviePilot</title><genre>剧情</genre><genre>音乐</genre></movie>",
        encoding="utf-8",
    )

    reader = NfoReader(nfo_path)

    assert reader.get_element_value("title") == "MoviePilot"
    assert [element.text for element in reader.get_elements("genre")] == [
        "剧情",
        "音乐",
    ]


def test_legacy_nfo_import_reuses_scraper_module():
    """
    旧插件 NFO 导入路径应映射到合并后的 scraper 模块。
    """
    legacy = importlib.import_module("app.helper.nfo")
    canonical = importlib.import_module("app.domain.scraper")

    assert legacy is canonical
    assert legacy.NfoReader is NfoReader


def _imdb_series() -> MediaInfo:
    """
    构造带单集独立身份的 IMDb 剧集媒体信息。
    """
    return MediaInfo(
        type=MediaType.TV,
        title="测试剧集",
        media_source=MediaSource.IMDb,
        media_id="tt0000001",
        season_info=[
            {"season_number": 2, "episodes": []},
            {
                "season_number": 1,
                "episodes": [
                    {"episode_number": 1, "id": "tt0000011"},
                    {"episode_number": 2, "id": "tt0000012"},
                ],
            },
        ],
    )


def test_imdb_episode_nfo_uses_episode_identity_instead_of_series_identity():
    """
    IMDb 单集 NFO 使用单集自己的身份，缺少单集身份时不回退到剧集主 ID。
    """
    found = ET.fromstring(MediaScraperHelper.get_metadata_nfo(_imdb_series(), season=1, episode=2))
    missing = ET.fromstring(MediaScraperHelper.get_metadata_nfo(_imdb_series(), season=1, episode=9))

    unique_id = found.find("uniqueid")
    assert unique_id is not None
    assert unique_id.text == "tt0000012"
    assert unique_id.get("type") == str(MediaSource.IMDb)
    assert unique_id.get("default") == "true"
    assert missing.find("uniqueid") is None


def test_movie_nfo_writes_shared_people_and_company_nodes():
    """
    电影 NFO 写入主身份、类型、出品公司、导演和演员节点，并跳过空值与非字典演员。
    """
    mediainfo = MediaInfo(
        type=MediaType.MOVIE,
        title="测试电影",
        media_source=MediaSource.TMDB,
        media_id="550",
        genres=[{"name": "剧情"}, "悬疑", {"name": ""}],
        production_companies=[{"name": "片厂"}, "发行"],
        directors=[{"name": "导演甲"}, "导演乙"],
        actors=[
            {"name": "演员甲", "character": "角色甲", "avatar": {"medium": "https://img.example/a.jpg"}},
            {"name": "演员乙", "role": "角色乙", "images": "not-a-dict"},
            "不是字典",
        ],
    )

    document = ET.fromstring(MediaScraperHelper.get_metadata_nfo(mediainfo))

    assert document.tag == "movie"
    assert document.findtext("uniqueid") == "550"
    assert [node.text for node in document.findall("genre")] == ["剧情", "悬疑"]
    assert [node.text for node in document.findall("studio")] == ["片厂", "发行"]
    assert [node.text for node in document.findall("director")] == ["导演甲", "导演乙"]
    actors = document.findall("actor")
    assert [actor.findtext("role") for actor in actors] == ["角色甲", "角色乙"]
    assert actors[0].findtext("thumb") == "https://img.example/a.jpg"
    assert actors[1].find("thumb") is None


def test_metadata_nfo_and_images_return_empty_for_missing_media():
    """
    缺少媒体信息时不生成 NFO 和图片清单。
    """
    assert MediaScraperHelper.get_metadata_nfo(None) is None
    assert MediaScraperHelper.get_metadata_img(None) == {}


def test_metadata_images_keep_known_extensions_and_skip_seasons():
    """
    主媒体图片保留可识别扩展名，未知扩展名回退为 jpg，季和单集不生成图片。
    """
    mediainfo = MediaInfo(
        type=MediaType.MOVIE,
        poster_path="https://img.example/poster.PNG?size=large",
        backdrop_path="https://img.example/backdrop.gif",
    )

    assert MediaScraperHelper.get_metadata_img(mediainfo) == {
        "poster.png": "https://img.example/poster.PNG?size=large",
        "backdrop.jpg": "https://img.example/backdrop.gif",
    }
    assert MediaScraperHelper.get_metadata_img(mediainfo, season=1) == {}
