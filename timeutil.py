from __future__ import annotations

import os
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo(os.getenv("TZ_NAME", "Asia/Tashkent"))


def now_local() -> datetime:
    return datetime.now(TZ)


def now_str() -> str:
    return now_local().strftime("%Y-%m-%d %H:%M:%S")


def today_str() -> str:
    return now_local().strftime("%Y-%m-%d")


def parse_date(value: str) -> date | None:
    value = (value or "").strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def day_bounds(day: str | date | None = None) -> tuple[str, str, str]:
    """Return (start, end, date_label) for a local calendar day."""
    if day is None:
        d = now_local().date()
    elif isinstance(day, date):
        d = day
    else:
        parsed = parse_date(day)
        if parsed is None:
            raise ValueError(f"Bad date: {day}")
        d = parsed
    start = datetime.combine(d, time.min, tzinfo=TZ)
    end = start + timedelta(days=1)
    return (
        start.strftime("%Y-%m-%d %H:%M:%S"),
        end.strftime("%Y-%m-%d %H:%M:%S"),
        d.strftime("%Y-%m-%d"),
    )


def period_bounds(period: str) -> tuple[str, str, str]:
    """period: today, yesterday, 7d, 30d, date:YYYY-MM-DD."""
    today = now_local().date()
    if period == "today":
        start, end, label = day_bounds(today)
        return start, end, label
    if period == "yesterday":
        start, end, label = day_bounds(today - timedelta(days=1))
        return start, end, label
    if period == "7d":
        start, _, _ = day_bounds(today - timedelta(days=6))
        _, end, _ = day_bounds(today)
        return start, end, f"{today - timedelta(days=6):%Y-%m-%d}..{today:%Y-%m-%d}"
    if period == "30d":
        start, _, _ = day_bounds(today - timedelta(days=29))
        _, end, _ = day_bounds(today)
        return start, end, f"{today - timedelta(days=29):%Y-%m-%d}..{today:%Y-%m-%d}"
    if period.startswith("date:"):
        return day_bounds(period.split(":", 1)[1])
    start, end, label = day_bounds(today)
    return start, end, label


def human_period(period: str) -> str:
    if period == "today":
        return "сегодня"
    if period == "yesterday":
        return "вчера"
    if period == "7d":
        return "7 дней"
    if period == "30d":
        return "30 дней"
    if period.startswith("date:"):
        return period.split(":", 1)[1]
    return period
