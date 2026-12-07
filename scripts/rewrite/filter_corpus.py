#!/usr/bin/env python3
"""
导出过滤规则对拍语料：规则表达式解析、单条规则命中矩阵、规则组优先级筛选和订阅附加过滤。

规则组与种子样本整理自 ``app/modules/filter``、``app/application/rules.py`` 的内置规则，
``tests/integration/torrent/test_torrent_filter.py``、``tests/domain/torrent/test_filter_patterns.py``
等测试中的用例，另以 ``tests/fixtures/recognition/titles.py`` 的标题补充覆盖面。
每个用例都在 python（关闭 Rust 扩展）与 production（默认配置）两个后端上执行并标出差异。

发布时间规则依赖当前时间，样本只记录 ``pub_offset_minutes``（距导出时刻的分钟数），
Rust 侧按同样方式构造 pubdate；偏移量刻意避开规则边界。

用法::

    python scripts/rewrite/filter_corpus.py --output-dir <目录>

输出 rule_parse.json、rule_matrix.json、rule_groups.json、extra_filters.json。
"""

from __future__ import annotations

import argparse
import copy
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.rewrite.environment import (  # noqa: E402
    BACKEND_PRODUCTION,
    BACKEND_PYTHON,
    BACKENDS,
    configure_recognition_defaults,
    export_metadata,
    offline_guard,
    prepare_isolated_runtime,
    rust_status,
    selected_backend,
    write_json,
)
from scripts.rewrite.recognition_recorder import to_jsonable  # noqa: E402

