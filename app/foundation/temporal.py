"""
日期、时间戳和时长的无状态转换能力。
"""

import bisect
import datetime
import re
from typing import Any, Optional, Union, overload

import dateutil.parser
from dateutil.relativedelta import relativedelta

# 站点与存储返回的自由文本日期只覆盖简繁中文、日文和英文写法；其余语言按无法解析处理。
# 纯数字的 10/13/16 位文本按秒/毫秒/微秒级 Unix 时间戳解析。
_EPOCH_DIGITS = {10: 1, 13: 1_000, 16: 1_000_000}
# “刚刚”一类表示当前时刻的写法。
_NOW_WORDS = frozenset({"刚刚", "剛剛", "现在", "現在", "just now", "now", "たった今", "今"})
# 相对日期词及其相对今天的天数偏移。
_DAY_WORDS = {
    "今天": 0, "今日": 0, "today": 0,
    "昨天": -1, "昨日": -1, "yesterday": -1,
    "前天": -2, "一昨日": -2, "おととい": -2,
    "明天": 1, "明日": 1, "tomorrow": 1,
    "后天": 2, "後天": 2, "明後日": 2, "あさって": 2,
}
_DAY_WORD_PATTERN = re.compile(
    r"^(?P<word>" + "|".join(sorted(map(re.escape, _DAY_WORDS), key=len, reverse=True)) + r")"
    r"\s*(?P<time>\d{1,2}:\d{2}(?::\d{2})?)?$",
    re.IGNORECASE,
)
# 相对时长单位：值为 relativedelta 的关键字与倍数。
_RELATIVE_UNITS = {
    "秒": ("seconds", 1), "秒钟": ("seconds", 1), "秒鐘": ("seconds", 1),
    "second": ("seconds", 1), "seconds": ("seconds", 1), "sec": ("seconds", 1), "secs": ("seconds", 1),
    "分": ("minutes", 1), "分钟": ("minutes", 1), "分鐘": ("minutes", 1),
    "minute": ("minutes", 1), "minutes": ("minutes", 1), "min": ("minutes", 1), "mins": ("minutes", 1),
    "小时": ("hours", 1), "小時": ("hours", 1), "时": ("hours", 1), "時": ("hours", 1), "時間": ("hours", 1),
    "个小时": ("hours", 1), "個小時": ("hours", 1),
    "hour": ("hours", 1), "hours": ("hours", 1), "hr": ("hours", 1), "hrs": ("hours", 1),
    "天": ("days", 1), "日": ("days", 1), "day": ("days", 1), "days": ("days", 1),
    "周": ("weeks", 1), "週": ("weeks", 1), "週間": ("weeks", 1), "星期": ("weeks", 1),
    "个星期": ("weeks", 1), "個星期": ("weeks", 1), "个周": ("weeks", 1), "個週": ("weeks", 1),
    "week": ("weeks", 1), "weeks": ("weeks", 1),
    "月": ("months", 1), "个月": ("months", 1), "個月": ("months", 1), "か月": ("months", 1),
    "ヶ月": ("months", 1), "ヵ月": ("months", 1), "month": ("months", 1), "months": ("months", 1),
    "年": ("years", 1), "year": ("years", 1), "years": ("years", 1),
}
_RELATIVE_UNIT_PATTERN = "|".join(sorted(map(re.escape, _RELATIVE_UNITS), key=len, reverse=True))
_RELATIVE_PART = re.compile(
    r"(?P<amount>\d+|an?)\s*(?P<unit>" + _RELATIVE_UNIT_PATTERN + r")(?![a-z])",
    re.IGNORECASE,
)
_RELATIVE_PATTERN = re.compile(
    r"^(?P<prefix>in\s+)?(?P<body>(?:(?:\d+|an?)\s*(?:" + _RELATIVE_UNIT_PATTERN + r")(?![a-z])[\s,，、]*(?:and\s+)?)+)"
    r"(?P<suffix>前|以前|之前|后|後|以后|以後|之后|之後|ago|later|from now)?$",
    re.IGNORECASE,
)
# 中日文的“[年]月日[时间]”写法，缺年份时取当年。
_CJK_DATE_PATTERN = re.compile(
    r"^(?:(?P<year>\d{4})\s*年\s*)?(?P<month>\d{1,2})\s*月\s*(?P<day>\d{1,2})\s*[日号號]?\s*(?P<rest>.*)$"
)
_CJK_TIME_PATTERN = re.compile(
    r"^(?P<hour>\d{1,2})\s*(?::|时|時|点|點)\s*(?P<minute>\d{1,2})?\s*(?::|分)?\s*(?:(?P<second>\d{1,2})\s*秒?)?$"
)


