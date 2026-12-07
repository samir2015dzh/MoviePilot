"""
内置媒体来源投影与分类能力声明的一致性测试。
"""

from collections.abc import Iterable

from app.domain.classification.facts import build_classification_facts
from app.domain.classification.sources import (
    FIXTURE_CLASSIFICATION_SOURCES,
    builtin_source_field_support,
)
from app.domain.context import MediaInfo
from app.schemas.category import ClassificationFacts
from app.schemas.types import MediaSource, MediaType


def _facts(items: Iterable[object]) -> tuple[ClassificationFacts, ...]:
    """
    把来源投影对象批量转换为分类事实快照。
    """
    return tuple(build_classification_facts(item) for item in items)


def _fact_value(facts: ClassificationFacts, field_id: str) -> object:
    """
    按字段目录 ID 读取强类型事实值。
    """
    section_name, field_name = field_id.split(".", 1)
    section = getattr(facts, section_name)
    return getattr(section, field_name) if section is not None else None


def _tmdb_fixtures() -> tuple[ClassificationFacts, ...]:
    """
    构造 TMDB 详情与摘要投影。
    """
    return _facts(
        [
            MediaInfo(
                tmdb_info={
                    "id": 101,
                    "media_type": "tv",
                    "name": "示例动画",
                    "first_air_date": "2024-01-01",
                    "original_language": "ja",
                    "origin_country": ["JP"],
                    "genre_ids": [16, 18],
                    "genres": [
                        {"id": 16, "name": "Animation"},
                        {"id": 18, "name": "Drama"},
                    ],
                    "adult": False,
                    "episode_run_time": [24],
                    "content_rating": "TV-14",
                    "production_companies": [{"name": "Studio A"}],
                    "networks": [{"name": "Network A"}],
                }
            ),
            MediaInfo(
                tmdb_info={
                    "id": 102,
                    "media_type": "tv",
                    "name": "摘要条目",
                    "first_air_date": "2024",
                }
            ),
        ]
    )


def _douban_fixtures() -> tuple[ClassificationFacts, ...]:
    """
    构造豆瓣影视详情投影。
    """
    return _facts(
        [
            MediaInfo(
                douban_info={
                    "id": "201",
                    "title": "示例电影",
                    "subtype": "movie",
                    "year": "2023",
                    "genres": ["剧情", "动画"],
                    "countries": ["中国大陆"],
                    "durations": ["108分钟"],
                }
            ),
            MediaInfo(
                douban_info={
                    "id": "202",
                    "title": "摘要电影",
                    "target_type": "movie",
                    "year": "2024",
                }
            ),
        ]
    )


_SOURCE_FIXTURE_BUILDERS = {
    MediaSource.TMDB.value: _tmdb_fixtures,
    MediaSource.Douban.value: _douban_fixtures,
}


def test_source_capability_declarations_match_real_projection_fixtures() -> None:
    """
    可用能力必须有真实正例，部分能力还必须保留缺失样本。
    """
    for media_source in FIXTURE_CLASSIFICATION_SOURCES:
        fixtures = _SOURCE_FIXTURE_BUILDERS[media_source]()
        support = builtin_source_field_support(media_source)

        for field_id, level in support.items():
            availability = [_fact_value(facts, field_id) is not None for facts in fixtures]
            if level in {"native", "derived"}:
                assert any(availability), f"{media_source} 的 {field_id} 缺少正例"
            elif level == "partial":
                assert any(availability), f"{media_source} 的 {field_id} 缺少部分支持正例"
                assert not all(availability), f"{media_source} 的 {field_id} 应提供缺失样本"


def test_unavailable_source_fields_remain_missing_in_real_fixtures() -> None:
    """
    声明不可用的字段不能因领域默认值而伪装成来源事实。
    """
    for media_source in FIXTURE_CLASSIFICATION_SOURCES:
        fixtures = _SOURCE_FIXTURE_BUILDERS[media_source]()
        support = builtin_source_field_support(media_source)

        for field_id, level in support.items():
            if level != "unavailable":
                continue
            assert all(
                _fact_value(facts, field_id) is None for facts in fixtures
            ), f"{media_source} 的 {field_id} 声明不可用但 fixture 存在值"


def test_source_fixtures_cover_every_builtin_catalog_source() -> None:
    """
    能力目录新增内置来源时必须同步提供真实投影 fixture。
    """
    assert tuple(_SOURCE_FIXTURE_BUILDERS) == FIXTURE_CLASSIFICATION_SOURCES


def test_country_and_genre_normalization_produce_cross_source_keys() -> None:
    """
    来源名称差异必须收敛为稳定国家代码和类型键。
    """
    douban = _douban_fixtures()[0]

    assert douban.media.countries == ["CN"]
    assert douban.media.genre_keys == ["drama", "animation"]


def test_unknown_genre_name_does_not_create_unstable_key() -> None:
    """
    未知来源类型只保留显示名，不能自动制造不稳定分类键。
    """
    facts = build_classification_facts(
        MediaInfo(
            media_source=MediaSource.Douban,
            media_id="unknown-genre",
            type=MediaType.MOVIE,
            title="未知类型电影",
            genres=[{"name": "尚未收录的类型"}],
        )
    )

    assert facts.media.genre_names == ["尚未收录的类型"]
    assert facts.media.genre_keys is None
