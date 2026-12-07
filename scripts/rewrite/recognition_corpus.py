#!/usr/bin/env python3
"""
导出标题识别与自定义识别词的对拍语料，记录当前实现在纯 Python 和生产两个后端上的实际结果。

语料来源：

- ``tests/fixtures/recognition/titles.py`` 与 ``releasegroups.py`` 的结构化样本，保留其中的期望值；
- 识别测试运行期间测试直接调用识别入口的真实输入（子进程运行 pytest 并加载
  ``recognition_recorder`` 插件），保留测试中通过的断言源码与说明作为期望值。

每条输入在本进程的隔离环境中按记录的上下文（全局识别词、扩展名、制作组等）重新执行，
python 后端关闭 Rust 扩展，production 后端为默认配置（安装了 moviepilot-rust 时走 Rust 快路径）。

用法::

    python scripts/rewrite/recognition_corpus.py --output-dir <目录> [--skip-test-recording]

录制测试需要 MOVIEPILOT_TEST_PG_URL（与运行测试相同）；输出 titles.json、release_groups.json、
test_calls.json、custom_words.json。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.rewrite.environment import (  # noqa: E402
    BACKEND_PRODUCTION,
    BACKEND_PYTHON,
    BACKENDS,
    PROJECT_ROOT,
    configure_recognition_defaults,
    default_media_extensions,
    dump_json,
    export_metadata,
    offline_guard,
    prepare_isolated_runtime,
    rust_status,
    selected_backend,
    write_json,
)
from scripts.rewrite.recognition_recorder import (  # noqa: E402
    BACKEND_SELECTION_TARGETS,
    DERIVED_FIELDS,
    RECORD_ENV,
    project_meta,
    to_jsonable,
)

GENERATOR = "scripts/rewrite/recognition_corpus.py"
DEFAULT_TEST_PATHS = (
    "tests/domain/recognition",
    "tests/integration/recognition/test_recognition_rule_boundaries.py",
)
META_ENTRIES = ("MetaInfo", "MetaInfoPath")
WORDS_ENTRIES = ("WordsMatcher.prepare", "WordsMatcher.prepare_with_subtitle", "WordsMatcher.apply_rules")
# 测试替换这些 Rust 入口时，对应识别入口实际走 Python。
_ENTRY_RUST_TARGET = {
    "MetaInfo": "app.adapters.system.rust.parse_metainfo",
    "MetaInfoPath": "app.adapters.system.rust.parse_metainfo_path",
    "find_metainfo": "app.adapters.system.rust.find_metainfo",
}
META_FIELDS = {
    "kind": "解析器：video（MetaVideo）或 anime（MetaAnime）",
    "isfile": "输入是否被视为文件名（后缀在媒体/字幕/音频扩展名内）",
    "title": "原始标题（未应用识别词）",
    "org_string": "应用识别词和显式标签处理后交给解析器的标题",
    "subtitle": "应用识别词后的副标题",
    "type": "媒体类型中文值：电影/电视剧/未知/合集",
    "cn_name": "中文名",
    "en_name": "英文名",
    "original_name": "不应用识别词时识别出的名称",
    "year": "年份，字符串或空",
    "total_season/begin_season/end_season": "季数与季范围",
    "total_episode/begin_episode/end_episode": "集数与集范围",
    "part": "分段或碟片标记",
    "resource_type": "资源类型（BluRay、WEB-DL、REMUX 等，按出现顺序去重）",
    "resource_effect": "画面/音效特征（HDR、DV 等）",
    "resource_pix": "分辨率",
    "resource_team": "制作组/字幕组，多个用 @ 连接",
    "customization": "自定义占位符命中内容",
    "content_variant": "内容变体（纯享、加更版等），正片为空",
    "web_source": "流媒体平台",
    "video_encode/video_bit/audio_encode": "视频编码、位深、音频编码",
    "apply_words": "实际命中的识别词，按应用顺序",
    "media_source/media_id": "显式媒体身份（themoviedb/douban 等 + 原生 ID，如 tmdbid）",
    "episode_group": "显式剧集组 ID",
    "fps": "帧率数值",
    "derived": "命名模板和匹配使用的派生属性：" + "、".join(DERIVED_FIELDS),
}
RESULT_FIELDS = {
    "results.<backend>.engine": "python=纯 Python；rust=Rust 快路径给出结果；python_fallback=生产配置下仍由 Python 处理",
    "results.<backend>.meta": "识别结果，字段见 meta_fields",
    "results.<backend>.error": "抛出的异常类型",
    "flags.backend_divergence": "python 与 production 结果不同的字段路径",
    "flags.expectation_mismatch": "实际结果与测试期望不一致的字段（按后端）；理论上应为空",
    "flags.in_test_mismatch": "本脚本重跑结果与测试运行中观察到的结果不同的字段（说明结果依赖未记录的上下文）",
    "flags.semantic_mocks": "测试用替身替换了解析内部（如 anitopy.parse），测试中的结果不代表真实实现",
}


def case_id(*parts: Any) -> str:
    """
    由语义输入生成稳定的短 ID。

    :param parts: 任意可 JSON 序列化的值
    :return: 输入规范 JSON 的 SHA-256 前 16 位
    """
    digest = hashlib.sha256(dump_json(list(parts)).encode("utf-8")).hexdigest()
    return digest[:16]


def flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    """
    把嵌套字典展平为点分路径，便于逐字段比较。

    :param value: 结果对象
    :param prefix: 当前路径前缀
    :return: 路径到叶子值的映射
    """
    if isinstance(value, dict):
        flat: dict[str, Any] = {}
        for key, item in value.items():
            flat.update(flatten(item, f"{prefix}.{key}" if prefix else str(key)))
        return flat
    return {prefix: value}


def diff_fields(left: Any, right: Any) -> list[str]:
    """
    列出两个结果之间取值不同的字段路径。

    :param left: 结果一
    :param right: 结果二
    :return: 排序后的字段路径
    """
    flat_left, flat_right = flatten(left), flatten(right)
    return sorted(
        key for key in set(flat_left) | set(flat_right)
        if flat_left.get(key) != flat_right.get(key)
    )


def _context_value(value: Any) -> Any:
    """
    记录器在读取上下文出错时写入 {"error": ...}，按未配置处理。
    """
    if isinstance(value, dict) and "error" in value:
        return None
    return value


@contextmanager
def applied_context(context: dict[str, Any] | None) -> Iterator[None]:
    """
    按记录的上下文临时替换识别配置来源，退出时恢复全新安装的默认值。

    :param context: 记录的上下文；None 表示默认配置
    :yields: 配置生效的执行区间
    """
    from app.adapters.system import rust as rust_accel
    from app.domain.meta.customization import configure_customization_provider
    from app.domain.meta.releasegroup import configure_release_groups_provider
    from app.domain.meta.runtime import configure_recognition_runtime
    from app.domain.meta.variant import configure_content_variant_provider
    from app.domain.meta.words import configure_custom_words_provider
    from app.domain.metainfo import clear_rust_parse_options_cache

    context = context or {}
    global_words = _context_value(context.get("global_custom_words"))
    extensions = _context_value(context.get("media_extensions"))
    release_groups = _context_value(context.get("custom_release_groups"))
    customization = _context_value(context.get("customization"))
    content_variants = _context_value(context.get("content_variant_rules"))
    configure_custom_words_provider(lambda: list(global_words) if global_words else None)
    configure_release_groups_provider(lambda: release_groups)
    configure_customization_provider(lambda: customization)
    configure_content_variant_provider(lambda: content_variants)
    configure_recognition_runtime(
        media_extensions_provider=(lambda: tuple(extensions)) if extensions is not None else default_media_extensions,
        accelerator=rust_accel,
    )
    clear_rust_parse_options_cache()
    try:
        yield
    finally:
        configure_recognition_defaults()


@contextmanager
def python_engine_probe(*names: str) -> Iterator[list[str]]:
    """
    统计执行期间是否调用了 Python 参考解析函数，用于区分 Rust 快路径与 Python 兜底。

    :param names: ``app.domain.metainfo`` 中需要统计的函数名
    :yields: 被调用的函数名列表
    """
    from app.domain import metainfo as metainfo_module

    calls: list[str] = []
    originals = {name: getattr(metainfo_module, name) for name in names}

    def counting(name: str, original: Callable[..., Any]) -> Callable[..., Any]:
        """
        包装原函数并记录调用。
        """

        def counted(*args: Any, **kwargs: Any) -> Any:
            """
            记录后调用原函数。
            """
            calls.append(name)
            return original(*args, **kwargs)

        return counted

    for name, original in originals.items():
        setattr(metainfo_module, name, counting(name, original))
    try:
        yield calls
    finally:
        for name, original in originals.items():
            setattr(metainfo_module, name, original)


def _engine(backend_enabled: bool, python_calls: list[str]) -> str:
    """
    判定实际执行的引擎。
    """
    if not backend_enabled:
        return "python"
    return "python_fallback" if python_calls else "rust"


def run_entry(entry: str, payload: dict[str, Any], backend: str) -> dict[str, Any]:
    """
    在指定后端执行一次识别入口。

    :param entry: MetaInfo、MetaInfoPath 或 find_metainfo
    :param payload: 输入记录
    :param backend: python 或 production
    :return: engine 与 meta（或 find_metainfo 的 title/metainfo），异常时为 error
    """
    from app.domain import metainfo as metainfo_module

    if entry not in (*META_ENTRIES, "find_metainfo"):
        raise ValueError(f"未知识别入口：{entry}")
    probe_name = "_find_metainfo_python" if entry == "find_metainfo" else "_build_python_meta_info"
    with selected_backend(backend) as enabled, python_engine_probe(probe_name) as calls:
        try:
            if entry == "MetaInfo":
                value: Any = project_meta(metainfo_module.MetaInfo(
                    title=payload["title"],
                    subtitle=payload.get("subtitle"),
                    custom_words=payload.get("custom_words"),
                ))
            elif entry == "MetaInfoPath":
                value = project_meta(metainfo_module.MetaInfoPath(
                    Path(payload["path"]),
                    custom_words=payload.get("custom_words"),
                ))
            else:
                title, metainfo = metainfo_module.find_metainfo(payload["title"])
                value = {"title": title, "metainfo": to_jsonable(metainfo)}
        except Exception as error:  # noqa: BLE001 - 异常类型本身是对拍结果
            return {"engine": _engine(enabled, calls), "error": type(error).__name__}
    key = "meta" if entry in META_ENTRIES else "find"
    return {"engine": _engine(enabled, calls), key: value}


def run_words(payload: dict[str, Any]) -> dict[str, Any]:
    """
    执行识别词预处理阶段（纯 Python 实现，Rust 版在解析入口内部实现同一语义）。

    :param payload: title、subtitle、custom_words
    :return: 展开后的识别词与处理后的标题、副标题、命中识别词
    """
    from app.domain.meta.words import WordsMatcher, resolve_custom_words

    resolved = resolve_custom_words(payload.get("custom_words"))
    try:
        title, subtitle, applied = WordsMatcher().prepare_with_subtitle(
            payload.get("title") or "",
            payload.get("subtitle"),
            custom_words=payload.get("custom_words"),
        )
    except Exception as error:  # noqa: BLE001 - 异常类型本身是对拍结果
        return {"resolved_words": resolved, "error": type(error).__name__}
    return {
        "resolved_words": resolved,
        "title": title,
        "subtitle": subtitle,
        "apply_words": list(applied),
    }


def run_release_group(payload: dict[str, Any]) -> dict[str, Any]:
    """
    执行制作组匹配（纯 Python）。

    :param payload: title 与可选的 groups 正则
    :return: 匹配到的制作组文本
    """
    from app.domain.meta.releasegroup import ReleaseGroupsMatcher

    return {"release_group": ReleaseGroupsMatcher().match(payload.get("title"), payload.get("groups"))}


def backend_results(entry: str, payload: dict[str, Any], context: dict[str, Any] | None) -> dict[str, Any]:
    """
    在记录的上下文中按两个后端执行识别入口。

    :return: 后端名到结果的映射
    """
    with applied_context(context):
        return {backend: run_entry(entry, payload, backend) for backend in BACKENDS}


def divergence(results: dict[str, Any]) -> list[str]:
    """
    比较两个后端的识别结果，engine 字段本身不计入差异。
    """
    python = {key: value for key, value in results.get(BACKEND_PYTHON, {}).items() if key != "engine"}
    production = {key: value for key, value in results.get(BACKEND_PRODUCTION, {}).items() if key != "engine"}
    return diff_fields(python, production)


def fixture_projection(result: dict[str, Any], expected: dict[str, Any]) -> dict[str, Any] | None:
    """
    按 ``test_metainfo`` 的投影规则把识别结果转换为可与夹具 target 比较的字典。

    :param result: run_entry 的结果
    :param expected: 夹具中的 target
    :return: 投影后的字典；识别抛出异常时为 None
    """
    meta = result.get("meta")
    if meta is None:
        return None
    derived = meta["derived"]
    projected: dict[str, Any] = {
        "type": meta["type"],
        "cn_name": meta["cn_name"] or "",
        "en_name": meta["en_name"] or "",
        "year": meta["year"] or "",
        "part": meta["part"] or "",
        "season": derived["season"],
        "episode": derived["episode"],
        "restype": derived["edition"],
        "pix": meta["resource_pix"] or "",
        "video_codec": meta["video_encode"] or "",
        "audio_codec": meta["audio_encode"] or "",
        "fps": meta["fps"] or None,
    }
    if expected.get("media_source"):
        projected["media_source"] = meta["media_source"]
        projected["media_id"] = meta["media_id"]
    if "fps" not in expected:
        projected.pop("fps", None)
    return projected


def build_title_cases() -> list[dict[str, Any]]:
    """
    导出 titles.py 夹具：输入与 ``test_metainfo`` 相同（标题入口带 custom_words=["#"]）。

    :return: 按夹具顺序排列的语料
    """
    from tests.fixtures.recognition.titles import meta_cases

    cases = []
    fixtures: list[dict[str, Any]] = list(meta_cases)
    for index, item in enumerate(fixtures):
        payload: dict[str, Any]
        if item.get("path"):
            entry, payload = "MetaInfoPath", {"path": item["path"], "custom_words": None}
        else:
            entry = "MetaInfo"
            payload = {"title": item.get("title"), "subtitle": item.get("subtitle"), "custom_words": ["#"]}
        expected: dict[str, Any] = dict(item.get("target") or {})
        results = backend_results(entry, payload, None)
        projections = {backend: fixture_projection(result, expected) for backend, result in results.items()}
        cases.append({
            "id": case_id(entry, payload),
            "source": f"tests/fixtures/recognition/titles.py#meta_cases[{index}]",
            "entry": entry,
            "input": payload,
            "expected": expected,
            "expected_projection": projections,
            "results": results,
            "flags": {
                "backend_divergence": divergence(results),
                "expectation_mismatch": {
                    backend: diff_fields(projection, expected)
                    for backend, projection in projections.items()
                    if projection != expected
                },
            },
        })
    return cases


def build_release_group_cases() -> list[dict[str, Any]]:
    """
    导出 releasegroups.py 夹具：制作组匹配器结果与完整识别的 resource_team。

    :return: 按夹具顺序排列的语料
    """
    from tests.fixtures.recognition.releasegroups import release_group_cases

    cases = []
    sites: list[dict[str, Any]] = list(release_group_cases)
    for site in sites:
        for index, item in enumerate(site.get("groups", [])):
            payload = {"title": item.get("title")}
            with applied_context(None):
                matcher = run_release_group(payload)
            meta_results = backend_results("MetaInfo", {**payload, "subtitle": None, "custom_words": None}, None)
            resource_team = {
                backend: (result.get("meta") or {}).get("resource_team")
                for backend, result in meta_results.items()
            }
            cases.append({
                "id": case_id("ReleaseGroupsMatcher.match", site.get("domain"), payload),
                "source": f"tests/fixtures/recognition/releasegroups.py#{site.get('domain')}[{index}]",
                "site": site.get("domain"),
                "input": payload,
                "expected": {"release_group": item.get("group")},
                "results": {"matcher": matcher, "resource_team": resource_team},
                "flags": {
                    "expectation_mismatch": matcher["release_group"] != item.get("group"),
                    "resource_team_differs_from_expected": sorted(
                        backend for backend, team in resource_team.items() if team != item.get("group")
                    ),
                },
            })
    return cases


def record_tests(test_paths: list[str], workdir: Path) -> dict[str, Any]:
    """
    在子进程中运行识别测试并录制识别入口调用。

    子进程使用独立的字节码缓存目录，保证断言改写启用 pass 钩子；不写 pytest 缓存。

    :param test_paths: 仓库相对测试路径
    :param workdir: 临时目录
    :return: 录制文件内容
    :raises RuntimeError: pytest 失败或未生成录制文件
    """
    record_path = workdir / "recording.json"
    basetemp = workdir / "basetemp"
    env = dict(os.environ)
    env[RECORD_ENV] = str(record_path)
    env["PYTHONPYCACHEPREFIX"] = str(workdir / "pycache")
    env.pop("CONFIG_DIR", None)
    command = [
        sys.executable, "-m", "pytest", *test_paths,
        "-q", "-p", "no:cacheprovider", "-p", "scripts.rewrite.recognition_recorder",
        "-o", "enable_assertion_pass_hook=true", f"--basetemp={basetemp}",
    ]
    completed = subprocess.run(command, cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, check=False)
    if completed.returncode != 0 or not record_path.exists():
        raise RuntimeError(
            f"录制识别测试失败（退出码 {completed.returncode}）：\n{completed.stdout[-4000:]}\n{completed.stderr[-4000:]}"
        )
    recording: dict[str, Any] = json.loads(record_path.read_text(encoding="utf-8"))
    return drop_temporary_inputs(recording, str(basetemp))


def drop_temporary_inputs(recording: dict[str, Any], marker: str) -> dict[str, Any]:
    """
    去掉输入含 pytest 临时目录的调用；这些路径每次运行都不同，且来自刮削等非识别测试。

    :param recording: 录制内容，原地修改
    :param marker: 临时目录路径
    :return: 修改后的录制内容，excluded_temporary_calls 记录去掉的条数
    """
    calls = recording.get("calls", [])
    kept = [call for call in calls if marker not in json.dumps(call.get("input"), ensure_ascii=False)]
    recording["calls"] = kept
    recording["excluded_temporary_calls"] = len(calls) - len(kept)
    return recording


def observed_backend(entry: str, context: dict[str, Any]) -> str:
    """
    推断测试运行时该入口实际使用的后端。
    """
    rust_target = _ENTRY_RUST_TARGET.get(entry)
    if not context.get("rust_active") or rust_target in (context.get("mocked") or []):
        return BACKEND_PYTHON
    return BACKEND_PRODUCTION


def _semantic_mocks(context: dict[str, Any]) -> list[str]:
    """
    过滤掉只影响后端选择的替身，剩下的替身会改变解析语义。
    """
    return sorted(set(context.get("mocked") or []) - BACKEND_SELECTION_TARGETS)


def group_recorded_calls(recording: dict[str, Any], entries: tuple[str, ...]) -> list[dict[str, Any]]:
    """
    把录制的调用按入口、输入和上下文去重，合并来源测试。

    :param recording: record_tests 的结果
    :param entries: 需要的入口名
    :return: 每组含 entry、input、context 与 observations（测试中的观察结果）
    """
    default_extensions = list(default_media_extensions())
    groups: dict[str, dict[str, Any]] = {}
    for call in recording.get("calls", []):
        if call["entry"] not in entries:
            continue
        raw_context = call.get("context") or {}
        context = {
            key: _context_value(raw_context.get(key))
            for key in ("global_custom_words", "custom_release_groups", "customization", "content_variant_rules")
        }
        extensions = _context_value(raw_context.get("media_extensions"))
        context["media_extensions"] = None if extensions == default_extensions else extensions
        key = case_id(call["entry"], call["input"], context)
        group = groups.setdefault(key, {
            "id": key,
            "entry": call["entry"],
            "input": call["input"],
            "context": context,
            "observations": [],
        })
        group["observations"].append({
            "nodeid": call["nodeid"],
            "test_backend": observed_backend(call["entry"], raw_context),
            "semantic_mocks": _semantic_mocks(raw_context),
            "result": call.get("result"),
        })
    return [groups[key] for key in sorted(groups)]


def _observation_mismatches(observations: list[dict[str, Any]], results: dict[str, Any],
                            result_key: str | None) -> list[dict[str, Any]]:
    """
    比较测试中的观察结果与重跑结果；带语义替身的观察不参与比较。
    """
    mismatches = []
    for observation in observations:
        if observation["semantic_mocks"]:
            continue
        rerun = results.get(observation["test_backend"]) or results.get(BACKEND_PYTHON) or {}
        rerun_value = rerun.get(result_key) if result_key else rerun
        if rerun_value is None and "error" in rerun:
            rerun_value = {"error": rerun["error"]}
        fields = diff_fields(observation["result"], rerun_value)
        if fields:
            mismatches.append({
                "nodeid": observation["nodeid"],
                "backend": observation["test_backend"],
                "fields": fields,
            })
    return mismatches


def _sources(observations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    整理来源测试列表，去重并排序。
    """
    unique = {
        (item["nodeid"], item["test_backend"], tuple(item["semantic_mocks"]))
        for item in observations
    }
    return [
        {"nodeid": nodeid, "test_backend": backend, "semantic_mocks": list(mocks)}
        for nodeid, backend, mocks in sorted(unique)
    ]


