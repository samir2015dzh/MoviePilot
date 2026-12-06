"""
验证字节容量的完整单位显示格式。
"""

import pytest

from app.foundation.size import format_size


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
