"""
验证字节容量的完整单位显示格式。
"""

import pytest

from app.foundation.size import format_compact_size, format_size, parse_size


@pytest.mark.parametrize(
    ("size_bytes", "expected"),
    [
        (0, "0 B"),
        (None, "0 B"),
        (512, "512 B"),
        (1024, "1.00 KB"),
        (1536, "1.50 KB"),
        (5 * 1024 ** 3, "5.00 GB"),
        (2 * 1024 ** 5, "2.00 PB"),
        (3 * 1024 ** 6, "3072.00 PB"),
    ],
)
def test_format_size_uses_full_units_with_two_decimals(size_bytes, expected) -> None:
    """
    空值显示 0 B，字节保持整数，更大单位保留两位小数且不超过 PB。
    """
    assert format_size(size_bytes) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (2048, 2048),
        (1.5, 2),
        ("not-a-size", 0),
        ("1.5 PB", round(1.5 * 1024 ** 5)),
        ("2 KiB", 2048),
    ],
)
def test_parse_size_accepts_numbers_and_binary_units(text, expected) -> None:
    """
    数字输入按文本解析，PB 与 KiB 等单位按二进制倍数换算，无法解析时返回 0。
    """
    assert parse_size(text) == expected


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        ("1.2.3", ""),
        ("1.5G", "1.5G"),
        ("abc", "abcB"),
    ],
)
def test_format_compact_size_keeps_unit_text_and_rejects_bad_numbers(size, expected) -> None:
    """
    多小数点数字返回空字符串，已带单位文本原样保留，其余文本补 B。
    """
    assert format_compact_size(size) == expected