GENERATOR = "scripts/rewrite/filter_corpus.py"
_GIB = 1024 * 1024 * 1024
_MIB = 1024 * 1024
TEST_SOURCE = "tests/integration/torrent/test_torrent_filter.py"
# 测试中出现的种子样本，字段名与 TorrentInfo 一致；id 在语料内唯一。
TEST_TORRENTS: tuple[dict[str, Any], ...] = (
    {"id": "t-hdr-webdl", "title": "Movie HDR WEB-DL", "description": ""},
    {"id": "t-dovi", "title": "Movie DOVI", "description": ""},
    {"id": "t-hdr-bluray", "title": "Movie HDR BluRay", "description": ""},
    {"id": "t-hdrvivid", "title": "Movie 2026 2160p WEB-DL HDRVivid H265", "description": ""},
    {"id": "t-size-gb", "title": "Movie 2026 1080p WEB-DL H264 AAC 39.23 GB", "description": ""},
    {"id": "t-sub-gb", "title": "Movie 2026 1080p WEB-DL H264 AAC [GB]", "description": ""},
    {"id": "t-movie", "title": "Movie", "description": ""},
    {"id": "t-free", "title": "Movie HDR WEB-DL", "description": "", "downloadvolumefactor": 0},
    {"id": "t-nonfree", "title": "Movie HDR WEB-DL", "description": "", "downloadvolumefactor": 1},
    {
        "id": "t-full-fields",
        "site_name": "Alpha",
        "title": "Show S01E01-E02 1080p",
        "description": "",
        "labels": ["官方"],
        "size": 600 * _MIB,
        "seeders": 8,
        "pub_offset_minutes": 30,
    },
    {
        "id": "t-extra",
        "title": "Movie 1080p HDR",
        "description": "中字",
        "labels": ["free"],
        "size": 3 * _GIB,
        "uploadvolumefactor": 1,
        "downloadvolumefactor": 0,
    },
)
# 由夹具标题派生的样本使用按序号循环的确定性附加属性。
_SITE_CYCLE = ("Alpha", "Beta", "憨憨", "")
_LABEL_CYCLE: tuple[list[str], ...] = ([], ["官方"], ["中字", "官种"], ["特效"], ["国语"])
_SIZE_CYCLE_GIB = (0.4, 1.5, 4, 12, 45, 80)
_SEEDER_CYCLE = (0, 3, 5, 12, 150)
_VOLUME_CYCLE = (1.0, 0.0, 0.5, 1.0, 0.3)
_OFFSET_CYCLE = (10, 90, 600, 3000, None)
MEDIA_CONTEXTS: dict[str, dict[str, Any] | None] = {
    "none": None,
    "zh": {"original_language": "zh", "genre_ids": [18], "production_countries": [{"iso_3166_1": "CN"}]},
    "cn-anime": {"original_language": "cn", "genre_ids": [16, 10759], "production_countries": [{"iso_3166_1": "CN"}]},
    "en": {"original_language": "en", "genre_ids": [28], "production_countries": [{"iso_3166_1": "US"}]},
}
# 自定义规则集：测试中出现的规则，以及覆盖 TMDB、大小、做种、发布时间、促销、指定字段的规则。
CUSTOM_RULE_SETS: dict[str, dict[str, dict[str, Any]]] = {
    "test-priority": {
        "HDR": {"include": "HDR"},
        "DV": {"include": "DOVI"},
        "BLU": {"include": "BluRay"},
    },
    "test-keep": {"KEEP": {"include": "Movie"}},
    "test-sequential": {
        "HDR": {"include": "HDR"},
        "FREE": {"downloadvolumefactor": 0},
    },
    "test-full-fields": {
        "TMDB": {"tmdb": {"original_language": "zh,cn"}},
        "LABEL": {"include": "官方", "match": ["labels"]},
        "SIZE": {"size_range": "100-400"},
        "SEED": {"seeders": "5"},
        "PUB": {"publish_time": "0-120"},
        "SITE": {"include": "Alpha", "match": ["site_name"]},
    },
    "custom": {
        "ZHLANG": {"tmdb": {"original_language": "zh,cn"}},
        "ANIME": {"tmdb": {"genre_ids": "16"}},
        "USPROD": {"tmdb": {"production_countries": "us"}},
        "SMALL": {"size_range": "0-2048"},
        "MID": {"size_range": "2048-8192"},
        "BIG": {"size_range": ">8192"},
        "TINY": {"size_range": "<1000"},
        "SEED5": {"seeders": "5"},
        "RECENT": {"publish_time": "0-120"},
        "AGED": {"publish_time": "1440"},
        "HALF": {"downloadvolumefactor": 0.5},
        "ALPHA": {"include": "Alpha", "match": ["site_name"]},
        "OFFICIAL": {"include": ["官方", "官种"], "match": ["labels"]},
        "NOCHS": {"include": [], "exclude": ["CHS", "简体"]},
        "TITLEONLY": {"include": "WEB", "match": ["title", "missing_attribute"]},
        "1080EXCL": {"include": ["1080p"], "exclude": "HDR"},
    },
}
# 规则组用例：rule_set 引用内置规则集 builtin 或上面的自定义集，groups 按执行顺序排列。
GROUP_CASES: tuple[dict[str, Any], ...] = (
    {"name": "priority-boolean", "source": TEST_SOURCE, "rule_set": "test-priority",
     "groups": ["HDR & !BLU > DV"], "samples": ["t-hdr-webdl", "t-dovi", "t-hdr-bluray"]},
    {"name": "builtin-hdrvivid", "source": TEST_SOURCE, "rule_set": "builtin",
     "groups": ["HDR"], "samples": ["t-hdrvivid"]},
    {"name": "builtin-cnsub-size-unit", "source": TEST_SOURCE, "rule_set": "builtin",
     "groups": ["CNSUB"], "samples": ["t-size-gb", "t-sub-gb"]},
    {"name": "lazy-level-parsing", "source": TEST_SOURCE, "rule_set": "test-keep",
     "groups": ["KEEP > ("], "samples": ["t-movie"]},
    {"name": "first-level-syntax-error", "source": "app/modules/filter", "rule_set": "test-keep",
     "groups": ["( > KEEP"], "samples": ["t-movie"]},
    {"name": "sequential-groups", "source": TEST_SOURCE, "rule_set": "test-sequential",
     "groups": ["HDR", "FREE"], "samples": ["t-free", "t-nonfree"]},
    {"name": "full-rule-fields", "source": TEST_SOURCE, "rule_set": "test-full-fields",
     "groups": ["TMDB & LABEL & SIZE & SEED & PUB & SITE"], "samples": ["t-full-fields"], "media": "zh"},
    {"name": "unknown-rule-id", "source": "app/modules/filter", "rule_set": "builtin",
     "groups": ["NOSUCHRULE > 4K"], "samples": "fixtures"},
    {"name": "quality-ladder", "source": "builtin", "rule_set": "builtin",
     "groups": ["CNSUB & 4K & !BLU & !REMUX > CNSUB & 1080P & !BLU & !REMUX > 4K & !BLU > 1080P & !BLU"],
     "samples": "fixtures"},
    {"name": "subtitle-preference", "source": "builtin", "rule_set": "builtin",
     "groups": ["SPECSUB & CNSUB > CNSUB > !CNSUB"], "samples": "fixtures", "media": "en"},
    {"name": "subtitle-preference-zh", "source": "builtin", "rule_set": "builtin",
     "groups": ["SPECSUB & CNSUB > CNSUB > !CNSUB"], "samples": "fixtures", "media": "zh"},
    {"name": "source-ladder", "source": "builtin", "rule_set": "builtin",
     "groups": ["WEBDL & H265 > WEBDL > BLURAY & !BLU > UHD"], "samples": "fixtures"},
    {"name": "effects-or", "source": "builtin", "rule_set": "builtin",
     "groups": ["60FPS | HDR | DOLBY | ATMOS > SDR"], "samples": "fixtures"},
    {"name": "official-then-free", "source": "builtin", "rule_set": "builtin",
     "groups": ["GZ & 4K > GZ > 4K", "FREE > !FREE"], "samples": "fixtures"},
    {"name": "voice-and-3d", "source": "builtin", "rule_set": "builtin",
     "groups": ["(CNVOI | HKVOI) & !3D > !3D"], "samples": "fixtures", "media": "cn-anime"},
    {"name": "nested-not", "source": "builtin", "rule_set": "builtin",
     "groups": ["!(BLU | REMUX) & (4K | 1080P) & !720P"], "samples": "fixtures"},
    {"name": "redundant-parentheses", "source": "builtin", "rule_set": "builtin",
     "groups": ["((4K)) > (1080P)"], "samples": "fixtures"},
    {"name": "size-ladder", "source": "custom", "rule_set": "custom",
     "groups": ["SMALL > MID > BIG", "!TINY"], "samples": "fixtures"},
    {"name": "seed-time-volume", "source": "custom", "rule_set": "custom",
     "groups": ["RECENT & SEED5 > AGED > HALF"], "samples": "fixtures"},
    {"name": "match-fields", "source": "custom", "rule_set": "custom",
     "groups": ["ALPHA & OFFICIAL > OFFICIAL > TITLEONLY > 1080EXCL & NOCHS"], "samples": "fixtures"},
    {"name": "tmdb-media", "source": "custom", "rule_set": "custom",
     "groups": ["ZHLANG & ANIME > ZHLANG > USPROD"], "samples": "fixtures", "media": "cn-anime"},
    {"name": "tmdb-media-en", "source": "custom", "rule_set": "custom",
     "groups": ["ZHLANG & ANIME > ZHLANG > USPROD"], "samples": "fixtures", "media": "en"},
    {"name": "tmdb-no-media", "source": "custom", "rule_set": "custom",
     "groups": ["ZHLANG | USPROD"], "samples": "fixtures"},
)
# 额外的表达式语法样本（解析阶段），覆盖运算符优先级、括号、数字开头 ID 与非法输入。
EXTRA_EXPRESSIONS = (
    "A & B | C",
    "A | B & C",
    "!A & (B | C)",
    "!!A",
    "((A))",
    "(A)",
    "((A | B))",
    "4K & !BLU",
    "60FPS|3D",
    "1080P&!BLU",
    " HDR ",
    "A B",
    "(",
    "A &",
    "& A",
    "A | | B",
    "",
    "中文",
    "A-B",
)
# 订阅/工作流附加过滤参数，来自 test_torrent_filter 与 test_filter_patterns。
EXTRA_FILTER_PARAMS: tuple[dict[str, Any], ...] = (
    {"include": "中字|free", "exclude": "BluRay", "resolution": "1080p", "effect": "HDR", "size": "1000-4000"},
    {"exclude": "HDR"},
    {"size": "<1000"},
    {"size": ">5000"},
    {"resolution": "4K"},
    {"resolution": " 4k "},
    {"resolution": "720P"},
    {"quality": "蓝光原盘"},
    {"quality": "BluRay"},
    {"quality": "UHD"},
    {"quality": "WEB-DL"},
    {"quality": "H265"},
    {"quality": "H.264"},
    {"effect": "杜比视界"},
    {"effect": "杜比全景声"},
    {"effect": "SDR"},
    {"quality": "WEB-DL.*H265"},
    {"effect": "HDR10\\+"},
    {"include": "4K"},
)
NORMALIZE_PATTERN_CASES = (
    ("resolution", "4K"), ("resolution", " 4k "), ("resolution", "1080p"), ("resolution", "720P"),
    ("quality", "蓝光原盘"), ("quality", "BluRay"), ("quality", "UHD"), ("quality", "WEB-DL"),
    ("quality", "H265"), ("quality", "H.264"), ("effect", "杜比视界"), ("effect", "杜比全景声"),
    ("effect", "HDR"), ("effect", "SDR"), ("resolution", "4K|2160p|x2160"), ("resolution", "2160p"),
    ("quality", "WEB-DL.*H265"), ("effect", "HDR10\\+"), ("include", "4K"), ("exclude", "HDR"),
)
SAMPLE_FIELDS = {
    "id": "样本 ID",
    "source": "样本来源",
    "site_name/title/description/labels": "与 TorrentInfo 同名字段",
    "size": "字节数",
    "seeders": "做种数",
    "uploadvolumefactor/downloadvolumefactor": "上传/下载流量倍率，缺省为 null",
    "pub_offset_minutes": "发布时间距执行时刻的分钟数，null 表示没有 pubdate；pubdate 格式 %Y-%m-%d %H:%M:%S",
}


