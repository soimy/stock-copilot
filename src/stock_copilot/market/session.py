"""Mainland cash-market auction sessions in Beijing time."""

import json
from datetime import datetime, timedelta, timezone
from functools import cache
from importlib.resources import files

CN_TZ = timezone(timedelta(hours=8))


@cache
def trading_days() -> tuple[str, ...]:
    try:
        data = files("akshare").joinpath("data", "calendar.json").read_text(encoding="utf8")
        return tuple(json.loads(data))
    except (OSError, ValueError):
        return ()


def session_at(now: datetime) -> str:
    now = now.astimezone(CN_TZ)
    day = now.strftime("%Y%m%d")
    days = trading_days()
    if not days or not days[0] <= day <= days[-1]:
        return "CALENDAR_UNKNOWN"
    if day not in days:
        return "NON_TRADING_DAY"
    clock = now.strftime("%H%M")
    for end, phase in (
        ("0915", "PRE_OPEN"), ("0925", "OPEN_AUCTION"), ("0930", "PRE_CONTINUOUS"),
        ("1130", "MORNING"), ("1300", "LUNCH_BREAK"), ("1430", "AFTERNOON"),
        ("1457", "LATE_SESSION"), ("1500", "CLOSE_AUCTION"),
    ):
        if clock < end:
            return phase
    return "CLOSED"
