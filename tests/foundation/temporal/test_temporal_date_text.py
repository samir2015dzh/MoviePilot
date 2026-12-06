"""
自由文本日期解析的格式覆盖与结果契约。
"""

import datetime
import subprocess
import sys
from pathlib import Path

import pytest

from app.foundation import temporal

_NOW = datetime.datetime(2026, 12, 6, 15, 30, 45, 123000)


@pytest.fixture
def frozen_now(monkeypatch):
    """
    固定相对日期解析使用的当前时间。
    """
    monkeypatch.setattr(temporal, "_now", lambda: _NOW)
    return _NOW


@pytest.mark.parametrize("text, expected", [
    ("2026-09-30T12:31:15Z", "2026-09-30 12:31:15"),
    ("2026-09-30T12:31:15.123456789+08:00", "2026-09-30 12:31:15"),
    ("2026/09/30 12:31", "2026-09-30 12:31:00"),
    ("Tue, 30 Sep 2026 12:31:15 GMT", "2026-09-30 12:31:15"),
    ("September 30 2026 10:00 PM", "2026-09-30 22:00:00"),
    ("2025-01-02 3:04:05 PM", "2025-01-02 15:04:05"),
    ("30 Sep 2026", "2026-09-30 00:00:00"),
    ("2026年09月30日 12:30:00", "2026-09-30 12:30:00"),
    ("2026年9月30日", "2026-09-30 00:00:00"),
    ("2026 年 9 月 30 日 8时5分", "2026-09-30 08:05:00"),
])
def test_absolute_date_text_keeps_parsed_value(text, expected):
    """
    站点与存储常见的绝对时间格式照常归一，带时区的文本保留原时区的墙上时间。
    """
    assert temporal.normalize_datetime(text) == expected


@pytest.mark.parametrize("text, expected", [
    ("3 小时前", "2026-12-06 12:30:45"),
    ("3小時前", "2026-12-06 12:30:45"),
    ("3時間前", "2026-12-06 12:30:45"),
    ("3 hours ago", "2026-12-06 12:30:45"),
    ("an hour ago", "2026-12-06 14:30:45"),
    ("1 hour, 2 minutes ago", "2026-12-06 14:28:45"),
    ("1天2小时前", "2026-12-05 13:30:45"),
    ("5分钟前", "2026-12-06 15:25:45"),
    ("30秒前", "2026-12-06 15:30:15"),
    ("2 天前", "2026-12-04 15:30:45"),
    ("2日前", "2026-12-04 15:30:45"),
    ("2 days ago", "2026-12-04 15:30:45"),
    ("2周前", "2026-11-22 15:30:45"),
    ("1 week ago", "2026-11-29 15:30:45"),
    ("3个月前", "2026-09-06 15:30:45"),
    ("1年前", "2025-12-06 15:30:45"),
    ("2天后", "2026-12-08 15:30:45"),
    ("in 2 days", "2026-12-08 15:30:45"),
    ("2 days later", "2026-12-08 15:30:45"),
])
def test_relative_duration_text_offsets_from_now(frozen_now, text, expected):
    """
    简繁中文、日文和英文的相对时长按当前时间前后偏移，可组合多个单位。
    """
    assert temporal.normalize_datetime(text) == expected


@pytest.mark.parametrize("text, expected", [
    ("刚刚", "2026-12-06 15:30:45"),
    ("just now", "2026-12-06 15:30:45"),
    ("今天", "2026-12-06 15:30:45"),
    ("昨天", "2026-12-05 15:30:45"),
    ("昨日", "2026-12-05 15:30:45"),
    ("Yesterday", "2026-12-05 15:30:45"),
    ("前天", "2026-12-04 15:30:45"),
    ("明天", "2026-12-07 15:30:45"),
    ("昨天 12:30", "2026-12-05 12:30:00"),
    ("今天 08:00:05", "2026-12-06 08:00:05"),
    ("9月30日", "2026-09-30 00:00:00"),
    ("9月30日 12:30", "2026-09-30 12:30:00"),
])
def test_day_words_and_partial_dates_resolve_against_today(frozen_now, text, expected):
    """
    相对日期词沿用当前时刻或给定时间，缺年份的中日文日期取当年。
    """
    assert temporal.normalize_datetime(text) == expected


@pytest.mark.parametrize("text, seconds", [
    ("1758000000", 1758000000),
    ("1758000000123", 1758000000.123),
    ("1758000000123456", 1758000000.123456),
])
def test_unix_timestamp_text_is_converted(text, seconds):
    """
    10/13/16 位纯数字按秒、毫秒或微秒级 Unix 时间戳解析。
    """
    assert temporal.parse_timestamp(text) == pytest.approx(seconds)
    expected = datetime.datetime.fromtimestamp(seconds).strftime("%Y-%m-%d %H:%M:%S")
    assert temporal.normalize_datetime(text) == expected


def test_relative_timestamp_uses_local_now(frozen_now):
    """
    相对日期的时间戳按本地当前时间计算。
    """
    assert temporal.parse_timestamp("2 天前") == (_NOW - datetime.timedelta(days=2)).timestamp()


@pytest.mark.parametrize(
    "text",
    ["not a date", "N/A", "未知", "--", "May", "2026年13月40日", "9月30日 下午", "3 小时", "   "],
)
def test_unparseable_text_is_returned_unchanged(text):
    """
    无法识别的文本、纯文字、非法日期与缺少前后方向的时长原样返回，时间戳为零。
    """
    assert temporal.normalize_datetime(text) == text
    assert temporal.parse_timestamp(text) == 0


def test_empty_values_are_passed_through():
    """
    空值不解析，归一结果为原值、时间戳为零。
    """
    assert temporal.normalize_datetime("") == ""
    assert temporal.normalize_datetime(None) is None
    assert temporal.parse_timestamp("") == 0


def test_temporal_module_does_not_load_dateparser():
    """
    日期解析只依赖标准库与 dateutil，导入后不加载 dateparser 及其语言数据。
    """
    script = (
        "import sys\n"
        "from app.foundation import temporal\n"
        "temporal.normalize_datetime('3 小时前')\n"
        "print('dateparser' in sys.modules)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=True,
        cwd=Path(__file__).resolve().parents[3],
    )
    assert result.stdout.strip() == "False"
