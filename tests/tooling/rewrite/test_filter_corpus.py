"""
验证过滤语料导出的样本构造、解析树规整与两后端过滤执行。
"""

from datetime import datetime

import pytest

from scripts.rewrite import filter_corpus as corpus


@pytest.mark.parametrize(
    ("python_tree", "rust_tree"),
    [
        ([["A", "and", "B", "and", ["not", "C"]]], [[["A", "and", "B"], "and", ["not", "C"]]]),
        ([["A", "or", ["B", "and", "C"]]], [["A", "or", ["B", "and", "C"]]]),
        (["A"], ["A"]),
    ],
)
def test_canonical_rule_tree_ignores_associativity(python_tree, rust_tree):
    """
    扁平中缀与左结合二叉表示规整后相同。
    """
    assert corpus.canonical_rule_tree(python_tree) == corpus.canonical_rule_tree(rust_tree)


def test_canonical_rule_tree_keeps_unknown_structures_distinct():
    """
    含括号记号等无法识别的结构保留 raw 前缀，不会与正常结构相等。
    """
    assert corpus.canonical_rule_tree(["(", "A", ")"]) == ["raw", "(", "A", ")"]
    assert corpus.canonical_rule_tree(["(", "A", ")"]) != corpus.canonical_rule_tree(["A"])


def test_samples_are_deterministic_and_pubdate_uses_offset():
    """
    样本 ID 唯一且稳定；pubdate 由参考时刻减去偏移分钟得到，没有偏移则为空。
    """
    samples = corpus.all_samples()
    ids = [sample["id"] for sample in samples]

    assert ids == [sample["id"] for sample in corpus.all_samples()]
    assert len(ids) == len(set(ids))
    now = datetime(2026, 1, 2, 3, 4, 5)
    torrent = corpus.build_torrent({"title": "T", "pub_offset_minutes": 30, "labels": ["a"]}, now)
    assert torrent.pubdate == "2026-01-02 02:34:05"
    assert torrent.labels == ["a"]
    assert corpus.build_torrent({"title": "T"}, now).pubdate is None
    assert corpus.build_media("none") is None
    assert corpus.build_media("zh").original_language == "zh"


def test_static_rule_helper_returns_groups_in_requested_order():
    """
    规则仓库替身按请求顺序返回存在的规则组。
    """
    from types import SimpleNamespace

    first, second = SimpleNamespace(name="a"), SimpleNamespace(name="b")
    helper = corpus._StaticRuleHelper([first, second])  # pylint: disable=protected-access

    assert helper.get_rule_group_by_media(group_names=["b", "missing", "a"]) == [second, first]


@pytest.mark.parametrize("backend", ["python", "production"])
def test_run_filter_keeps_priority_semantics(recognition_defaults, backend):
    """
    两个后端都保持优先级与布尔表达式语义，并恢复 Rust 过滤入口。
    """
    from app.adapters.system import rust as rust_accel

    original = rust_accel.filter_torrents
    samples = [
        {"id": "a", "title": "Movie HDR WEB-DL", "description": ""},
        {"id": "b", "title": "Movie DOVI", "description": ""},
        {"id": "c", "title": "Movie HDR BluRay", "description": ""},
    ]
    rule_set = corpus.CUSTOM_RULE_SETS["test-priority"]

    result = corpus.run_filter(rule_set, ["HDR & !BLU > DV"], samples, "none", backend, datetime.now())

    assert result["kept"] == [{"sample": "a", "pri_order": 100}, {"sample": "b", "pri_order": 99}]
    assert result["engine"] == ("rust" if backend == "production" and rust_accel.is_enabled() else "python")
    assert rust_accel.filter_torrents is original


def test_run_filter_reports_first_level_syntax_error(recognition_defaults):
    """
    首层表达式无法解析时记录异常类型与消息。
    """
    samples = [{"id": "a", "title": "Movie", "description": ""}]

    result = corpus.run_filter({"KEEP": {"include": "Movie"}}, ["( > KEEP"], samples, "none", "python", datetime.now())

    assert result["error"] == "ValueError"
    assert "配置错误" in result["message"]