def fixture_torrents() -> list[dict[str, Any]]:
    """
    以识别夹具标题派生种子样本，附加属性按序号循环取确定值。

    :return: 样本列表，id 为 f-<序号>
    """
    from tests.fixtures.recognition.titles import meta_cases

    samples = []
    for index, item in enumerate(case for case in meta_cases if case.get("title")):
        samples.append({
            "id": f"f-{index:03d}",
            "source": f"tests/fixtures/recognition/titles.py#{index}",
            "site_name": _SITE_CYCLE[index % len(_SITE_CYCLE)],
            "title": item["title"],
            "description": item.get("subtitle") or "",
            "labels": list(_LABEL_CYCLE[index % len(_LABEL_CYCLE)]),
            "size": int(_SIZE_CYCLE_GIB[index % len(_SIZE_CYCLE_GIB)] * _GIB),
            "seeders": _SEEDER_CYCLE[index % len(_SEEDER_CYCLE)],
            "downloadvolumefactor": _VOLUME_CYCLE[index % len(_VOLUME_CYCLE)],
            "uploadvolumefactor": 1.0,
            "pub_offset_minutes": _OFFSET_CYCLE[index % len(_OFFSET_CYCLE)],
        })
    return samples


def all_samples() -> list[dict[str, Any]]:
    """
    返回测试样本与夹具派生样本，统一补齐缺省字段。

    :return: 按测试样本在前、夹具样本在后排列
    """
    defaults: dict[str, Any] = {
        "site_name": None, "description": "", "labels": [], "size": 0, "seeders": 0,
        "uploadvolumefactor": None, "downloadvolumefactor": None, "pub_offset_minutes": None,
    }
    samples = [{**defaults, "source": TEST_SOURCE, **item} for item in TEST_TORRENTS]
    samples.extend({**defaults, **item} for item in fixture_torrents())
    return samples


