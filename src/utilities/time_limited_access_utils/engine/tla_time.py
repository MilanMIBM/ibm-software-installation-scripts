"""Time helpers for the time-limited-access engine: "now", durations, end dates and display.

Rules (plan §4, contract §A):
  * Every stored time is UTC, written as "YYYY-MM-DDTHH:MM:SSZ".
  * A date on its own ("2026-12-31") means "access through that day": 23:59:59 in the local time zone (or --tz),
    then converted to UTC.
  * Durations are a number plus a unit: s, m (minutes), h, d, w. Parts can be combined ("1d12h"). A leading "-" or
    "+" gives the sign.
  * Inside the pod the time zone database is empty, so nothing here needs zoneinfo. A named zone (--tz Europe/Paris)
    uses zoneinfo when it is there; "local" or no zone uses the system's own rules; "UTC" and "+02:00" style offsets
    always work.

Python 3.9 compatible, standard library only.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Mapping, Optional

UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_DUR_FULL = re.compile(r"^\s*([+-]?)\s*((?:\d+\s*[smhdw]\s*)+)$", re.IGNORECASE)
_DUR_PART = re.compile(r"(\d+)\s*([smhdw])", re.IGNORECASE)
_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# A date with a zone but no time: 2026-12-31Z, 2026-12-31-05:00, 2026-12-31+0100 (fromisoformat would read the zone's
# first character as the date/time separator and the rest as a clock time).
_DATE_ZONE = re.compile(r"^(\d{4}-\d{2}-\d{2})\s*(Z|[+-]\d{2}:?\d{2})$", re.IGNORECASE)
_OFFSET = re.compile(r"^(?:UTC|GMT)?\s*([+-])(\d{1,2})(?::?(\d{2}))?$", re.IGNORECASE)

ISO_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


# ---------------------------------------------------------------------------------------------------------------
# now
# ---------------------------------------------------------------------------------------------------------------
def now(override: Optional[str] = None, env: Optional[Mapping[str, str]] = None) -> datetime:
    """Aware UTC "now" without microseconds. `override` (--now-override) wins, then $TLA_NOW, then the clock."""
    text = override or (env or {}).get("TLA_NOW") or ""
    if text:
        return parse_iso(text)
    return datetime.now(timezone.utc).replace(microsecond=0)


# ---------------------------------------------------------------------------------------------------------------
# ISO timestamps (stored form)
# ---------------------------------------------------------------------------------------------------------------
def parse_iso(text: str) -> datetime:
    """Parses a stored or user-given ISO timestamp. "Z" and fractions are accepted; a naive value counts as UTC."""
    if isinstance(text, datetime):
        dt = text
    else:
        s = str(text).strip()
        if not s:
            raise ValueError("empty timestamp")
        if s.endswith(("Z", "z")):
            s = s[:-1] + "+00:00"
        s = s.replace(" ", "T", 1) if "T" not in s and " " in s else s
        # Python 3.9 fromisoformat only takes 0, 3 or 6 fraction digits: drop the fraction entirely.
        s = re.sub(r"(\d{2}:\d{2}:\d{2})\.\d+", r"\1", s)
        # ... and only +HH:MM offsets: 2026-12-31T18:00+0100 -> 2026-12-31T18:00+01:00
        s = re.sub(r"(T\d{2}:\d{2}(?::\d{2})?[+-]\d{2})(\d{2})$", r"\1:\2", s)
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            raise ValueError("not an ISO timestamp: %r" % text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0)


def iso(dt: Optional[datetime]) -> Optional[str]:
    """Stored form of a time, or None."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime(ISO_FORMAT)


def maybe_iso(text: Optional[str]) -> Optional[datetime]:
    """parse_iso for an optional stored value."""
    return parse_iso(text) if text else None


# ---------------------------------------------------------------------------------------------------------------
# durations
# ---------------------------------------------------------------------------------------------------------------
def is_duration(text: str) -> bool:
    return bool(_DUR_FULL.match(str(text or "")))


