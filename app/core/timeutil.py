"""Date / time / timezone helpers (IANA zones, DST aware).

Four distinct operations, deliberately kept separate:

* convert_display  - same instant, shown in another zone (value text changes, moment does not)
* reinterpret      - same wall-clock digits, different zone (the moment changes)
* shift            - move the moment by a duration
* offset_for       - compute the UTC offset string to store in an explicit timezone field
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from app.core.models import UnsupportedOperation

RX_EXIF = re.compile(r"^(\d{4}):(\d{2}):(\d{2})[ T](\d{2}):(\d{2}):(\d{2})(\.\d+)?\s*(Z|[+\-]\d{2}:?\d{2})?$")
RX_ISO = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(\.\d+)?)?)?\s*(Z|[+\-]\d{2}:?\d{2})?$")


@lru_cache(maxsize=1)
def list_timezones() -> list[str]:
    return sorted(available_timezones())


def zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name.strip())
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        raise UnsupportedOperation(f"Unknown IANA timezone '{name}' (example: Europe/Berlin)") from None


def _tz_from(text: str | None):
    if not text:
        return None
    if text == "Z":
        return timezone.utc
    sign = 1 if text[0] == "+" else -1
    digits = text[1:].replace(":", "")
    return timezone(sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:4])))


def parse(text: str) -> tuple[datetime, str]:
    """Parse an EXIF ('YYYY:MM:DD HH:MM:SS') or ISO-8601 date. Returns (datetime, style)."""
    t = text.strip()
    m = RX_EXIF.match(t)
    if m:
        y, mo, d, h, mi, s = (int(m.group(i)) for i in range(1, 7))
        micro = int(float(m.group(7)) * 1_000_000) if m.group(7) else 0
        return datetime(y, mo, d, h, mi, s, micro, tzinfo=_tz_from(m.group(8))), "exif"
    m = RX_ISO.match(t)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        h, mi, s = int(m.group(4) or 0), int(m.group(5) or 0), int(m.group(6) or 0)
        micro = int(float(m.group(7)) * 1_000_000) if m.group(7) else 0
        style = "iso" if m.group(4) else "isodate"
        return datetime(y, mo, d, h, mi, s, micro, tzinfo=_tz_from(m.group(8))), style
    raise UnsupportedOperation(f"'{text}' is not a recognised date/time (use 2026-03-01T12:00:00+01:00 or 2026:03:01 12:00:00)")


def offset_string(dt: datetime) -> str:
    off = dt.utcoffset()
    if off is None:
        return ""
    total = int(off.total_seconds())
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    return f"{sign}{total // 3600:02d}:{(total % 3600) // 60:02d}"


def fmt(dt: datetime, style: str, utc_as_z: bool = False) -> str:
    frac = f".{dt.microsecond // 1000:03d}" if dt.microsecond else ""
    off = offset_string(dt)
    if utc_as_z and off == "+00:00":
        off = "Z"
    if style == "exif":
        return dt.strftime("%Y:%m:%d %H:%M:%S") + frac + off
    if style == "isodate":
        return dt.strftime("%Y-%m-%d")
    return dt.strftime("%Y-%m-%dT%H:%M:%S") + frac + off


def convert_display(text: str, target_tz: str, assume_tz: str = "UTC") -> str:
    """Same instant, expressed in `target_tz`. Naive inputs are first read as `assume_tz`."""
    dt, style = parse(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=zone(assume_tz))
    return fmt(dt.astimezone(zone(target_tz)), "iso" if style == "isodate" else style)


def reinterpret(text: str, tz: str) -> str:
    """Keep the wall-clock digits but declare them to be in `tz` (changes the actual moment)."""
    dt, style = parse(text)
    return fmt(dt.replace(tzinfo=zone(tz)), "iso" if style == "isodate" else style)


def shift(text: str, seconds: float) -> str:
    dt, style = parse(text)
    return fmt(dt + timedelta(seconds=seconds), style, utc_as_z=text.strip().endswith("Z"))


def offset_for(text: str, tz: str) -> str:
    """UTC offset ('+02:00') of zone `tz` at the wall-clock time in `text` (DST aware)."""
    dt, _ = parse(text)
    return offset_string(dt.replace(tzinfo=zone(tz)))


def to_utc(text: str, assume_tz: str = "UTC") -> str:
    dt, _style = parse(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=zone(assume_tz))
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
