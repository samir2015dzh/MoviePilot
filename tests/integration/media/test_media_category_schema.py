"""
媒体分类语义在 REST Schema 边界的兼容测试。
"""

import pytest
from pydantic import ValidationError

from app.schemas.category import (
    ClassificationPolicy,
    ClassificationResult,
    ClassificationSelection,
)
from app.schemas.context import MediaInfo


def _classification_result() -> ClassificationResult:
    """
    构造可用于序列化往返的最小分类结果。
    """
    selection = ClassificationSelection(
        category_id="movie.animation",
        category_path=["动画电影"],
        rule_id="rule.movie.animation",
        source="automatic",
    )
    return ClassificationResult(
        recommended=selection,
        effective=selection,
        labels=["动画"],
        policy_revision=12,
        state="complete",
    )


def test_video_legacy_category_is_promoted_to_library_category() -> None:
    """
    旧影视客户端只提交 category 时应无损迁移为媒体库分类。
    """
    media = MediaInfo.model_validate(
        {
            "type": "电影",
            "category": "动画/电影",
        }
    )

    assert media.library_category == "动画/电影"
    assert media.category == "动画/电影"
    assert media.metadata_category == ""


def test_classification_snapshot_round_trip_remains_strongly_typed() -> None:
    """
    分类快照经过 JSON 往返后仍应恢复为 ClassificationResult。
    """
    media = MediaInfo(
        type="电影",
        media_source="themoviedb",
        media_id="1",
        title="Example",
        library_category="动画电影",
        metadata_category="动画",
        classification=_classification_result(),
    )

    restored = MediaInfo.model_validate_json(media.model_dump_json())

    assert isinstance(restored.classification, ClassificationResult)
    assert restored.classification.policy_revision == 12
    assert restored.category == "动画电影"
    assert restored.metadata_category == "动画"


def test_legacy_policy_defaults_to_primary_only_enrichment_mode() -> None:
    """
    旧策略载荷缺少新字段时必须保持零跨源调用的兼容默认值。
    """
    policy = ClassificationPolicy.model_validate(
        {
            "schema_version": 2,
            "revision": 1,
            "categories": [],
            "rules": [],
            "fallbacks": {},
        }
    )

    assert policy.enrichment_mode == "primary_only"
    assert policy.model_dump(mode="json")["enrichment_mode"] == "primary_only"


def test_policy_rejects_unknown_enrichment_mode() -> None:
    """
    未知补充模式必须在持久化和执行前由严格 schema 拒绝。
    """
    with pytest.raises(ValidationError):
        ClassificationPolicy.model_validate(
            {
                "schema_version": 2,
                "revision": 1,
                "enrichment_mode": "always_replace",
                "categories": [],
                "rules": [],
                "fallbacks": {},
            }
        )
