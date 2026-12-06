"""
验证字典键筛选与集合展开工具的输入边界。
"""

from app.foundation.collections import DictUtils, ListUtils, SetUtils


def test_flatten_keeps_scalar_items_in_mixed_list() -> None:
    """
    展开混合列表时保留原有标量及嵌套项顺序。
    """
    assert ListUtils.flatten([1, [2, 3], 4]) == [1, 2, 3, 4]


def test_flatten_returns_plain_list_unchanged() -> None:
    """
    普通列表展开后内容保持不变。
    """
    source = [1, 2, 3]
    assert ListUtils.flatten(source) == source


def test_flatten_rejects_non_list_input() -> None:
    """
    非列表输入返回空列表。
    """
    assert ListUtils.flatten("1,2,3") == []


def test_filter_keys_to_subset_keeps_only_reference_keys() -> None:
    """
    字典键筛选只保留参考字典中存在的键，非字典输入返回空字典。
    """
    source = {"/sites": 1, "/unknown": 2}
    assert DictUtils.filter_keys_to_subset(source, {"/sites": 0, "/version": 0}) == {"/sites": 1}
    assert DictUtils.filter_keys_to_subset(["/sites"], {"/sites": 0}) == {}
    assert DictUtils.filter_keys_to_subset(source, None) == {}


def test_is_keys_subset_checks_every_source_key() -> None:
    """
    键子集判断要求 source 的每个键都在参考字典中，非字典输入视为不满足。
    """
    reference = {"a": 1, "b": 2}
    assert DictUtils.is_keys_subset({"a": 0}, reference) is True
    assert DictUtils.is_keys_subset({}, reference) is True
    assert DictUtils.is_keys_subset({"a": 0, "c": 0}, reference) is False
    assert DictUtils.is_keys_subset("a", reference) is False


def test_set_flatten_merges_only_nested_sets() -> None:
    """
    集合展开在不含子集合时原样返回；含子集合时只合并子集合元素，非集合输入返回空集合。
    """
    plain = {1, 2}
    assert SetUtils.flatten(plain) is plain
    assert SetUtils.flatten({frozenset({1}), 2}) == {frozenset({1}), 2}
    assert SetUtils.flatten([1, 2]) == set()