def build_torrent(sample: dict[str, Any], now: datetime) -> Any:
    """
    按样本构造 TorrentInfo。

    :param sample: 样本记录
    :param now: 本次导出的参考时刻，pubdate = now - pub_offset_minutes
    :return: TorrentInfo
    """
    from app.domain.context import TorrentInfo

    offset = sample.get("pub_offset_minutes")
    pubdate = (now - timedelta(minutes=offset)).strftime("%Y-%m-%d %H:%M:%S") if offset is not None else None
    return TorrentInfo(
        site_name=sample.get("site_name"),
        title=sample.get("title"),
        description=sample.get("description"),
        labels=list(sample.get("labels") or []),
        size=sample.get("size") or 0,
        seeders=sample.get("seeders") or 0,
        uploadvolumefactor=sample.get("uploadvolumefactor"),
        downloadvolumefactor=sample.get("downloadvolumefactor"),
        pubdate=pubdate,
    )


def build_media(name: str) -> Any:
    """
    构造媒体上下文。

    :param name: MEDIA_CONTEXTS 中的键
    :return: MediaInfo；none 返回 None
    """
    from app.domain.context import MediaInfo

    attributes = MEDIA_CONTEXTS[name]
    if attributes is None:
        return None
    media = MediaInfo()
    for key, value in attributes.items():
        setattr(media, key, copy.deepcopy(value))
    return media