def build_test_call_cases(recording: dict[str, Any]) -> list[dict[str, Any]]:
    """
    重跑测试录制到的识别入口调用（MetaInfo、MetaInfoPath、find_metainfo、制作组匹配）。

    :param recording: record_tests 的结果
    :return: 按 ID 排序的语料
    """
    cases = []
    entries = (*META_ENTRIES, "find_metainfo", "ReleaseGroupsMatcher.match")
    for group in group_recorded_calls(recording, entries):
        entry, payload, context = group["entry"], group["input"], group["context"]
        if entry == "ReleaseGroupsMatcher.match":
            with applied_context(context):
                results: dict[str, Any] = {BACKEND_PYTHON: run_release_group(payload)}
            mismatches = _observation_mismatches(group["observations"], results, None)
            backend_diff: list[str] = []
        else:
            results = backend_results(entry, payload, context)
            result_key = "meta" if entry in META_ENTRIES else "find"
            mismatches = _observation_mismatches(group["observations"], results, result_key)
            backend_diff = divergence(results)
        cases.append(_recorded_case(group, results, {
            "backend_divergence": backend_diff,
            "in_test_mismatch": mismatches,
        }))
    return cases


def _recorded_case(group: dict[str, Any], results: dict[str, Any], flags: dict[str, Any]) -> dict[str, Any]:
    """
    组装录制来源的语料记录。
    """
    semantic_mocks = sorted({mock for item in group["observations"] for mock in item["semantic_mocks"]})
    return {
        "id": group["id"],
        "entry": group["entry"],
        "input": group["input"],
        "context": group["context"],
        "sources": _sources(group["observations"]),
        "results": results,
        "flags": {**flags, "semantic_mocks": semantic_mocks},
    }


