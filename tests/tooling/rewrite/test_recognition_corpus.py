"""
验证识别语料导出的录制、去重、重放与期望比对规则。
"""

import json
from enum import Enum
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.rewrite import recognition_corpus as corpus
from scripts.rewrite import recognition_recorder as recorder


class _Color(Enum):
    """
    序列化测试用枚举。
    """

    RED = "红"


class _Opaque:
    """
    repr 带内存地址的对象。
    """


def test_to_jsonable_converts_values_and_strips_addresses():
    """
    枚举取值、元组转列表、集合排序、路径转文本，未知对象 repr 去掉内存地址。
    """
    value = recorder.to_jsonable({
        "color": _Color.RED,
        "items": (1, Path("/a/b")),
        "set": {"b", "a"},
        "object": _Opaque(),
    })

    assert value["color"] == "红"
    assert value["items"] == [1, "/a/b"]
    assert value["set"] == ["a", "b"]
    assert " at 0x" not in value["object"]
    assert json.dumps(value, ensure_ascii=False)


def test_recorder_wraps_only_outermost_calls_with_current_test(monkeypatch):
    """
    只记录测试节点内的最外层调用；嵌套调用和测试之外的调用不记录，异常原样抛出。
    """
    calls = []
    monkeypatch.setattr(recorder, "_calls", calls)
    monkeypatch.setattr(recorder, "capture_context", lambda: {"mocked": []})

    def inner(value):
        """
        被嵌套调用的入口。
        """
        if value == "boom":
            raise KeyError(value)
        return value.upper()

    wrapped_inner = recorder._wrap("inner", inner, lambda value: {"value": value}, lambda value: value)  # pylint: disable=protected-access
    wrapped_outer = recorder._wrap(  # pylint: disable=protected-access
        "outer", lambda value: wrapped_inner(value) + "!", lambda value: {"value": value}, lambda value: value,
    )

    monkeypatch.setattr(recorder, "_current_nodeid", None)
    assert wrapped_outer("x") == "X!"
    assert calls == []

    monkeypatch.setattr(recorder, "_current_nodeid", "tests/demo.py::test_a")
    assert wrapped_outer("y") == "Y!"
    with pytest.raises(KeyError):
        wrapped_inner("boom")

    assert [(call["entry"], call["input"], call["result"]) for call in calls] == [
        ("outer", {"value": "y"}, "Y!"),
        ("inner", {"value": "boom"}, {"error": "KeyError"}),
    ]
    assert recorder._STATE.depth == 0  # pylint: disable=protected-access


def test_recorder_hooks_keep_stable_assertions_and_worst_outcome(monkeypatch):
    """
    断言说明去掉内存地址并截断；测试结果以失败或跳过优先于通过。
    """
    assertions: dict = {}
    outcomes: dict = {}
    monkeypatch.setattr(recorder, "_assertions", assertions)
    monkeypatch.setattr(recorder, "_outcomes", outcomes)
    item = SimpleNamespace(nodeid="tests/demo.py::test_a")

    recorder.pytest_assertion_pass(item, 7, "meta.x == 1", "<Meta object at 0xdeadbeef>" + "y" * 3000)
    for when, outcome in (("setup", "passed"), ("call", "failed"), ("teardown", "passed")):
        recorder.pytest_runtest_logreport(SimpleNamespace(nodeid=item.nodeid, when=when, outcome=outcome))

    explanation = assertions[item.nodeid][0]["explanation"]
    assert "0xdeadbeef" not in explanation
    assert len(explanation) == recorder._EXPLANATION_LIMIT + 1  # pylint: disable=protected-access
    assert outcomes == {item.nodeid: "failed"}


def test_flatten_and_diff_fields_report_nested_paths():
    """
    差异以点分路径报告，缺失字段也算差异。
    """
    left = {"meta": {"type": "电影", "derived": {"name": "A"}}, "engine": "rust"}
    right = {"meta": {"type": "电视剧", "derived": {"name": "A"}, "extra": 1}, "engine": "rust"}

    assert corpus.diff_fields(left, right) == ["meta.extra", "meta.type"]
    assert corpus.diff_fields(left, left) == []


def test_group_recorded_calls_deduplicates_and_infers_test_backend():
    """
    相同入口、输入和上下文合并为一条；默认扩展名记为 null；替换 Rust 入口视为 Python 后端。
    """
    default_extensions = list(corpus.default_media_extensions())
    base_context = {
        "global_custom_words": [], "media_extensions": default_extensions, "custom_release_groups": None,
        "customization": None, "content_variant_rules": {"error": "TypeError"}, "rust_active": True,
    }
    recording = {"calls": [
        {"nodeid": "t::b", "entry": "MetaInfo", "input": {"title": "A"},
         "context": {**base_context, "mocked": []}, "result": {"type": "电影"}},
        {"nodeid": "t::a", "entry": "MetaInfo", "input": {"title": "A"},
         "context": {**base_context, "mocked": ["app.adapters.system.rust.parse_metainfo"]}, "result": {}},
        {"nodeid": "t::c", "entry": "MetaInfoPath", "input": {"path": "/x"},
         "context": {**base_context, "media_extensions": [".mkv"],
                     "mocked": ["app.domain.meta.metaanime.anitopy.parse"]}, "result": {}},
        {"nodeid": "t::d", "entry": "WordsMatcher.prepare", "input": {"title": "A"}, "context": base_context},
    ]}

    groups = corpus.group_recorded_calls(recording, corpus.META_ENTRIES)

    assert len(groups) == 2
    meta_group = next(group for group in groups if group["entry"] == "MetaInfo")
    assert meta_group["context"]["media_extensions"] is None
    assert meta_group["context"]["content_variant_rules"] is None
    assert [(item["nodeid"], item["test_backend"]) for item in meta_group["observations"]] == [
        ("t::b", "production"), ("t::a", "python"),
    ]
    path_group = next(group for group in groups if group["entry"] == "MetaInfoPath")
    assert path_group["context"]["media_extensions"] == [".mkv"]
    assert path_group["observations"][0]["semantic_mocks"] == ["app.domain.meta.metaanime.anitopy.parse"]
    assert corpus.observed_backend("MetaInfo", {"rust_active": False, "mocked": []}) == "python"