def rule_sets() -> dict[str, dict[str, dict[str, Any]]]:
    """
    返回内置规则集与自定义规则集。
    """
    from app.application.rules import BUILTIN_RULE_SET

    return {"builtin": copy.deepcopy(BUILTIN_RULE_SET), **copy.deepcopy(CUSTOM_RULE_SETS)}


class _StaticRuleHelper:
    """
    按名称返回预设规则组的规则仓库替身，与过滤测试的做法一致，不读取系统配置。

    :ivar groups: 预设规则组
    """

    def __init__(self, groups: list[Any]) -> None:
        """
        保存规则组。
        """
        self.groups = groups

    def get_rule_group_by_media(self, media: Any = None, group_names: Any = None) -> list[Any]:  # noqa: ARG002
        """
        按传入名称顺序返回规则组；媒体分类限制不在本语料范围内。
        """
        by_name = {group.name: group for group in self.groups}
        return [by_name[name] for name in group_names or () if name in by_name]


def run_filter(rule_set: dict[str, Any], group_strings: list[str], samples: list[dict[str, Any]],
               media_name: str, backend: str, now: datetime) -> dict[str, Any]:
    """
    在指定后端执行一次 FilterModule.filter_torrents。

    :param rule_set: 规则集
    :param group_strings: 按顺序执行的规则组表达式
    :param samples: 输入样本
    :param media_name: 媒体上下文名
    :param backend: python 或 production
    :param now: 参考时刻
    :return: engine 与 kept（保留样本 ID 及 pri_order，保持输出顺序），异常时为 error
    """
    from types import SimpleNamespace

    from app.adapters.system import rust as rust_accel
    from app.modules.filter import FilterModule

    groups = [SimpleNamespace(name=f"g{index}", rule_string=rule_string)
              for index, rule_string in enumerate(group_strings)]
    module = FilterModule()
    setattr(module, "rulehelper", _StaticRuleHelper(groups))
    module.rule_set = copy.deepcopy(rule_set)
    torrents = [build_torrent(sample, now) for sample in samples]
    index_of = {id(torrent): position for position, torrent in enumerate(torrents)}
    rust_calls: list[bool] = []
    original_filter = rust_accel.filter_torrents

    def observed_filter(*args: Any, **kwargs: Any) -> Any:
        """
        记录 Rust 过滤入口是否给出结果。
        """
        result = original_filter(*args, **kwargs)
        rust_calls.append(result is not None)
        return result

    setattr(rust_accel, "filter_torrents", observed_filter)
    try:
        with selected_backend(backend):
            kept = module.filter_torrents(
                rule_groups=[group.name for group in groups],
                torrent_list=torrents,
                mediainfo=build_media(media_name),
            )
    except Exception as error:  # noqa: BLE001 - 异常本身是对拍结果
        return {"engine": "rust" if any(rust_calls) else "python", "error": type(error).__name__,
                "message": str(error)}
    finally:
        setattr(rust_accel, "filter_torrents", original_filter)
    return {
        "engine": "rust" if any(rust_calls) else "python",
        "kept": [
            {"sample": samples[index_of[id(torrent)]]["id"], "pri_order": torrent.pri_order}
            for torrent in kept
        ],
    }


