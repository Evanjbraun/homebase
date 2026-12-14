"""Working-hours and quiet-hours windows like "08:00-18:00" (may wrap past midnight)."""

from __future__ import annotations

from datetime import datetime, time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def parse_window(spec: str) -> tuple[time, time] | None:
    if not spec:
        return None
    a, b = spec.split("-", 1)
    return time.fromisoformat(a), time.fromisoformat(b)


def in_window(t: time, spec: str) -> bool:
    w = parse_window(spec)
    if w is None:
        return False
    start, end = w
    if start == end:
        return True
    if start < end:
        return start <= t < end
    return t >= start or t < end  # wraps midnight


def local_now(now: datetime, tz: str) -> datetime:
    """Convert an aware UTC datetime to the configured zone (or the machine's)."""
    if tz:
        try:
            return now.astimezone(ZoneInfo(tz))
        except ZoneInfoNotFoundError:
            pass
    return now.astimezone()
