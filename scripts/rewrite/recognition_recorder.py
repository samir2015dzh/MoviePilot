"""
识别测试运行期间记录识别入口的真实输入、上下文与通过的断言，供识别语料导出使用。

本模块是 pytest 插件，仅由 ``recognition_corpus.py`` 以子进程
``pytest -p scripts.rewrite.recognition_recorder`` 加载；环境变量 ``MP_REWRITE_RECORD_PATH``
未设置时不做任何事。记录在测试会话开始时安装，只记录测试直接发起的最外层调用，
内部嵌套调用不重复记录；测试本身的结果不受影响。
"""

from __future__ import annotations

import json
import os
import re
import threading
from collections.abc import Callable
from enum import Enum
from pathlib import PurePath
from typing import Any

RECORD_ENV = "MP_REWRITE_RECORD_PATH"
# 断言说明中对象地址每次运行都不同，替换掉以保证语料稳定。
_ADDRESS_RE = re.compile(r" at 0x[0-9a-fA-F]+")
_EXPLANATION_LIMIT = 2000
# 这些被替身替换时只影响走哪条后端，不改变识别语义。
BACKEND_SELECTION_TARGETS = frozenset({
    "app.adapters.system.rust.parse_metainfo",
    "app.adapters.system.rust.parse_metainfo_path",
    "app.adapters.system.rust.find_metainfo",
    "app.domain.metainfo._build_python_meta_info",
    "app.domain.metainfo.get_metainfo_accelerator",
})
# 检查是否被 unittest.mock 替身替换的识别相关属性。
_MOCK_PROBES = (
    ("app.adapters.system.rust", ("parse_metainfo", "parse_metainfo_path", "find_metainfo")),
    ("app.domain.metainfo", ("_build_python_meta_info", "get_metainfo_accelerator", "_meta_from_rust")),
    ("app.domain.meta.metaanime", ("anitopy",)),
    ("app.domain.meta.words", ("_custom_words_provider",)),
)
DERIVED_FIELDS = (
    "name",
    "season",
    "sea",
    "season_seq",
    "season_list",
    "episode",
    "episode_list",
    "episodes",
    "episode_seqs",
    "episode_seq",
    "season_episode",
    "resource_term",
    "edition",
    "release_group",
    "video_term",
    "audio_term",
    "frame_rate",
)


class _RecorderState(threading.local):
    """
    记录器的线程内调用深度。

    :ivar depth: 当前线程中已进入的被记录入口层数，大于 0 时不再记录嵌套调用
    """

    depth = 0


_STATE = _RecorderState()
_current_nodeid: str | None = None
_calls: list[dict[str, Any]] = []
_assertions: dict[str, list[dict[str, Any]]] = {}
_outcomes: dict[str, str] = {}