def _result_divergence(results: dict[str, Any]) -> bool:
    """
    比较两个后端的结果，engine 不计入；错误只比较异常类型。
    """
    def normalized(result: dict[str, Any]) -> dict[str, Any]:
        """
        去掉与语义无关的字段。
        """
        return {key: value for key, value in result.items() if key not in {"engine", "message"}}

    return normalized(results[BACKEND_PYTHON]) != normalized(results[BACKEND_PRODUCTION])


def canonical_rule_tree(node: Any) -> Any:
    """
    把解析树规整为与结合方式无关的前缀形式，用于判断两种解析器的结果在求值上是否等价。

    pyparsing 对同级运算给出扁平中缀列表，Rust 给出左结合二叉列表；规整后 and/or 链展平为
    ``[op, 操作数...]``，单元素列表去壳，``not`` 保持 ``["not", 操作数]``；无法识别的结构原样保留并加
    ``raw`` 前缀，使其与正常结构不相等。

    :param node: RuleParser.parse(...).as_list() 的结果或其子节点
    :return: 规整后的树
    """
    if not isinstance(node, list):
        return node
    if len(node) == 1:
        return canonical_rule_tree(node[0])
    if len(node) == 2 and node[0] == "not":
        return ["not", canonical_rule_tree(node[1])]
    operators = node[1::2]
    if len(node) % 2 == 1 and operators and operators[0] in {"and", "or"} \
            and all(item == operators[0] for item in operators):
        operator = operators[0]
        operands: list[Any] = []
        for child in node[0::2]:
            canonical = canonical_rule_tree(child)
            if isinstance(canonical, list) and canonical and canonical[0] == operator:
                operands.extend(canonical[1:])
            else:
                operands.append(canonical)
        return [operator, *operands]
    return ["raw", *(canonical_rule_tree(child) for child in node)]


def build_parse_cases() -> list[dict[str, Any]]:
    """
    导出规则表达式解析结果：内置规则 ID、规则组各优先级层级和额外语法样本。

    :return: 按表达式排序的语料
    """
    from app.adapters.system import rust as rust_accel
    from app.application.rules import RuleParser

    expressions = set(EXTRA_EXPRESSIONS)
    expressions.update(rule_sets()["builtin"])
    for case in GROUP_CASES:
        for group in case["groups"]:
            expressions.update(level.strip() for level in group.split(">"))
    cases = []
    for expression in sorted(expressions):
        results = {}
        for backend in BACKENDS:
            with selected_backend(backend):
                engine = "rust" if rust_accel.parse_filter_rule(expression) is not None else "python"
                try:
                    tree: Any = to_jsonable(RuleParser().parse(expression).as_list())
                    results[backend] = {"engine": engine, "tree": tree}
                except Exception as error:  # noqa: BLE001 - 异常本身是对拍结果
                    results[backend] = {"engine": engine, "error": type(error).__name__}
        canonical = {
            backend: canonical_rule_tree(result["tree"]) if "tree" in result else {"error": result["error"]}
            for backend, result in results.items()
        }
        cases.append({
            "expression": expression,
            "results": results,
            "canonical": canonical,
            "flags": {
                "tree_divergence": _result_divergence(results),
                "backend_divergence": canonical[BACKEND_PYTHON] != canonical[BACKEND_PRODUCTION],
            },
        })
    return cases