def build_custom_word_cases(recording: dict[str, Any]) -> list[dict[str, Any]]:
    """
    导出识别词语料：识别词预处理入口的直接调用，以及实际生效识别词（不计空行和 # 注释）非空的
    MetaInfo/MetaInfoPath 调用。

    :param recording: record_tests 的结果
    :return: 按 ID 排序的语料
    """
    from app.domain.meta.words import resolve_custom_words

    cases = []
    for group in group_recorded_calls(recording, (*WORDS_ENTRIES, *META_ENTRIES)):
        entry, payload, context = group["entry"], group["input"], group["context"]
        resolved = resolve_custom_words(payload.get("custom_words"), global_words=context.get("global_custom_words") or [])
        if entry in META_ENTRIES and not any(word.strip() and not word.strip().startswith("#") for word in resolved):
            continue
        with applied_context(context):
            if entry == "MetaInfoPath":
                path = Path(payload["path"])
                segments = [path.name, path.parent.name, path.parent.parent.name]
                words_stage: Any = [
                    run_words({"title": segment, "subtitle": None, "custom_words": payload.get("custom_words")})
                    for segment in segments
                ]
            else:
                words_stage = run_words(payload)
        results: dict[str, Any] = {"words": words_stage}
        flags: dict[str, Any] = {}
        if entry in META_ENTRIES:
            meta_results = backend_results(entry, payload, context)
            results.update(meta_results)
            flags["backend_divergence"] = divergence(meta_results)
            flags["in_test_mismatch"] = _observation_mismatches(group["observations"], meta_results, "meta")
        else:
            flags["in_test_mismatch"] = _observation_mismatches(
                group["observations"],
                {BACKEND_PYTHON: {key: value for key, value in words_stage.items() if key != "resolved_words"}},
                None,
            )
        cases.append(_recorded_case(group, results, flags))
    return cases