def _now() -> datetime.datetime:
    """
    返回解析相对日期时使用的本地当前时间，测试可替换。
    """
    return datetime.datetime.now()


def _parse_epoch(text: str) -> Optional[datetime.datetime]:
    """
    把 10/13/16 位纯数字文本按秒、毫秒或微秒级 Unix 时间戳转换为本地时间。
    """
    divisor = _EPOCH_DIGITS.get(len(text)) if text.isdigit() else None
    if divisor is None:
        return None
    return datetime.datetime.fromtimestamp(int(text) / divisor)


def _parse_day_word(text: str) -> Optional[datetime.datetime]:
    """
    解析“昨天”“今天 08:00”“yesterday”等相对日期词；带时间时使用该时间，否则沿用当前时刻。
    """
    matched = _DAY_WORD_PATTERN.match(text)
    if not matched:
        return None
    day = _now() + datetime.timedelta(days=_DAY_WORDS[matched.group("word").lower()])
    if not matched.group("time"):
        return day
    parts = [int(part) for part in matched.group("time").split(":")]
    return day.replace(hour=parts[0], minute=parts[1], second=parts[2] if len(parts) > 2 else 0, microsecond=0)


def _parse_relative(text: str) -> Optional[datetime.datetime]:
    """
    解析“3 小时前”“1天2小时前”“2 days ago”“in 2 days”“2天后”等相对时长。
    """
    matched = _RELATIVE_PATTERN.match(text)
    if not matched:
        return None
    suffix = (matched.group("suffix") or "").lower()
    if not suffix and not matched.group("prefix"):
        return None
    future = bool(matched.group("prefix")) or suffix in {"后", "後", "以后", "以後", "之后", "之後", "later", "from now"}
    delta: dict[str, int] = {}
    for part in _RELATIVE_PART.finditer(matched.group("body")):
        amount_text = part.group("amount").lower()
        amount = 1 if amount_text in {"a", "an"} else int(amount_text)
        field, factor = _RELATIVE_UNITS[part.group("unit").lower()]
        delta[field] = delta.get(field, 0) + amount * factor
    offset = relativedelta(
        years=delta.get("years", 0),
        months=delta.get("months", 0),
        weeks=delta.get("weeks", 0),
        days=delta.get("days", 0),
        hours=delta.get("hours", 0),
        minutes=delta.get("minutes", 0),
        seconds=delta.get("seconds", 0),
    )
    return _now() + offset if future else _now() - offset


def _parse_cjk_date(text: str) -> Optional[datetime.datetime]:
    """
    解析“2026年09月30日 12:30:00”“9月30日”“9月30日 12时30分”等中日文日期，缺年份时取当年。
    """
    matched = _CJK_DATE_PATTERN.match(text)
    if not matched:
        return None
    rest = matched.group("rest").strip()
    hour = minute = second = 0
    if rest:
        time_match = _CJK_TIME_PATTERN.match(rest)
        if not time_match:
            return None
        hour = int(time_match.group("hour"))
        minute = int(time_match.group("minute") or 0)
        second = int(time_match.group("second") or 0)
    year = int(matched.group("year") or _now().year)
    return datetime.datetime(year, int(matched.group("month")), int(matched.group("day")), hour, minute, second)


def _parse_date_text(value: str) -> Optional[datetime.datetime]:
    """
    把站点与存储返回的绝对或相对日期文本解析为 datetime，无法识别时返回 None。

    依次识别 Unix 时间戳、“刚刚”、相对日期词、相对时长与中日文日期，其余交给 dateutil
    解析 ISO 8601、RFC 2822 与英文月份等绝对格式；带时区的文本保留原时区。
    """
    text = " ".join(str(value).split())
    if not text:
        return None
    if text.lower() in _NOW_WORDS:
        return _now()
    for parser in (_parse_epoch, _parse_day_word, _parse_relative, _parse_cjk_date):
        parsed = parser(text)
        if parsed is not None:
            return parsed
    if not re.search(r"\d", text):
        # dateutil 会把单独的英文月份或星期解析成日期，与站点日期无关的纯文字一律视为无法解析。
        return None
    return dateutil.parser.parse(text)


