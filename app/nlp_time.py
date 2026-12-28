from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

_CN_NUM = {
    "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}
_WEEKDAY_MAP = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
_WEEKDAY_NAMES = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def format_repeat_rule(rule: str) -> str:
    if not rule:
        return ""
    if rule.startswith("daily:"):
        return f"每天 {rule.split(':', 1)[1]}"
    if rule.startswith("workday:"):
        return f"工作日 {rule.split(':', 1)[1]}"
    if rule.startswith("weekly:"):
        parts = rule.split(":")
        return f"每{_WEEKDAY_NAMES[int(parts[1])]} {parts[2]}:{parts[3]}"
    return rule


def _cn_to_int(s: str) -> int | None:
    s = s.strip()
    if s.isdigit():
        return int(s)
    if s in _CN_NUM:
        return _CN_NUM[s]
    if "十" in s:
        parts = s.split("十", 1)
        tens = _CN_NUM.get(parts[0], 1) if parts[0] else 1
        ones = _CN_NUM.get(parts[1], 0) if parts[1] else 0
        return tens * 10 + ones
    return None


@dataclass
class ParsedSchedule:
    remind_at: str  # "YYYY-MM-DD HH:MM:SS" or ""
    repeat_rule: str  # "", "daily:HH:MM", "workday:HH:MM", "weekly:0..6:HH:MM"
    cleaned_text: str
    targets: list[str]
    has_explicit_time: bool = False


_REL_SEC_RE = re.compile(r"(\d+|[一二两三四五六七八九十]+)\s*秒钟?(?:之后|后)")
_REL_MIN_RE = re.compile(r"(\d+|[一二两三四五六七八九十]+)\s*分钟?(?:之后|后)")
_REL_HOUR_RE = re.compile(r"(\d+|[一二两三四五六七八九十]+)\s*(?:个)?小时(?:之后|后)")
_REPEAT_DAILY_RE = re.compile(r"(?:每[天日]|每日)\s*(?:(早上|上午|中午|下午|晚上|今晚)?\s*(\d{1,2})[:：点时](\d{1,2}|半)?分?)?")
_REPEAT_WORKDAY_RE = re.compile(r"(?:每个?工作日|工作日)\s*(?:(早上|上午|中午|下午|晚上|今晚)?\s*(\d{1,2})[:：点时](\d{1,2}|半)?分?)?")
_REPEAT_WEEKLY_RE = re.compile(r"每个?周([一二三四五六日天])\s*(?:(早上|上午|中午|下午|晚上|今晚)?\s*(\d{1,2})[:：点时](\d{1,2}|半)?分?)?")

_DATE_REL_RE = re.compile(r"(今天|今日|明天|明日|后天|大后天)")
_DATE_WEEK_RE = re.compile(r"(本周|这周|下周)([一二三四五六日天])")
_DATE_YMD_RE = re.compile(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})[日号]?")
_DATE_MD_RE = re.compile(r"(\d{1,2})[月/](\d{1,2})[日号]?")
_TIME_HMS_RE = re.compile(
    r"(早上|早晨|上午|中午|下午|傍晚|晚上|今晚)?\s*"
    r"(\d{1,2}|[一二两三四五六七八九十]+)\s*[:：点时]\s*"
    r"(?:(\d{1,2}|半|整)\s*(?:分|[:：])?\s*(?:(\d{1,2})\s*秒?)?)?"
)
_AT_USER_RE = re.compile(r"@([^\s,，。；;]+)")


def _normalize_hms(
    period: str | None,
    hour_raw: str | None,
    min_raw: str | None,
    sec_raw: str | None = None,
) -> tuple[int, int, int]:
    if not hour_raw:
        return 9, 30, 0
    hour = _cn_to_int(hour_raw)
    if hour is None:
        hour = 9
    minute = 0
    if min_raw == "半":
        minute = 30
    elif min_raw and min_raw != "整":
        m_val = _cn_to_int(min_raw)
        if m_val is not None:
            minute = min(59, max(0, m_val))
    second = 0
    if sec_raw:
        s_val = _cn_to_int(sec_raw)
        if s_val is not None:
            second = min(59, max(0, s_val))

    if period in {"下午", "傍晚", "晚上", "今晚"} and 1 <= hour < 12:
        hour += 12
    elif period == "中午" and 1 <= hour <= 10:
        hour += 12
    hour = min(23, max(0, hour))
    return hour, minute, second