def _assertions_for(cases: list[dict[str, Any]], recording: dict[str, Any]) -> dict[str, Any]:
    """
    只保留语料来源测试的通过断言与结果。
    """
    nodeids = sorted({source["nodeid"] for case in cases for source in case["sources"]})
    assertions = recording.get("assertions", {})
    outcomes = recording.get("outcomes", {})
    return {
        nodeid: {"outcome": outcomes.get(nodeid), "passed_assertions": assertions.get(nodeid, [])}
        for nodeid in nodeids
    }


def _summary(cases: list[dict[str, Any]], tests: dict[str, Any] | None = None) -> dict[str, Any]:
    """
    汇总语料条数与各类标记数量。
    """
    def count(flag: str) -> int:
        """
        统计标记非空的记录数。
        """
        return sum(1 for case in cases if case.get("flags", {}).get(flag))

    summary: dict[str, Any] = {
        "cases": len(cases),
        "backend_divergence": count("backend_divergence"),
        "expectation_mismatch": count("expectation_mismatch"),
        "in_test_mismatch": count("in_test_mismatch"),
        "semantic_mocks": count("semantic_mocks"),
    }
    if tests is not None:
        summary["source_tests"] = len(tests)
        summary["source_tests_not_passed"] = sorted(
            nodeid for nodeid, item in tests.items() if item["outcome"] != "passed"
        )
    return summary