def format_approx_duration(seconds: Union[str, int, float]) -> str:
    """
    把秒数格式化为单一最大单位的近似时长。
    """
    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        return ""
    thresholds = [(0, "秒"), (60 - 1, "分"), (3600 - 1, "小时"), (86400 - 1, "天")]
    index = bisect.bisect_left(
        [threshold for threshold, _unit in thresholds], seconds
    ) - 1
    if index == -1:
        return str(seconds)
    threshold, unit = thresholds[index]
    return f"{round(seconds / (threshold + 1))}{unit}"


def format_duration(seconds: Union[int, float]) -> str:
    """
    把秒数格式化为时分秒组合文本。
    """
    hours = seconds // 3600
    remainder_seconds = seconds % 3600
    minutes = remainder_seconds // 60
    seconds = remainder_seconds % 60

    result = f"{int(seconds)}秒"
    if minutes:
        result = f"{int(minutes)}分{result}"
    if hours:
        result = f"{int(hours)}时{result}"
    return result


def parse_datetime(value: Any) -> Optional[datetime.datetime]:
    """
    将常见日期表达解析为 datetime，无法解析时返回 None。
    """
    try:
        return dateutil.parser.parse(value)
    except (TypeError, ValueError, dateutil.parser.ParserError):
        return None


@overload
def normalize_datetime(value: str) -> str:
    ...


@overload
def normalize_datetime(value: None) -> None:
    ...


def normalize_datetime(value: Optional[str]) -> Optional[str]:
    """
    把常见绝对或相对日期文本统一为本地日期时间格式。

    :param value: 待解析的日期文本；未提供时为 None
    :return: 标准格式文本；空值或无法解析时返回原值
    """
    if not value:
        return value
    try:
        parsed = _parse_date_text(value)
        return parsed.strftime("%Y-%m-%d %H:%M:%S") if parsed else value
    except (TypeError, ValueError, OverflowError, OSError):
        return value


@overload
def format_timestamp(timestamp: str, date_format: str = "%Y-%m-%d %H:%M:%S") -> str:
    ...


@overload
def format_timestamp(timestamp: int, date_format: str = "%Y-%m-%d %H:%M:%S") -> Union[str, int]:
    ...


@overload
def format_timestamp(timestamp: float, date_format: str = "%Y-%m-%d %H:%M:%S") -> Union[str, float]:
    ...


@overload
def format_timestamp(timestamp: None, date_format: str = "%Y-%m-%d %H:%M:%S") -> None:
    ...


def format_timestamp(
    timestamp: Optional[Union[str, int, float]],
    date_format: str = "%Y-%m-%d %H:%M:%S",
) -> Optional[Union[str, int, float]]:
    """
    把 Unix 时间戳转换为指定格式的本地日期文本。

    :param timestamp: 字符串或数值时间戳；None 原样返回
    :param date_format: 成功转换时使用的本地日期格式
    :return: 成功时为日期文本；非数字文本或转换失败时返回原输入
    """
    if timestamp is None:
        return None
    if isinstance(timestamp, str) and not timestamp.isdigit():
        return timestamp
    try:
        return datetime.datetime.fromtimestamp(int(timestamp)).strftime(date_format)
    except (TypeError, ValueError, OverflowError, OSError):
        return timestamp


def parse_timestamp(value: str) -> float:
    """
    把日期表达转换为 Unix 时间戳，无法解析时返回零。
    """
    if not value:
        return 0
    try:
        parsed = _parse_date_text(value)
        return parsed.timestamp() if parsed else 0
    except (TypeError, ValueError, OverflowError, OSError):
        return 0


def format_minutes(minutes: int) -> str:
    """
    把分钟数格式化为小时和分钟组合文本。
    """
    if not minutes:
        return ""
    hours, remaining_minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}小时{remaining_minutes}分"
    return f"{remaining_minutes}分钟"


def format_remaining(value: str) -> str:
    """
    把本地日期时间文本格式化为距当前时间的剩余时长。
    """
    if not value:
        return ""
    try:
        target = datetime.datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return value
    difference = target - datetime.datetime.now()
    seconds = difference.seconds
    days = difference.days
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    if days > 0:
        return f"{days}天{hours}小时{minutes}分钟"
    if hours > 0:
        return f"{hours}小时{minutes}分钟"
    if minutes > 0:
        return f"{minutes}分钟"
    return ""