def to_jsonable(value: Any) -> Any:
    """
    把识别结果中的枚举、元组、路径等转换为 JSON 基本类型。

    :param value: 任意识别输入或输出
    :return: 只含 JSON 基本类型的等价值；无法识别的对象转为 repr 并去掉内存地址
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Enum):
        return to_jsonable(value.value)
    if isinstance(value, PurePath):
        return str(value)
    if isinstance(value, dict):
        return {str(key): to_jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [to_jsonable(item) for item in value]
        return sorted(items, key=repr) if isinstance(value, (set, frozenset)) else items
    return _ADDRESS_RE.sub("", repr(value))


def project_meta(meta: Any) -> dict[str, Any]:
    """
    提取识别结果的稳定字段与命名模板使用的派生字段。

    :param meta: MetaInfo/MetaInfoPath 返回的 MetaBase
    :return: MetaInfoSnapshot 全部字段，外加 derived 子对象
    """
    from app.domain.meta.metabase import MetaInfoSnapshot

    projected: dict[str, Any] = to_jsonable(MetaInfoSnapshot.from_meta(meta).to_dict())
    projected["derived"] = {name: to_jsonable(getattr(meta, name)) for name in DERIVED_FIELDS}
    return projected


def _safe(call: Callable[[], Any]) -> Any:
    """
    读取上下文值，替身或配置异常时记录异常类型而不影响测试。
    """
    try:
        return to_jsonable(call())
    except Exception as error:  # noqa: BLE001 - 记录器不能改变测试行为
        return {"error": type(error).__name__}


def capture_context() -> dict[str, Any]:
    """
    捕获调用时影响识别结果的可配置输入和后端选择。

    :return: 全局识别词、扩展名、制作组、占位符、内容变体规则、Rust 加速器是否生效与替身清单
    """
    from app.adapters.system import rust as rust_accel
    from app.domain import metainfo as metainfo_module
    from app.domain.meta import customization, releasegroup, variant, words

    # 读取模块全局名而非原函数：测试常用 monkeypatch 替换 app.domain.metainfo 上的这两个入口。
    accelerator = _safe(lambda: getattr(metainfo_module, "get_metainfo_accelerator")() is not None)
    return {
        "global_custom_words": _safe(lambda: words.normalize_global_custom_words(words.get_custom_words())),
        "media_extensions": _safe(lambda: list(getattr(metainfo_module, "get_media_extensions")())),
        "custom_release_groups": _safe(releasegroup.get_custom_release_groups),
        "customization": _safe(customization.get_customization),
        "content_variant_rules": _safe(variant.get_content_variant_rules),
        "rust_active": accelerator is True and bool(_safe(rust_accel.is_enabled)),
        "mocked": mocked_targets(),
    }


def mocked_targets() -> list[str]:
    """
    列出当前被 unittest.mock 替身替换的识别相关属性。

    :return: 模块全名加属性名，按字母排序
    """
    import importlib
    from unittest.mock import NonCallableMock

    found = []
    for module_name, names in _MOCK_PROBES:
        module = importlib.import_module(module_name)
        for name in names:
            value = getattr(module, name, None)
            if isinstance(value, NonCallableMock):
                found.append(f"{module_name}.{name}")
            elif name == "anitopy" and isinstance(getattr(value, "parse", None), NonCallableMock):
                found.append(f"{module_name}.anitopy.parse")
    return sorted(found)


def _record(entry: str, payload: dict[str, Any], context: dict[str, Any], result: Any) -> None:
    """
    追加一条记录。
    """
    _calls.append({
        "nodeid": _current_nodeid,
        "entry": entry,
        "input": payload,
        "context": context,
        "result": result,
    })


def _wrap(entry: str, original: Callable[..., Any], to_input: Callable[..., dict[str, Any]],
          to_result: Callable[[Any], Any]) -> Callable[..., Any]:
    """
    包装识别入口：最外层调用时记录输入、上下文和结果，异常原样抛出。

    :param entry: 记录中的入口名
    :param original: 原函数
    :param to_input: 把调用参数转换为输入记录
    :param to_result: 把返回值转换为结果记录
    :return: 与原函数同签名的包装函数
    """

    def recorded(*args: Any, **kwargs: Any) -> Any:
        """
        记录后调用原入口。
        """
        if _STATE.depth or _current_nodeid is None:
            return original(*args, **kwargs)
        payload = _safe(lambda: to_input(*args, **kwargs))
        context = capture_context()
        _STATE.depth += 1
        try:
            value = original(*args, **kwargs)
        except Exception as error:
            _record(entry, payload, context, {"error": type(error).__name__})
            raise
        finally:
            _STATE.depth -= 1
        _record(entry, payload, context, _safe(lambda: to_result(value)))
        return value

    recorded.__wrapped__ = original  # type: ignore[attr-defined]
    return recorded


def _meta_input(title: Any, subtitle: Any = None, custom_words: Any = None) -> dict[str, Any]:
    """
    MetaInfo 的输入记录。
    """
    return {"title": title, "subtitle": subtitle, "custom_words": to_jsonable(custom_words)}


def _path_input(path: Any, custom_words: Any = None) -> dict[str, Any]:
    """
    MetaInfoPath 的输入记录。
    """
    return {"path": str(path), "custom_words": to_jsonable(custom_words)}


def _words_input(_matcher: Any, title: Any, subtitle: Any = None, custom_words: Any = None) -> dict[str, Any]:
    """
    WordsMatcher.prepare_with_subtitle 的输入记录。
    """
    return {"title": title, "subtitle": subtitle, "custom_words": to_jsonable(custom_words)}


def _words_title_input(_matcher: Any, title: Any, custom_words: Any = None) -> dict[str, Any]:
    """
    WordsMatcher.prepare 的输入记录。
    """
    return {"title": title, "subtitle": None, "custom_words": to_jsonable(custom_words)}


def _compiled_rules_input(title: Any, subtitle: Any, rules: Any) -> dict[str, Any]:
    """
    WordsMatcher._apply_compiled_rules 的输入记录，规则还原为原始识别词文本。
    """
    return {"title": title, "subtitle": subtitle, "custom_words": [rule.raw for rule in rules]}


def install() -> None:
    """
    在识别模块上安装记录包装，覆盖测试模块随后导入的名称。
    """
    from app.domain import metainfo as metainfo_module
    from app.domain.meta.releasegroup import ReleaseGroupsMatcher
    from app.domain.meta.words import WordsMatcher

    setattr(metainfo_module, "MetaInfo", _wrap(
        "MetaInfo", metainfo_module.MetaInfo, _meta_input, project_meta,
    ))
    setattr(metainfo_module, "MetaInfoPath", _wrap(
        "MetaInfoPath", metainfo_module.MetaInfoPath, _path_input, project_meta,
    ))
    setattr(metainfo_module, "find_metainfo", _wrap(
        "find_metainfo", metainfo_module.find_metainfo, lambda title: {"title": title},
        lambda value: {"title": value[0], "metainfo": to_jsonable(value[1])},
    ))
    setattr(WordsMatcher, "prepare_with_subtitle", _wrap(
        "WordsMatcher.prepare_with_subtitle", WordsMatcher.prepare_with_subtitle, _words_input,
        lambda value: {"title": value[0], "subtitle": value[1], "apply_words": list(value[2])},
    ))
    setattr(WordsMatcher, "prepare", _wrap(
        "WordsMatcher.prepare", WordsMatcher.prepare, _words_title_input,
        lambda value: {"title": value[0], "subtitle": None, "apply_words": list(value[1])},
    ))
    original_apply = WordsMatcher.__dict__["_apply_compiled_rules"].__func__
    setattr(WordsMatcher, "_apply_compiled_rules", classmethod(_wrap(
        "WordsMatcher.apply_rules",
        original_apply,
        lambda _cls, title, subtitle, rules: _compiled_rules_input(title, subtitle, rules),
        lambda value: {"title": value[0], "subtitle": value[1], "apply_words": list(value[2])},
    )))
    setattr(ReleaseGroupsMatcher, "match", _wrap(
        "ReleaseGroupsMatcher.match", ReleaseGroupsMatcher.match,
        lambda _matcher, title=None, groups=None: {"title": title, "groups": groups},
        lambda value: {"release_group": value},
    ))


def pytest_sessionstart(session: Any) -> None:  # noqa: ARG001 - pytest 钩子签名
    """
    会话开始时安装记录包装；此时 conftest 已完成配置隔离，测试模块尚未导入。
    """
    if os.environ.get(RECORD_ENV):
        install()


def pytest_runtest_setup(item: Any) -> None:
    """
    记录当前测试节点。
    """
    global _current_nodeid
    _current_nodeid = item.nodeid


def pytest_runtest_teardown(item: Any) -> None:  # noqa: ARG001 - pytest 钩子签名
    """
    测试结束后停止归属记录。
    """
    global _current_nodeid
    _current_nodeid = None


def pytest_assertion_pass(item: Any, lineno: int, orig: str, expl: str) -> None:
    """
    保存每条通过的断言源码与 pytest 生成的说明，作为测试期望值。
    """
    explanation = _ADDRESS_RE.sub("", expl or "")
    if len(explanation) > _EXPLANATION_LIMIT:
        explanation = explanation[:_EXPLANATION_LIMIT] + "…"
    _assertions.setdefault(item.nodeid, []).append({
        "line": lineno,
        "source": orig,
        "explanation": explanation,
    })


def pytest_runtest_logreport(report: Any) -> None:
    """
    记录每个测试的最终结果，失败优先于通过。
    """
    if report.when == "call" or report.outcome != "passed":
        previous = _outcomes.get(report.nodeid)
        if previous in {"failed", "skipped"} and report.outcome == "passed":
            return
        _outcomes[report.nodeid] = report.outcome


def pytest_sessionfinish(session: Any, exitstatus: int) -> None:  # noqa: ARG001 - pytest 钩子签名
    """
    把本次会话的全部记录写入环境变量指定的文件。
    """
    target = os.environ.get(RECORD_ENV)
    if not target:
        return
    with open(target, "w", encoding="utf-8") as handle:
        json.dump(
            {
                "calls": _calls,
                "assertions": _assertions,
                "outcomes": _outcomes,
                "exitstatus": int(exitstatus),
            },
            handle,
            ensure_ascii=False,
        )
