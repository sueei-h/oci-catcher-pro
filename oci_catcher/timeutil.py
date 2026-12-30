"""Display timezone helpers.

All internal timing uses epoch seconds / monotonic clocks (timezone-independent).
Only rendering (logs, Telegram dashboard, alerts, lockfiles) converts to the
user-facing display timezone configured via TIMEZONE (default Asia/Ho_Chi_Minh).
The timezone can be hot-switched at runtime (Telegram `/tz`).
"""

from __future__ import annotations

import datetime as _dt
import re
from typing import Dict, Optional, Tuple

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment,misc]
    ZoneInfoNotFoundError = Exception  # type: ignore[assignment,misc]

DEFAULT_TIMEZONE = "Asia/Ho_Chi_Minh"

_ALIASES: Dict[str, str] = {
    "vn": "Asia/Ho_Chi_Minh",
    "vietnam": "Asia/Ho_Chi_Minh",
    "hcm": "Asia/Ho_Chi_Minh",
    "hanoi": "Asia/Ho_Chi_Minh",
    "saigon": "Asia/Ho_Chi_Minh",
    "ict": "Asia/Ho_Chi_Minh",
    "sg": "Asia/Singapore",
    "singapore": "Asia/Singapore",
    "jp": "Asia/Tokyo",
    "japan": "Asia/Tokyo",
    "kr": "Asia/Seoul",
    "korea": "Asia/Seoul",
    "utc": "UTC",
    "gmt": "UTC",
    "z": "UTC",
}

# Fixed-offset fallback when the host lacks tzdata (minimal containers / Windows without tzdata).
_FIXED_FALLBACK_MINUTES: Dict[str, int] = {
    "Asia/Ho_Chi_Minh": 420,
    "Asia/Saigon": 420,
    "Asia/Bangkok": 420,
    "Asia/Jakarta": 420,
    "Asia/Singapore": 480,
    "Asia/Kuala_Lumpur": 480,
    "Asia/Manila": 480,
    "Asia/Hong_Kong": 480,
    "Asia/Shanghai": 480,
    "Asia/Taipei": 480,
    "Asia/Tokyo": 540,
    "Asia/Seoul": 540,
    "Asia/Kolkata": 330,
    "Australia/Sydney": 600,
    "Europe/London": 0,
    "UTC": 0,
}

_OFFSET_RE = re.compile(r"^(?:utc|gmt)?([+-])(\d{1,2})(?::?(\d{2}))?$", re.IGNORECASE)

_current_tz: _dt.tzinfo = _dt.timezone(_dt.timedelta(minutes=420))
_current_name: str = DEFAULT_TIMEZONE


def _format_offset_minutes(total_minutes: int) -> str:
    if total_minutes == 0:
        return "UTC"
    sign = "+" if total_minutes > 0 else "-"
    hours, mins = divmod(abs(total_minutes), 60)
    return f"UTC{sign}{hours}" + (f":{mins:02d}" if mins else "")


def parse_timezone(raw: Optional[str]) -> Tuple[str, _dt.tzinfo]:
    """Parse IANA name (Asia/Ho_Chi_Minh), alias (vn, sg, utc) or offset (+7, UTC+7, -05:30)."""
    name = (raw or "").strip() or DEFAULT_TIMEZONE
    name = _ALIASES.get(name.lower(), name)

    if name.upper() == "UTC":
        return "UTC", _dt.timezone.utc

    match = _OFFSET_RE.match(name.replace(" ", ""))
    if match:
        sign = 1 if match.group(1) == "+" else -1
        hours = int(match.group(2))
        mins = int(match.group(3) or 0)
        if hours > 14 or mins >= 60:
            raise ValueError(f"Mui gio '{raw}' khong hop le (offset toi da +/-14:00).")
        total = sign * (hours * 60 + mins)
        return _format_offset_minutes(total), _dt.timezone(_dt.timedelta(minutes=total))

    if ZoneInfo is not None:
        try:
            return name, ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            pass

    if name in _FIXED_FALLBACK_MINUTES:
        return name, _dt.timezone(_dt.timedelta(minutes=_FIXED_FALLBACK_MINUTES[name]))

    raise ValueError(
        f"Mui gio '{raw}' khong hop le. Vi du: Asia/Ho_Chi_Minh, Asia/Singapore, UTC, +7, UTC+8."
    )


def set_timezone(raw: Optional[str]) -> str:
    """Activate display timezone globally; returns normalized name."""
    global _current_tz, _current_name
    name, tz = parse_timezone(raw)
    _current_tz = tz
    _current_name = name
    return name


def get_timezone_name() -> str:
    return _current_name


def now() -> _dt.datetime:
    return _dt.datetime.now(_current_tz)


def from_timestamp(ts: float) -> _dt.datetime:
    return _dt.datetime.fromtimestamp(ts, _current_tz)


def offset_label(dt: Optional[_dt.datetime] = None) -> str:
    """Short offset tag such as UTC+7, UTC+5:30 or UTC."""
    ref = dt or now()
    off = ref.utcoffset() or _dt.timedelta(0)
    return _format_offset_minutes(int(off.total_seconds() // 60))


def fmt_clock(ts: Optional[float] = None) -> str:
    dt = from_timestamp(ts) if ts else now()
    return dt.strftime("%H:%M:%S")


def fmt_full(ts: Optional[float] = None) -> str:
    dt = from_timestamp(ts) if ts else now()
    return f"{dt.strftime('%Y-%m-%d %H:%M:%S')} {offset_label(dt)}"


def fmt_ago(seconds: float) -> str:
    sec = max(0, int(seconds))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m"
    if sec < 86400:
        return f"{sec // 3600}h{(sec % 3600) // 60:02d}m"
    return f"{sec // 86400}d{(sec % 86400) // 3600:02d}h"
