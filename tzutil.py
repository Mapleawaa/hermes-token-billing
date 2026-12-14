"""Time-zone and timestamp helpers.

Hermes runs on machines all over the world, so the peak/off-peak window is
always evaluated in an explicit IANA time zone (default ``Asia/Shanghai``,
UTC+8) rather than the host's local zone.  ``zoneinfo`` is stdlib on 3.9+;
the fixed UTC+8 fallback keeps the plugin working on minimal interpreters.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta, timezone

logger = logging.getLogger(__name__)

DEFAULT_TZ = "Asia/Shanghai"
FIXED_CST = timezone(timedelta(hours=8), name="CST")


def resolve_tz(name: str | None):
    """Resolve an IANA zone name to a tzinfo, falling back to UTC+8."""

    name = (name or DEFAULT_TZ).strip() or DEFAULT_TZ
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 - optional tz database
        logger.warning("unknown time zone %r, falling back to UTC+08:00", name)
        return FIXED_CST


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def now_local(tz) -> datetime:
    return datetime.now(timezone.utc).astimezone(tz)


def parse_ts(value) -> datetime | None:
    """Normalise an ISO-8601 string / datetime / epoch number to aware UTC.

    Returns ``None`` when the value cannot be interpreted; callers fall back to
    "now".  Naive datetimes are assumed to be UTC, matching how Hermes stamps
    its observer payloads.
    """

    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%d %H:%M:%S%z", "%Y-%m-%d %H:%M:%S"):
                try:
                    dt = datetime.strptime(text, fmt)
                    break
                except ValueError:
                    continue
            else:
                return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso_utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_clock(value: str | None, default: str = "00:00") -> time:
    """Parse ``"HH:MM"`` (also accepts ``"H:MM"`` / ``"HH:MM:SS"``)."""

    text = (value or default).strip() or default
    parts = text.split(":")
    try:
        hour = int(parts[0])
        minute = int(parts[1]) if len(parts) > 1 else 0
        second = int(parts[2]) if len(parts) > 2 else 0
    except (ValueError, IndexError):
        return parse_clock(default, "00:00")
    hour = min(max(hour, 0), 23)
    minute = min(max(minute, 0), 59)
    second = min(max(second, 0), 59)
    return time(hour=hour, minute=minute, second=second)


def minutes_of_day(value: str | None, default: str = "00:00") -> int:
    t = parse_clock(value, default)
    return t.hour * 60 + t.minute


def day_key(dt_local: datetime) -> str:
    return dt_local.strftime("%Y-%m-%d")


def month_key(dt_local: datetime) -> str:
    return dt_local.strftime("%Y-%m")


def parse_day(value: str) -> date | None:
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def parse_month(value: str) -> tuple[int, int] | None:
    try:
        dt = datetime.strptime(value, "%Y-%m")
    except (TypeError, ValueError):
        return None
    return dt.year, dt.month


def month_bounds(year: int, month: int) -> tuple[str, str]:
    """Return inclusive first/last day keys for a calendar month."""

    first = date(year, month, 1)
    if month == 12:
        nxt = date(year + 1, 1, 1)
    else:
        nxt = date(year, month + 1, 1)
    last = nxt - timedelta(days=1)
    return first.isoformat(), last.isoformat()


def is_last_day_of_month(dt_local: datetime) -> bool:
    tz = dt_local.tzinfo
    _, last = month_bounds(dt_local.year, dt_local.month)
    tomorrow = (dt_local + timedelta(days=1)).astimezone(tz).date()
    return tomorrow.isoformat() > last


def shift_day(day: str, delta: int) -> str:
    d = parse_day(day)
    if d is None:
        return day
    return (d + timedelta(days=delta)).isoformat()


def previous_day(dt_local: datetime) -> str:
    return (dt_local.date() - timedelta(days=1)).isoformat()


def previous_month(dt_local: datetime) -> tuple[str, str]:
    year, month = dt_local.year, dt_local.month
    if month == 1:
        year, month = year - 1, 12
    else:
        month -= 1
    return f"{year:04d}-{month:02d}", month_bounds(year, month)[1]


def days_between(start_day: str, end_day: str, limit: int = 400) -> list[str]:
    start = parse_day(start_day)
    end = parse_day(end_day)
    if start is None or end is None or start > end:
        return []
    out: list[str] = []
    cursor = start
    while cursor <= end and len(out) < limit:
        out.append(cursor.isoformat())
        cursor += timedelta(days=1)
    return out
