"""
标准媒体对象到分类事实的纯投影测试。
"""

import pytest

from app.domain.classification.facts import build_classification_facts
from app.domain.context import MediaInfo
from app.schemas.types import MediaType


def test_video_facts_preserve_non_tmdb_identity_and_project_standard_fields() -> None:
    """
    豆瓣身份不得因分类事实构造而切换到 TMDB。
    """
    media = MediaInfo(
        media_source="douban",
        media_id="1295644",
        type=MediaType.MOVIE,
        title="这个杀手不太冷",
        year="1994",
        original_language="fr",
        origin_country=["FR"],
        genres=[{"id": "剧情", "name": "剧情"}],
        adult=False,
        runtime=133,
        content_rating="PG-13",
        production_companies=[{"name": "Gaumont"}],
    )
    media.classification_genre_keys = ["drama"]

    facts = build_classification_facts(media)

    assert facts.identity.media_source == "douban"
    assert facts.identity.media_id == "1295644"
    assert facts.media.type == "电影"
    assert facts.media.year == 1994
    assert facts.media.countries == ["FR"]
    assert facts.media.genre_keys == ["drama"]
    assert facts.media.genre_names == ["剧情"]
    assert facts.media.companies == ["Gaumont"]


def test_missing_optional_fields_remain_missing_instead_of_empty_lists() -> None:
    """
    来源未提供的字段应保留为 None，避免排除型规则误命中。
    """
    media = MediaInfo(
        media_source="anilist",
        media_id="1",
        type=MediaType.TV,
        title="Example",
    )

    facts = build_classification_facts(media)

    assert facts.media.countries is None
    assert facts.media.genre_keys is None
    assert facts.media.genre_names is None
    assert facts.media.companies is None
    assert facts.media.networks is None


def test_extension_facts_are_copied_without_changing_identity() -> None:
    """
    受控扩展事实必须保持来源命名空间和主身份。
    """
    media = MediaInfo(
        media_source="plugin.example",
        media_id="native-1",
        type=MediaType.MOVIE,
        title="Example",
    )

    facts = build_classification_facts(
        media,
        extensions={"plugin.example": {"region_group": "east-asia"}},
    )

    assert facts.identity.media_source == "plugin.example"
    assert facts.identity.media_id == "native-1"
    assert facts.extensions == {"plugin.example": {"region_group": "east-asia"}}


# pytest 动态装饰器的类型无法由当前检查配置完整推断。
@pytest.mark.parametrize(  # type: ignore[misc]
    ("media_source", "media_id"),
    [(None, "1"), ("douban", None), ("", "1"), ("douban", "")],
)
def test_incomplete_identity_is_rejected(
    media_source: str | None,
    media_id: str | None,
) -> None:
    """
    分类事实必须绑定完整稳定身份。
    """
    media = MediaInfo(
        media_source=media_source,
        media_id=media_id,
        type=MediaType.MOVIE,
        title="Example",
    )

    with pytest.raises(ValueError, match="media_source"):
        build_classification_facts(media)