def build_matrix_cases(samples: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """
    对内置和 custom 规则集的每条规则、每个媒体上下文，计算命中的样本。

    :return: 每条规则与媒体组合一条记录
    """
    sets = rule_sets()
    cases = []
    for set_name in ("builtin", "custom"):
        for rule_id in sorted(sets[set_name]):
            for media_name in MEDIA_CONTEXTS:
                results = {
                    backend: run_filter(sets[set_name], [rule_id], samples, media_name, backend, now)
                    for backend in BACKENDS
                }
                matched = {
                    backend: sorted(item["sample"] for item in result.get("kept", []))
                    for backend, result in results.items()
                }
                cases.append({
                    "rule_set": set_name,
                    "rule": rule_id,
                    "media": media_name,
                    "results": {
                        backend: {"engine": results[backend]["engine"], "matched": matched[backend],
                                  **({"error": results[backend]["error"]} if "error" in results[backend] else {})}
                        for backend in BACKENDS
                    },
                    "flags": {"backend_divergence": sorted(
                        set(matched[BACKEND_PYTHON]) ^ set(matched[BACKEND_PRODUCTION])
                    )},
                })
    return cases


def build_group_cases(samples: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """
    执行规则组用例，记录保留顺序与优先级。

    :return: 按用例定义顺序排列的语料
    """
    sets = rule_sets()
    by_id = {sample["id"]: sample for sample in samples}
    fixture_ids = [sample["id"] for sample in samples if sample["id"].startswith("f-")]
    cases = []
    for case in GROUP_CASES:
        sample_ids = fixture_ids if case["samples"] == "fixtures" else list(case["samples"])
        selected = [by_id[sample_id] for sample_id in sample_ids]
        media_name = case.get("media", "none")
        results = {
            backend: run_filter(sets[case["rule_set"]], list(case["groups"]), selected, media_name, backend, now)
            for backend in BACKENDS
        }
        cases.append({
            "name": case["name"],
            "source": case["source"],
            "rule_set": case["rule_set"],
            "groups": list(case["groups"]),
            "media": media_name,
            "samples": sample_ids,
            "results": results,
            "flags": {"backend_divergence": _result_divergence(results)},
        })
    return cases


def build_extra_filter_cases(samples: list[dict[str, Any]], now: datetime) -> dict[str, Any]:
    """
    导出订阅附加过滤（TorrentHelper.filter_torrent_reason）与界面短标签规范化结果。

    :return: filter 与 normalize 两组语料
    """
    from app.application.torrent.download import TorrentHelper
    from app.domain.torrent import normalize_filter_pattern

    filter_cases = []
    for index, params in enumerate(EXTRA_FILTER_PARAMS):
        results = {}
        for backend in BACKENDS:
            with selected_backend(backend):
                outcome = {}
                for sample in samples:
                    reason = TorrentHelper.filter_torrent_reason(build_torrent(sample, now), dict(params))
                    outcome[sample["id"]] = reason
            results[backend] = outcome
        filter_cases.append({
            "id": f"x-{index:02d}",
            "params": params,
            "results": results,
            "flags": {"backend_divergence": sorted(
                key for key in results[BACKEND_PYTHON]
                if results[BACKEND_PYTHON][key] != results[BACKEND_PRODUCTION][key]
            )},
        })
    normalize_cases = [
        {"field": field, "raw": raw, "normalized": normalize_filter_pattern(field, raw)}
        for field, raw in NORMALIZE_PATTERN_CASES
    ]
    return {"filter": filter_cases, "normalize": normalize_cases}


def _document(name: str, body: dict[str, Any], fields: dict[str, str], samples: list[dict[str, Any]] | None,
              notes: dict[str, Any]) -> dict[str, Any]:
    """
    组装输出文档。
    """
    document: dict[str, Any] = {
        "meta": export_metadata(GENERATOR, corpus=name, rust=rust_status(), notes=notes),
        "fields": fields,
        **body,
    }
    if samples is not None:
        document["samples"] = samples
        document["sample_fields"] = SAMPLE_FIELDS
    return document


def _divergence_count(cases: list[dict[str, Any]]) -> int:
    """
    统计存在后端差异的用例数。
    """
    return sum(1 for case in cases if case["flags"]["backend_divergence"])


def build_corpus() -> dict[str, dict[str, Any]]:
    """
    构造全部过滤语料。

    :return: 文件名到文档的映射
    :raises RuntimeError: 导出过程中出现外网访问
    """
    now = datetime.now()
    samples = all_samples()
    notes = {
        "backends": "python=关闭 Rust 扩展（等价 RUST_ACCEL=false）；production=默认配置，安装 moviepilot-rust 时走 Rust 快路径",
        "pri_order": "首个优先级层级为 100，之后每层减 1；多个规则组依次过滤，后组覆盖前组的 pri_order",
        "rule_groups": "规则组按名称直接选取（与过滤测试相同的规则仓库替身），媒体类型/分类选择不在本语料内",
        "custom_rules": "系统未配置自定义过滤规则，rule_set 为本语料给出的完整规则定义",
        "network": "导出全程启用离线守卫",
    }
    with offline_guard() as attempts:
        parse_cases = build_parse_cases()
        matrix_cases = build_matrix_cases(samples, now)
        group_cases = build_group_cases(samples, now)
        extra = build_extra_filter_cases(samples, now)
    if attempts:
        raise RuntimeError(f"导出过滤语料时出现外网访问：{attempts}")
    sets = rule_sets()
    return {
        "rule_parse.json": _document("rule_parse", {
            "summary": {
                "cases": len(parse_cases),
                "tree_divergence": sum(1 for case in parse_cases if case["flags"]["tree_divergence"]),
                "backend_divergence": _divergence_count(parse_cases),
            },
            "cases": parse_cases,
        }, {
            "expression": "单个优先级层级的规则表达式（> 已在上层拆分）",
            "results.<backend>.tree": "RuleParser.parse(...).as_list()：not/and/or 前缀或中缀的嵌套列表",
            "results.<backend>.engine": "rust=Rust 解析器给出结果；python=pyparsing",
            "results.<backend>.error": "解析异常类型",
            "canonical.<backend>": "规整后的前缀树（and/or 链展平、去单元素壳），用于判断求值是否等价",
            "flags.tree_divergence": "两后端原始解析树结构不同（Rust 左结合二叉、pyparsing 扁平中缀属正常差异）",
            "flags.backend_divergence": "规整后仍不同，即求值语义可能不同",
        }, None, notes),
        "rule_matrix.json": _document("rule_matrix", {
            "rule_sets": {name: sets[name] for name in ("builtin", "custom")},
            "media_contexts": MEDIA_CONTEXTS,
            "summary": {"cases": len(matrix_cases), "backend_divergence": _divergence_count(matrix_cases)},
            "cases": matrix_cases,
        }, {
            "rule_set/rule": "规则集与规则 ID；规则组表达式即该 ID 本身",
            "media": "media_contexts 中的媒体上下文，none 表示不传媒体",
            "results.<backend>.matched": "命中的样本 ID（排序）",
            "flags.backend_divergence": "只在一个后端命中的样本 ID",
        }, samples, notes),
        "rule_groups.json": _document("rule_groups", {
            "rule_sets": sets,
            "media_contexts": MEDIA_CONTEXTS,
            "summary": {"cases": len(group_cases), "backend_divergence": _divergence_count(group_cases)},
            "cases": group_cases,
        }, {
            "groups": "按顺序执行的规则组表达式，每组只筛选上一组留下的种子",
            "samples": "输入样本 ID，保持输入顺序",
            "results.<backend>.kept": "保留的样本及 pri_order，保持输出顺序",
            "results.<backend>.error/message": "抛出的异常类型与消息（如首层语法错误）",
            "results.<backend>.engine": "rust=Rust 过滤入口给出结果；python=Python 过滤",
        }, samples, notes),
        "extra_filters.json": _document("extra_filters", {
            "summary": {
                "filter_cases": len(extra["filter"]),
                "normalize_cases": len(extra["normalize"]),
                "backend_divergence": _divergence_count(extra["filter"]),
            },
            **extra,
        }, {
            "filter[].params": "订阅附加过滤参数（include/exclude/quality/resolution/effect/size）",
            "filter[].results.<backend>.<样本ID>": "TorrentHelper.filter_torrent_reason 的返回：null 表示通过，否则为首个不满足条件的原因",
            "normalize[]": "normalize_filter_pattern(field, raw) 的结果",
        }, samples, notes),
    }


def main(argv: list[str] | None = None) -> int:
    """
    解析参数并写出过滤语料。

    :param argv: 命令行参数，默认读取 sys.argv
    :return: 进程退出码
    """
    parser = argparse.ArgumentParser(description="导出过滤规则对拍语料")
    parser.add_argument("--output-dir", required=True, type=Path, help="输出目录，不要指向仓库内部")
    args = parser.parse_args(argv)
    prepare_isolated_runtime()
    configure_recognition_defaults()
    documents = build_corpus()
    for name, document in sorted(documents.items()):
        size = write_json(args.output_dir / name, document)
        print(f"{name}: {document['summary']}，{size} 字节")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
