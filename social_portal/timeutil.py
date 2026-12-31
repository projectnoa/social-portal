"""Time helpers. Everything is stored as Unix seconds (UTC) and shown in the portal's time zone."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones


def now() -> int:
    return int(time.time())


def zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def valid_zone(name: str) -> bool:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True


def zone_names() -> list[str]:
    return sorted(n for n in available_timezones() if "/" in n and not n.startswith(("Etc/", "SystemV/")))


def local(ts: int | float, tz: ZoneInfo) -> datetime:
    return datetime.fromtimestamp(ts, tz)


def fmt(ts: int | float | None, tz: ZoneInfo, pattern: str = "%a %d %b %Y, %H:%M") -> str:
    if not ts:
        return "-"
    return local(ts, tz).strftime(pattern)


def parse_local_input(value: str, tz: ZoneInfo) -> int:
    """Parse an <input type=datetime-local> value ("2026-01-05T09:30") in the portal's time zone."""
    naive = datetime.strptime(value.strip()[:16], "%Y-%m-%dT%H:%M")
    return int(naive.replace(tzinfo=tz).timestamp())


def to_local_input(ts: int | None, tz: ZoneInfo) -> str:
    return local(ts, tz).strftime("%Y-%m-%dT%H:%M") if ts else ""


def parse_graph_time(value) -> int:
    """Meta returns Unix seconds or ISO strings like 2022-07-12T19:11:07+0000."""
    if value in (None, ""):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    for pattern in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z"):
        try:
            return int(datetime.strptime(text, pattern).timestamp())
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return 0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def humanize_delta(seconds: int) -> str:
    seconds = abs(int(seconds))
    if seconds < 90:
        return "a minute" if seconds >= 45 else "moments"
    minutes = round(seconds / 60)
    if minutes < 60:
        return f"{minutes} min"
    hours = seconds / 3600
    if hours < 36:
        return f"{round(hours)} h"
    return f"{round(hours / 24)} days"


def ago(ts: int | None, at: int | None = None) -> str:
    if not ts:
        return "never"
    delta = (at or now()) - ts
    if delta < 45:
        return "just now"
    return f"{humanize_delta(delta)} ago" if delta > 0 else f"in {humanize_delta(delta)}"


def until(ts: int | None, at: int | None = None) -> str:
    if not ts:
        return "-"
    delta = ts - (at or now())
    return f"in {humanize_delta(delta)}" if delta > 0 else f"{humanize_delta(delta)} ago"


def start_of_local_day(ts: int, tz: ZoneInfo) -> datetime:
    day = local(ts, tz)
    return day.replace(hour=0, minute=0, second=0, microsecond=0)


def add_days_local(moment: datetime, days: int) -> datetime:
    """Add calendar days in local time (keeps the wall-clock hour across DST changes)."""
    naive = moment.replace(tzinfo=None) + timedelta(days=days)
    return naive.replace(tzinfo=moment.tzinfo)
