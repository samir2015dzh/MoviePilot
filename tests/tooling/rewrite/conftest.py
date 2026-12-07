"""
导出脚本测试共用的识别运行时隔离夹具。
"""

from collections.abc import Iterator

import pytest


@pytest.fixture
def recognition_defaults() -> Iterator[None]:
    """
    把识别与过滤运行时切换为导出脚本使用的全新安装默认值，结束后恢复进程原有装配。

    :yields: 默认识别配置生效的测试区间
    """
    from app.application import rules
    from app.domain.meta import customization, releasegroup, runtime, variant, words
    from app.domain.metainfo import clear_rust_parse_options_cache
    from scripts.rewrite.environment import configure_recognition_defaults

    targets = (
        (words, "_custom_words_provider"),
        (releasegroup, "_release_groups_provider"),
        (customization, "_customization_provider"),
        (variant, "_content_variant_provider"),
        (runtime, "_media_extensions_provider"),
        (runtime, "_metainfo_accelerator"),
        (rules, "_filter_rule_parser"),
    )
    originals = [(module, name, getattr(module, name)) for module, name in targets]
    configure_recognition_defaults()
    try:
        yield
    finally:
        for module, name, value in originals:
            setattr(module, name, value)
        clear_rust_parse_options_cache()
