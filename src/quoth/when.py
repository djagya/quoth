"""The dates a query asks about: "yesterday", "this week", "on December 11", "11.12",
"вчера", "на этой неделе", "11 декабря" become one inclusive (first, last) date range.

Relative phrases resolve against `now`, an aware datetime whose own calendar date is
"today", so the caller picks the timezone. A day and month without a year is the next one
when it is at most a month ahead (an upcoming date: no note was written on it yet), else the
latest one not after today (11 December asked on 5 January is last year's). Weeks start on
Monday. Several
phrases in one query give the range spanning them all ("between Dec 1 and Dec 5").

`past` says the query looks back at notes: "yesterday", "last week", "last month", an explicit
date (or the day before one) that is today or earlier. "Today", "this week", "this month" and
future dates are mostly about plans, so they are not past. With several phrases, past only
when every one is.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
import re

_EN = (r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
       r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?")
_RU = r"января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря"
_MONTHS = {p: i for i, p in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
                                       "nov", "dec"), 1)}
_MONTHS.update({p: i for i, p in enumerate(("янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен",
                                            "окт", "ноя", "дек"), 1)})
_UPCOMING = timedelta(days=31)
_DAY = r"(?P<day>\d{1,2})(?:st|nd|rd|th|-го|-е)?"
_YEAR = r"(?:,?\s+(?P<year>\d{4})(?!\d))?"
# "the day before December 11", "накануне 11 декабря", "день после 11.12": one day off the date.
_SHIFT = (r"(?:(?P<shift>(?:the\s+)?day\s+(?:before|after)|накануне|за\s+день\s+до"
          r"|(?:на\s+следующий\s+)?день\s+после)\s+)?")

_EXPLICIT = [re.compile(_SHIFT + p) for p in (
    r"(?<![\d.-])(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})(?!\d)",            # 2026-12-11
    r"(?<![\d.,])(?P<day>\d{1,2})\.(?P<month>\d{1,2})\.(?P<year>\d{4}|\d{2})(?![\d]|\.\d)",  # 11.12.2026
    # Two digits each without a year, so "Python 3.12" or "1.5 hours" are never a date.
    r"(?<![\d.,])(?P<day>\d{2})\.(?P<month>\d{2})(?![\d]|\.\d)",                       # 11.12
    rf"\b{_DAY}\s+(?P<mon>{_EN}|{_RU})\.?(?!\w){_YEAR}",                                # 11 декабря
    # Month first in English only: in Russian "декабря 07" is the date's tail and a time.
    rf"\b(?P<mon>{_EN})\.?\s+{_DAY}(?!\d){_YEAR}",                                      # December 11
)]


def _week(today: date, back: int) -> tuple[date, date]:
    monday = today - timedelta(days=today.weekday() + 7 * back)
    return monday, monday + timedelta(days=6)


def _month(today: date, back: int) -> tuple[date, date]:
    first = today.replace(day=1)
    if back:
        first = (first - timedelta(days=1)).replace(day=1)
    following = (first + timedelta(days=32)).replace(day=1)
    return first, following - timedelta(days=1)


# (pattern, dates, looks back). Longest first: "day before yesterday" before "yesterday"
# (a match is blanked once used).
_RELATIVE = [(re.compile(p), fn, back) for p, fn, back in (
    (r"\b(?:the\s+)?day\s+before\s+yesterday\b|\bпозавчера\w*", lambda t: (t - timedelta(2),) * 2, True),
    (r"\byesterday\b|\bвчера\w*", lambda t: (t - timedelta(1),) * 2, True),
    (r"\btoday\b|\btonight\b|\bthis\s+morning\b|\bсегодня\w*", lambda t: (t, t), False),
    (r"\bthis\s+week\b|\bэт(?:а|ой|у)\s+недел\w*", lambda t: _week(t, 0), False),
    (r"\blast\s+week\b|\bпрошл(?:ая|ой|ую)\s+недел\w*", lambda t: _week(t, 1), True),
    (r"\bthis\s+month\b|\bэт(?:ом|от)\s+месяц\w*", lambda t: _month(t, 0), False),
    (r"\blast\s+month\b|\bпрошл(?:ом|ый)\s+месяц\w*", lambda t: _month(t, 1), True),
)]


def _explicit(m: re.Match, today: date) -> date | None:
    g = m.groupdict()
    month = int(g["month"]) if g.get("month") else _MONTHS[g["mon"][:3]]

    def on(years):  # the valid dates of this day and month in `years` (no 31.02)
        for year in years:
            try:
                yield date(year, month, int(g["day"]))
            except ValueError:
                pass

    if g.get("year"):
        day = next(on([int(g["year"]) + (2000 if len(g["year"]) == 2 else 0)]), None)
    else:
        day = next((d for d in on(range(today.year, today.year + 2)) if d > today), None)
        if day is None or day - today > _UPCOMING:
            day = next((d for d in on(range(today.year, today.year - 8, -1)) if d <= today), None)
    if day is None:
        return None
    if g["shift"]:
        day += timedelta(days=-1 if g["shift"].endswith(("before", "до", "накануне")) else 1)
    return day


def span(query: str, now: datetime) -> tuple[date, date, bool] | None:
    """(first, last, past) the query names, dates inclusive; None when it names none."""
    text = str(query or "").casefold().replace("ё", "е")
    today = now.date()
    found: list[date] = []
    back: list[bool] = []

    def take(days, past: bool, m: re.Match) -> str:
        """Keep a match's dates and blank it, so a shorter phrase never matches it again."""
        if None in days:
            return m.group(0)
        found.extend(days)
        back.append(past)
        return " " * len(m.group(0))

    for pattern in _EXPLICIT:
        text = pattern.sub(lambda m: (lambda d: take((d,), d is not None and d <= today, m))(_explicit(m, today)),
                           text)
    for pattern, resolve, past in _RELATIVE:
        text = pattern.sub(lambda m: take(resolve(today), past, m), text)
    return (min(found), max(found), all(back)) if found else None
