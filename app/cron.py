"""Cron expressions: when a scheduled task runs. Five fields: minute hour day month weekday."""

import re
from datetime import date, datetime, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from .store import StoreError

FIELDS = (("minute", 0, 59), ("hour", 0, 23), ("day", 1, 31), ("month", 1, 12), ("weekday", 0, 7))
NAMES = {"month": "jan feb mar apr may jun jul aug sep oct nov dec".split(),
         "weekday": "sun mon tue wed thu fri sat".split()}
WEEKDAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
PART = re.compile(r"^(\*|\w+(?:-\w+)?)(?:/(\d+))?$")


def zone(name) -> ZoneInfo:
    try:
        return ZoneInfo(str(name))
    except (ValueError, OSError, KeyError):
        raise StoreError(f"unknown time zone {str(name)[:60]!r}; use e.g. Europe/Berlin")


def _number(text: str, field: str, low: int, high: int) -> int:
    names = NAMES.get(field, [])
    n = names.index(text) + (1 if field == "month" else 0) if text in names else int(text) if text.isdecimal() else -1
    if not low <= n <= high:
        raise StoreError(f"{text!r} is not a valid {field} in a schedule")
    return n


@lru_cache(maxsize=256)
def parse(expr: str) -> tuple:
    """-> (minutes, hours, days, months, weekdays with 0 = Sunday, days OR weekdays?, every hour?)"""
    parts = expr.lower().split()
    if len(parts) != 5:
        raise StoreError("a schedule has five fields: minute hour day month weekday, e.g. 0 4 * * sun")
    sets = []
    for text, (field, low, high) in zip(parts, FIELDS):
        values = set()
        for part in text.split(","):
            m = PART.match(part)
            if not m or m[2] and int(m[2]) == 0:
                raise StoreError(f"{part!r} is not a valid {field} in a schedule")
            if m[1] == "*":
                first, last = low, high
            else:
                first, _, last = m[1].partition("-")
                first = _number(first, field, low, high)
                last = _number(last, field, low, high) if last else high if m[2] else first
                if last < first:
                    raise StoreError(f"{part!r} is not a valid {field} in a schedule")
            values.update(range(first, last + 1, int(m[2] or 1)))
        sets.append(frozenset(v % 7 for v in values) if field == "weekday" else frozenset(values))
    # As in cron: with both a day and a weekday, either one is enough.
    either = not parts[2].startswith("*") and not parts[4].startswith("*")
    return (*sets, either, parts[1].startswith("*"))


def _on_day(p: tuple, d: date) -> bool:
    _, _, days, months, weekdays, either, _ = p
    in_days, in_weekdays = d.day in days, d.isoweekday() % 7 in weekdays
    return d.month in months and (in_days or in_weekdays if either else in_days and in_weekdays)


def due(expr: str, tz: str, timestamp: float) -> bool:
    """Does the task run in the minute of this timestamp?"""
    p, t = parse(expr), datetime.fromtimestamp(timestamp, zone(tz))
    if t.fold and not p[6]:
        return False  # clocks went back and this hour came around twice: run once
    return t.minute in p[0] and t.hour in p[1] and _on_day(p, t.date())


def next_run(expr: str, tz: str, after: float) -> float | None:
    """The next time it runs, or None if it never does (30 February)."""
    p, z = parse(expr), zone(tz)
    day = datetime.fromtimestamp(after, z).date()
    for _ in range(366 * 8 + 2):  # 29 February can be eight years away
        if _on_day(p, day):
            for hour in sorted(p[1]):
                for minute in sorted(p[0]):
                    t = datetime(day.year, day.month, day.day, hour, minute, tzinfo=z).timestamp()
                    real = datetime.fromtimestamp(t, z)
                    if t > after and (real.hour, real.minute) == (hour, minute):  # not skipped by summer time
                        return t
        day += timedelta(days=1)
    return None


def describe(expr: str) -> str:
    """The common schedules in words, anything else as it is."""
    minute, hour, day, month, weekday = expr.lower().split()
    if month == "*" and minute.isdecimal():
        at = f"{int(hour):02}:{int(minute):02}" if hour.isdecimal() else None
        if at and day == "*" and weekday == "*":
            return f"Every day at {at}"
        if at and day == "*":
            days = sorted(parse(expr)[4])
            return f"Every {' and '.join(WEEKDAYS[d] for d in days)} at {at}" if len(days) < 3 else f"Schedule {expr}"
        if at and day.isdecimal() and weekday == "*":
            return f"Every month on day {int(day)} at {at}"
        if hour == "*" and day == "*" and weekday == "*":
            return f"Every hour at minute {int(minute)}"
    if m := re.fullmatch(r"\*/(\d+) \* \* \* \*", expr):
        return f"Every {m[1]} minutes"
    return f"Schedule {expr}"
