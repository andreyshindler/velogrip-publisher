"""Parse the owner's schedule text: "19:00", "מחר 19:00", "שישי 8:30", "14/12 19:00", "בעוד 2 שעות"."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, tzinfo

WEEKDAYS = {"ראשון": 6, "שני": 0, "שלישי": 1, "רביעי": 2, "חמישי": 3, "שישי": 4, "שבת": 5,
            "sunday": 6, "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5}
MAX_AHEAD = timedelta(days=60)


class ScheduleError(ValueError):
    pass


def parse_when(text: str, now: datetime, tz: tzinfo) -> datetime:
    """Return an aware datetime in the future. Raises ScheduleError with a Hebrew hint."""
    raw = " ".join(text.strip().lower().replace("ב-", " ").replace("בשעה", " ").split())
    now = now.astimezone(tz)

    m = re.fullmatch(r"(?:בעוד|in)\s+(\d+(?:\.\d+)?)\s*(שעות|שעה|דקות|דקה|h|hours?|m|min|minutes?)", raw)
    if m:
        n = float(m.group(1))
        delta = timedelta(hours=n) if m.group(2)[0] in "שh" else timedelta(minutes=n)
        return _check(now + delta, now)

    m = re.search(r"(\d{1,2})[:.](\d{2})\s*$", raw)
    if not m:
        raise ScheduleError("לא מצאתי שעה. כתוב למשל: 19:00, מחר 19:00, שישי 8:30, 14/12 19:00")
    hour, minute = int(m.group(1)), int(m.group(2))
    if hour > 23 or minute > 59:
        raise ScheduleError("שעה לא תקינה")
    day_part = re.sub(r"(^|\s)(ב|at)$", "", raw[:m.start()].strip()).strip()   # "מחר ב 19:00"
    day_part = day_part.removeprefix("יום").strip()

    if day_part in ("", "היום", "today"):
        when = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if when <= now and day_part == "":
            when += timedelta(days=1)  # "19:00" when it is already 20:00 → tomorrow
    elif day_part in ("מחר", "tomorrow"):
        when = (now + timedelta(days=1)).replace(hour=hour, minute=minute, second=0, microsecond=0)
    elif day_part in ("מחרתיים",):
        when = (now + timedelta(days=2)).replace(hour=hour, minute=minute, second=0, microsecond=0)
    elif day_part in WEEKDAYS:
        ahead = (WEEKDAYS[day_part] - now.weekday()) % 7
        when = (now + timedelta(days=ahead)).replace(hour=hour, minute=minute, second=0, microsecond=0)
        if when <= now:
            when += timedelta(days=7)
    else:
        d = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})|(\d{1,2})[/.](\d{1,2})(?:[/.](\d{2,4}))?", day_part)
        if not d:
            raise ScheduleError("לא הבנתי את היום. כתוב למשל: מחר 19:00, שישי 8:30, 14/12 19:00")
        if d.group(1):
            year, month, day = int(d.group(1)), int(d.group(2)), int(d.group(3))
        else:
            day, month = int(d.group(4)), int(d.group(5))
            year = int(d.group(6)) if d.group(6) else now.year
            year += 2000 if year < 100 else 0
        try:
            when = datetime(year, month, day, hour, minute, tzinfo=tz)
        except ValueError as exc:
            raise ScheduleError("תאריך לא תקין") from exc
        if not d.group(6) and not d.group(1) and when <= now:
            when = when.replace(year=year + 1)
    return _check(when, now)


def _check(when: datetime, now: datetime) -> datetime:
    if when <= now + timedelta(minutes=1):
        raise ScheduleError("הזמן הזה כבר עבר")
    if when - now > MAX_AHEAD:
        raise ScheduleError("אפשר לתזמן עד 60 יום קדימה")
    return when


HEB_DAYS = ["שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת", "ראשון"]


def describe(when: datetime, tz: tzinfo) -> str:
    when = when.astimezone(tz)
    return f"יום {HEB_DAYS[when.weekday()]} {when:%d/%m} בשעה {when:%H:%M}"