def _document(name: str, cases: list[dict[str, Any]], notes: dict[str, Any],
              tests: dict[str, Any] | None = None) -> dict[str, Any]:
    """
    组装输出文档。
    """
    document: dict[str, Any] = {
        "meta": export_metadata(GENERATOR, corpus=name, rust=rust_status(), notes=notes),
        "meta_fields": META_FIELDS,
        "result_fields": RESULT_FIELDS,
        "summary": _summary(cases, tests),
        "cases": cases,
    }
    if tests is not None:
        document["tests"] = tests
    return document


def build_corpus(test_paths: list[str] | None, workdir: Path) -> dict[str, dict[str, Any]]:
    """
    构造全部识别语料。

    :param test_paths: 需要录制的测试路径；None 表示跳过录制
    :param workdir: 录制用临时目录
    :return: 文件名到文档的映射
    :raises RuntimeError: 导出过程中出现外网访问
    """
    recording = record_tests(test_paths, workdir) if test_paths else None
    common_notes = {
        "backends": "python=关闭 Rust 扩展（等价 RUST_ACCEL=false）；production=默认配置，安装 moviepilot-rust 时走 Rust 快路径",
        "user_config": "自定义识别词、制作组、占位符、内容变体规则默认为空（全新安装）；录制语料按 context 中记录的值重放",
        "media_extensions": "context.media_extensions 为 null 表示默认 RMT_MEDIAEXT+RMT_SUBEXT+RMT_AUDIOEXT",
        "network": "识别为纯函数，导出全程启用离线守卫",
    }
    documents: dict[str, dict[str, Any]] = {}
    with offline_guard() as attempts:
        documents["titles.json"] = _document("titles", build_title_cases(), {
            **common_notes,
            "source": "tests/fixtures/recognition/titles.py meta_cases；标题入口与 test_metainfo 一致带 custom_words=[\"#\"]",
            "expected": "expected 为夹具 target；expected_projection 按 test_metainfo 同一规则从结果投影",
        })
        documents["release_groups.json"] = _document("release_groups", build_release_group_cases(), {
            **common_notes,
            "source": "tests/fixtures/recognition/releasegroups.py；matcher 为 ReleaseGroupsMatcher().match（测试断言对象）",
        })
        if recording is not None:
            test_cases = build_test_call_cases(recording)
            word_cases = build_custom_word_cases(recording)
            recording_notes = {
                **common_notes,
                "source": "运行 " + "、".join(test_paths or []) + " 时录制测试直接发起的最外层识别调用",
                "expected": "tests.<nodeid>.passed_assertions 为该测试中通过的断言源码与 pytest 说明",
                "excluded_temporary_calls": recording.get("excluded_temporary_calls", 0),
            }
            documents["test_calls.json"] = _document(
                "test_calls", test_cases, recording_notes, _assertions_for(test_cases, recording),
            )
            documents["custom_words.json"] = _document(
                "custom_words", word_cases,
                {**recording_notes, "words_stage": "results.words 为识别词预处理阶段（Python），路径入口按文件名、父目录、祖父目录分段"},
                _assertions_for(word_cases, recording),
            )
    if attempts:
        raise RuntimeError(f"导出识别语料时出现外网访问：{attempts}")
    return documents


def main(argv: list[str] | None = None) -> int:
    """
    解析参数并写出识别语料。

    :param argv: 命令行参数，默认读取 sys.argv
    :return: 进程退出码
    """
    parser = argparse.ArgumentParser(description="导出识别与识别词对拍语料")
    parser.add_argument("--output-dir", required=True, type=Path, help="输出目录，不要指向仓库内部")
    parser.add_argument("--test-path", action="append", dest="test_paths",
                        help="录制的测试路径，可重复；默认识别相关测试")
    parser.add_argument("--skip-test-recording", action="store_true", help="只导出夹具语料，不运行测试录制")
    args = parser.parse_args(argv)
    prepare_isolated_runtime()
    configure_recognition_defaults()
    test_paths = None if args.skip_test_recording else (args.test_paths or list(DEFAULT_TEST_PATHS))
    with tempfile.TemporaryDirectory(prefix="mp-rewrite-recognition-") as workdir:
        documents = build_corpus(test_paths, Path(workdir))
    for name, document in sorted(documents.items()):
        size = write_json(args.output_dir / name, document)
        print(f"{name}: {document['summary']}，{size} 字节")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