def parse_duration(text: str, allow_negative: bool = True) -> timedelta:
    """'14d', '2w', '12h', '1d12h', '-5d', '30m' -> timedelta. A bare number has no unit and is refused."""
    s = str(text or "").strip()
    m = _DUR_FULL.match(s)
    if not m:
        if re.match(r"^[+-]?\d+$", s):
            raise ValueError("duration %r has no unit; use h, d or w (for example 14d)" % text)
        raise ValueError("not a duration: %r (use a number and h, d or w, for example 14d)" % text)
    seconds = sum(int(n) * UNIT_SECONDS[u.lower()] for n, u in _DUR_PART.findall(m.group(2)))
    if m.group(1) == "-":
        if not allow_negative:
            raise ValueError("negative duration not allowed here: %r" % text)
        seconds = -seconds
    return timedelta(seconds=seconds)


def format_duration(td: timedelta, signed: bool = False) -> str:
    """timedelta -> the largest exact unit among d, h, m, s ('30d', '36h', '90m'). signed=True adds '+'."""
    total = int(round(td.total_seconds()))
    sign = "-" if total < 0 else ("+" if signed else "")
    total = abs(total)
    if total == 0:
        return sign.replace("-", "") + "0h"
    for unit in ("d", "h", "m", "s"):
        size = UNIT_SECONDS[unit]
        if total % size == 0:
            return "%s%d%s" % (sign, total // size, unit)
    return "%s%ds" % (sign, total)


_HUMAN_UNITS = (("d", 86400), ("h", 3600), ("m", 60), ("s", 1))


def format_human(td: timedelta, signed: bool = False) -> str:
    """timedelta -> what people read: at most the two largest units, days down to seconds.

    '+30d', '-5d', '+21d 9h' (21d 9h 46m 5s), '-59m 42s', '1d 12h', '-1h'. A unit that is zero is left out
    ('21d' for 21d 0h 46m). signed=True adds '+'. Stored values keep format_duration (exact, machine-readable).
    """
    total = int(round(td.total_seconds()))
    sign = "-" if total < 0 else ("+" if signed else "")
    total = abs(total)
    if total == 0:
        return "0m"
    parts = []
    for i, (unit, size) in enumerate(_HUMAN_UNITS):
        if total >= size:
            first = total // size
            parts.append("%d%s" % (first, unit))
            if i + 1 < len(_HUMAN_UNITS):
                nunit, nsize = _HUMAN_UNITS[i + 1]
                second = (total - first * size) // nsize
                if second:
                    parts.append("%d%s" % (second, nunit))
            break
    return sign + " ".join(parts)


def human_duration_text(text: Optional[str], signed: bool = False) -> str:
    """A stored duration ('1849565s', '30d') in format_human form; unparsable text is returned as it is."""
    try:
        return format_human(parse_duration(str(text)), signed=signed)
    except ValueError:
        return str(text)


def calendar_days(text: str) -> int:
    """Whole days a duration names through its d and w parts ('1d12h' -> 1, '2w' -> 14, '-3d' -> -3, '36h' -> 0).

    Those parts move an end date by calendar days (add_days_local); the rest is a fixed span of time."""
    s = str(text or "").strip()
    m = _DUR_FULL.match(s)
    if not m:
        return 0
    days = sum(int(n) * (7 if u.lower() == "w" else 1) for n, u in _DUR_PART.findall(m.group(2))
               if u.lower() in ("d", "w"))
    return -days if m.group(1) == "-" else days


def add_days_local(dt: datetime, days: int, tz: Optional[tzinfo]) -> datetime:
    """dt moved by whole calendar days on the wall clock of tz (None = system local), as aware UTC.

    A date-only end (23:59:59 local, plan D6) stays at 23:59:59 local across a DST change, where adding N * 24h
    would land an hour off (22:59:59, or 00:59:59 of the next day)."""
    if not days:
        return dt
    local = to_local(dt, tz)
    return localize(local.replace(tzinfo=None) + timedelta(days=days), tz)


def humanize(td: timedelta) -> str:
    """Rough human form for tables: '13d 4h', '5h 10m', '12m', '0m'. Always positive."""
    total = abs(int(td.total_seconds()))
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return "%dd %dh" % (days, hours) if hours else "%dd" % days
    if hours:
        return "%dh %dm" % (hours, minutes) if minutes else "%dh" % hours
    return "%dm" % minutes


def relative(when: Optional[datetime], ref: datetime) -> str:
    """'in 13d 4h', 'overdue 2h' or '-'."""
    if when is None:
        return "-"
    delta = when - ref
    if delta.total_seconds() <= 0:
        return "overdue %s" % humanize(delta) if delta.total_seconds() < -59 else "due now"
    return "in %s" % humanize(delta)


# ---------------------------------------------------------------------------------------------------------------
# time zones
# ---------------------------------------------------------------------------------------------------------------
def resolve_tz(name: Optional[str]) -> Optional[tzinfo]:
    """--tz value -> tzinfo. None / '' / 'local' -> None, meaning the system's own local rules."""
    if not name or str(name).strip().lower() in ("local", "system"):
        return None
    s = str(name).strip()
    if s.upper() in ("UTC", "Z", "GMT", "ETC/UTC"):
        return timezone.utc
    m = _OFFSET.match(s)
    if m:
        hours, minutes = int(m.group(2)), int(m.group(3) or 0)
        if hours > 23 or minutes > 59:
            raise ValueError("bad UTC offset: %r" % name)
        delta = timedelta(hours=hours, minutes=minutes)
        return timezone(-delta if m.group(1) == "-" else delta)
    try:
        from zoneinfo import ZoneInfo  # noqa: PLC0415 - optional, missing data inside the pod
        return ZoneInfo(s)
    except Exception:
        raise ValueError("unknown time zone %r (no time zone data here; use an offset such as +01:00 or UTC)" % name)


def localize(naive: datetime, tz: Optional[tzinfo]) -> datetime:
    """A wall-clock time in `tz` (None = system local) -> aware UTC."""
    if naive.tzinfo is not None:
        return naive.astimezone(timezone.utc)
    if tz is None:
        return naive.astimezone(timezone.utc)  # naive.astimezone() uses the system local rules, DST included
    return naive.replace(tzinfo=tz).astimezone(timezone.utc)


def to_local(dt: datetime, tz: Optional[tzinfo]) -> datetime:
    return dt.astimezone() if tz is None else dt.astimezone(tz)


def format_local(dt: Optional[datetime], tz: Optional[tzinfo], empty: str = "-") -> str:
    """'2026-12-14 23:59' in the display zone."""
    if dt is None:
        return empty
    return to_local(dt, tz).strftime("%Y-%m-%d %H:%M")


def tz_label(tz: Optional[tzinfo]) -> str:
    if tz is None:
        return "local"
    if tz is timezone.utc:
        return "UTC"
    return str(tz)


# ---------------------------------------------------------------------------------------------------------------
# end dates given by the user
# ---------------------------------------------------------------------------------------------------------------
def parse_end(text: str, tz: Optional[tzinfo]) -> datetime:
    """--expires-on / --on value -> aware UTC.

    '2026-12-31'              end of that day (23:59:59) in tz
    '2026-12-31 18:00'        that wall-clock time in tz ('T' works too, seconds optional)
    '2026-12-31T18:00:00Z'    exact (an explicit offset or Z wins over tz)
    '2026-12-31Z'             end of that day in that zone ('2026-12-31-05:00' = 2027-01-01T04:59:59Z)
    """
    s = str(text or "").strip()
    if not s:
        raise ValueError("empty date")
    if _DATE_ONLY.match(s):
        try:
            day = datetime.strptime(s, "%Y-%m-%d")
        except ValueError:
            raise ValueError("not a valid date: %r" % text)
        return localize(day.replace(hour=23, minute=59, second=59), tz)
    m = _DATE_ZONE.match(s)
    if m:
        try:
            day = datetime.strptime(m.group(1), "%Y-%m-%d")
        except ValueError:
            raise ValueError("not a valid date: %r" % text)
        zone = timezone.utc if m.group(2).upper() == "Z" else resolve_tz(m.group(2))
        return localize(day.replace(hour=23, minute=59, second=59), zone)
    t = s.replace(" ", "T", 1)
    has_zone = t.endswith(("Z", "z")) or bool(re.search(r"[+-]\d{2}:?\d{2}$", t[10:]))
    if has_zone:
        return parse_iso(t)
    t = re.sub(r"(\d{2}:\d{2}:\d{2})\.\d+", r"\1", t)
    try:
        naive = datetime.fromisoformat(t)
    except ValueError:
        raise ValueError("not a date or date-time: %r (use 2026-12-31 or 2026-12-31 18:00)" % text)
    return localize(naive.replace(microsecond=0), tz)
