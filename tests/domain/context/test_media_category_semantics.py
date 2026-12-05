"""
媒体库分类与来源描述分类的领域语义测试。
"""

from app.domain.context import MediaInfo
from app.schemas.category import ClassificationResult
from app.schemas.types import MediaType


def _classification(path: list[str] | None = None) -> ClassificationResult:
    """
    构造测试使用的最小分类结果。
    """
    category_path = path or ["动画电影"]
    return ClassificationResult(
        recommended={
            "category_id": "movie.animation",
            "category_path": category_path,
            "rule_id": "rule.movie.animation",
            "source": "automatic",
        },
        effective={
            "category_id": "movie.animation",
            "category_path": category_path,
            "rule_id": "rule.movie.animation",
            "source": "automatic",
        },
        labels=["动画"],
        policy_revision=7,
        state="complete",
    )


def test_media_info_legacy_category_normalizes_to_library_category() -> None:
    """
    旧影视 category 构造参数和载荷应无损迁入媒体库分类。
    """
    media = MediaInfo(
        type=MediaType.MOVIE,
        category="动画电影",
        classification=_classification().model_dump(mode="json"),
    )

    assert media.category == "动画电影"
    assert media.library_category == "动画电影"
    assert media.metadata_category == ""
    assert isinstance(media.classification, ClassificationResult)

    payload = media.to_dict()
    restored = MediaInfo()
    restored.from_dict(payload)

    assert payload["category"] == payload["library_category"] == "动画电影"
    assert isinstance(payload["classification"], dict)
    assert restored.library_category == restored.category == "动画电影"
    assert restored.classification == media.classification


def test_media_info_new_library_category_wins_and_legacy_writes_stay_synced() -> None:
    """
    显式新字段应优先，旧字段和两个写入方法仍保持双写。
    """
    media = MediaInfo(category="旧分类", library_category="新分类")

    assert media.category == media.library_category == "新分类"

    media.category = "插件覆盖"
    assert media.category == media.library_category == "插件覆盖"

    media.set_category("旧入口覆盖")
    assert media.category == media.library_category == "旧入口覆盖"

    media.set_library_category("统一入口覆盖")
    assert media.category == media.library_category == "统一入口覆盖"