def test_observation_mismatches_skip_semantic_mocks():
    """
    重放结果与测试中观察不一致时报告字段；带语义替身的观察不比较。
    """
    results = {"python": {"engine": "python", "meta": {"type": "电影"}},
               "production": {"engine": "rust", "meta": {"type": "电视剧"}}}
    observations = [
        {"nodeid": "t::a", "test_backend": "python", "semantic_mocks": [], "result": {"type": "电影"}},
        {"nodeid": "t::b", "test_backend": "python", "semantic_mocks": [], "result": {"type": "未知"}},
        {"nodeid": "t::c", "test_backend": "production", "semantic_mocks": ["x"], "result": {"type": "未知"}},
    ]

    assert corpus._observation_mismatches(observations, results, "meta") == [  # pylint: disable=protected-access
        {"nodeid": "t::b", "backend": "python", "fields": ["type"]},
    ]
    assert corpus.divergence(results) == ["meta.type"]


def test_drop_temporary_inputs_counts_removed_calls():
    """
    含 pytest 临时目录的输入被剔除并计数。
    """
    recording = {"calls": [{"input": {"path": "/tmp/base/x/a.mkv"}}, {"input": {"title": "A"}}]}

    corpus.drop_temporary_inputs(recording, "/tmp/base")

    assert recording["calls"] == [{"input": {"title": "A"}}]
    assert recording["excluded_temporary_calls"] == 1


def test_run_entry_matches_fixture_projection_on_both_backends(recognition_defaults):
    """
    两个后端都按 test_metainfo 的投影规则得到夹具期望，引擎标注与 Rust 开关一致。
    """
    from app.adapters.system import rust as rust_accel

    payload = {"title": "Cherry Season S01 2014 2160p 60fps WEB-DL H265 AAC-XXX", "subtitle": "", "custom_words": ["#"]}
    expected = {
        "type": "电视剧", "cn_name": "", "en_name": "Cherry Season", "year": "2014", "part": "", "season": "S01",
        "episode": "", "restype": "WEB-DL", "pix": "2160p", "video_codec": "H265", "audio_codec": "AAC", "fps": 60,
    }

    results = corpus.backend_results("MetaInfo", payload, None)

    assert results["python"]["engine"] == "python"
    assert results["production"]["engine"] == ("rust" if rust_accel.is_enabled() else "python")
    for result in results.values():
        assert corpus.fixture_projection(result, expected) == expected
        assert set(result["meta"]["derived"]) == set(recorder.DERIVED_FIELDS)
    assert corpus.divergence(results) == []
    with pytest.raises(ValueError, match="未知识别入口"):
        corpus.run_entry("Other", payload, "python")


def test_applied_context_replays_global_words_and_restores_defaults(recognition_defaults):
    """
    重放上下文中的全局识别词生效，退出后恢复空配置。
    """
    from app.domain.meta.words import get_custom_words

    context = {"global_custom_words": ["旧名 => 新名"], "media_extensions": [".mkv"]}
    with corpus.applied_context(context):
        words = corpus.run_words({"title": "旧名 第03集", "subtitle": None, "custom_words": None})
        meta = corpus.run_entry("MetaInfoPath", {"path": "/tv/旧名/旧名 第03集.mkv", "custom_words": None}, "python")

    assert words == {"resolved_words": ["旧名 => 新名"], "title": "新名 第03集", "subtitle": None,
                     "apply_words": ["旧名 => 新名"]}
    assert meta["meta"]["apply_words"] == ["旧名 => 新名"]
    assert get_custom_words() is None


def test_custom_word_cases_skip_comment_only_words(recognition_defaults):
    """
    只有注释识别词的解析调用不进入识别词语料，识别词入口调用保留预处理结果。
    """
    context = {"global_custom_words": [], "media_extensions": None, "rust_active": False, "mocked": []}
    recording = {"calls": [
        {"nodeid": "t::a", "entry": "MetaInfo", "input": {"title": "A 2024", "subtitle": None, "custom_words": ["#"]},
         "context": context, "result": {}},
        {"nodeid": "t::b", "entry": "WordsMatcher.prepare",
         "input": {"title": "旧名 第03集", "subtitle": None, "custom_words": ["旧名 => 新名 && 第 <> 集 >> EP+1"]},
         "context": context,
         "result": {"title": "新名 第04集", "subtitle": None, "apply_words": ["旧名 => 新名 && 第 <> 集 >> EP+1"]}},
    ]}

    cases = corpus.build_custom_word_cases(recording)

    assert [case["entry"] for case in cases] == ["WordsMatcher.prepare"]
    assert cases[0]["results"]["words"]["title"] == "新名 第04集"
    assert cases[0]["flags"]["in_test_mismatch"] == []