def parse_chinese_schedule(text: str, *, now: datetime | None = None) -> ParsedSchedule:
    """Parse Chinese natural-language date/time (down to seconds) & recurrence."""
    ref = now or datetime.now()
    working = text.strip()
    targets = _AT_USER_RE.findall(working)

    # 1. 周期规则优先：每天 / 工作日 / 每周X
    if m := _REPEAT_WORKDAY_RE.search(working):
        hh, mm, _ = _normalize_hms(m.group(1), m.group(2), m.group(3))
        cleaned = (working[: m.start()] + " " + working[m.end() :]).strip()
        return ParsedSchedule("", f"workday:{hh:02d}:{mm:02d}", re.sub(r"\s+", " ", cleaned), targets, True)

    if m := _REPEAT_WEEKLY_RE.search(working):
        wd = _WEEKDAY_MAP[m.group(1)]
        hh, mm, _ = _normalize_hms(m.group(2), m.group(3), m.group(4))
        cleaned = (working[: m.start()] + " " + working[m.end() :]).strip()
        return ParsedSchedule("", f"weekly:{wd}:{hh:02d}:{mm:02d}", re.sub(r"\s+", " ", cleaned), targets, True)

    if m := _REPEAT_DAILY_RE.search(working):
        hh, mm, _ = _normalize_hms(m.group(1), m.group(2), m.group(3))
        cleaned = (working[: m.start()] + " " + working[m.end() :]).strip()
        return ParsedSchedule("", f"daily:{hh:02d}:{mm:02d}", re.sub(r"\s+", " ", cleaned), targets, True)

    # 2. 相对秒 / 分钟 / 小时
    if m := _REL_SEC_RE.search(working):
        secs = _cn_to_int(m.group(1)) or 10
        dt = ref + timedelta(seconds=secs)
        cleaned = (working[: m.start()] + " " + working[m.end() :]).strip()
        return ParsedSchedule(dt.strftime("%Y-%m-%d %H:%M:%S"), "", re.sub(r"\s+", " ", cleaned), targets, True)

    if m := _REL_MIN_RE.search(working):
        mins = _cn_to_int(m.group(1)) or 10
        dt = ref + timedelta(minutes=mins)
        cleaned = (working[: m.start()] + " " + working[m.end() :]).strip()
        return ParsedSchedule(dt.strftime("%Y-%m-%d %H:%M:%S"), "", re.sub(r"\s+", " ", cleaned), targets, True)

    if m := _REL_HOUR_RE.search(working):
        hrs = _cn_to_int(m.group(1)) or 1
        dt = ref + timedelta(hours=hrs)
        cleaned = (working[: m.start()] + " " + working[m.end() :]).strip()
        return ParsedSchedule(dt.strftime("%Y-%m-%d %H:%M:%S"), "", re.sub(r"\s+", " ", cleaned), targets, True)

    # 3. 绝对/相对日期 + 时分秒
    target_date = None
    spans: list[tuple[int, int]] = []

    if m := _DATE_YMD_RE.search(working):
        target_date = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date()
        spans.append(m.span())
    elif m := _DATE_MD_RE.search(working):
        month, day = int(m.group(1)), int(m.group(2))
        year = ref.year
        candidate = datetime(year, month, day).date()
        if candidate < ref.date():
            candidate = datetime(year + 1, month, day).date()
        target_date = candidate
        spans.append(m.span())
    elif m := _DATE_WEEK_RE.search(working):
        which, wd_cn = m.group(1), m.group(2)
        target_wd = _WEEKDAY_MAP[wd_cn]
        delta_days = target_wd - ref.weekday()
        if which == "下周":
            delta_days += 7
        elif delta_days < 0:
            delta_days += 7
        target_date = (ref + timedelta(days=delta_days)).date()
        spans.append(m.span())
    elif m := _DATE_REL_RE.search(working):
        word = m.group(1)
        offset = {"今天": 0, "今日": 0, "明天": 1, "明日": 1, "后天": 2, "大后天": 3}[word]
        target_date = (ref + timedelta(days=offset)).date()
        spans.append(m.span())

    hour, minute, second = 9, 30, 0
    has_time = False
    if m := _TIME_HMS_RE.search(working):
        hour, minute, second = _normalize_hms(m.group(1), m.group(2), m.group(3), m.group(4))
        has_time = True
        spans.append(m.span())

    if target_date is None and has_time:
        target_date = ref.date()
        dt_candidate = datetime(target_date.year, target_date.month, target_date.day, hour, minute, second)
        if dt_candidate <= ref:
            target_date = (ref + timedelta(days=1)).date()

    remind_at = ""
    if target_date is not None:
        remind_at = datetime(target_date.year, target_date.month, target_date.day, hour, minute, second).strftime(
            "%Y-%m-%d %H:%M:%S"
        )

    if spans:
        spans.sort(reverse=True)
        for s, e in spans:
            working = working[:s] + " " + working[e:]

    return ParsedSchedule(
        remind_at=remind_at,
        repeat_rule="",
        cleaned_text=re.sub(r"\s+", " ", working).strip(),
        targets=targets,
        has_explicit_time=has_time,
    )
