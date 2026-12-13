"""The dates a query asks about: "yesterday", "this week", "on December 11", "11.12",
"вчера", "на этой неделе", "11 декабря" become one inclusive (first, last) date range.

Relative phrases resolve against `now`, an aware datetime whose own calendar date is
"today", so the caller picks the timezone. A day and month without a year is the next one
when it is at most 31 days ahead (an upcoming date: no note was written on it yet), else the
latest one not after today (11 December asked on 5 January is last year's). Weeks start on
Monday. A query that names two different dates or ranges names none: guessing which one was
meant would rank the wrong notes first.

Numbers that merely look like dates are not dates: a bare "12.05" counts only after a date
preposition ("on 12.05", "на 12.05"), a year needs four digits (1990..2100) and must not be
followed by a currency or unit word, and "may" is the month only as "May" or after "on"/"in".

`past` says the query looks back at notes: "yesterday", "last week", "last month", an explicit
date that is today or earlier. "Today", "this week", "this month" and future dates are mostly
about plans, so they are not past.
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
_Y = r"(?:199\d|20\d\d|2100)"
# A year after the month is the year only when nothing like a unit follows ("5 мая 2000 рублей").
_YEAR = rf"(?:,?\s+(?P<year>{_Y})(?!\d)(?=\s*(?:$|[^\w\s]|г(?!\w)|года|year)))?"
_ON = r"(?P<on>\b(?:on|in)\s+)?"  # "on 3 may": the only way a lowercase "may" is the month
_PREP = r"\b(?:on|of|на|от|за|к|до|с|по)\s+"  # a day and month without a year follow one of these

_EXPLICIT = [re.compile(p, re.I) for p in (
    rf"(?<![\d.-])(?P<year>{_Y})-(?P<month>\d{{2}})-(?P<day>\d{{2}})(?!\d)",             # 2026-12-11
    rf"(?<![\d.,])(?P<day>\d{{1,2}})\.(?P<month>\d{{1,2}})\.(?P<year>{_Y})(?![\d]|\.\d)",  # 11.12.2026
    # Two digits each, so "Python 3.12" or "1.5 hours" are never a date; and only after a
    # preposition, so a price, a time or a version ("12.05 EUR", "в 10.05", "Ubuntu 22.04") is not.
    rf"{_PREP}(?P<day>\d{{2}})\.(?P<month>\d{{2}})(?![\d]|\.\d)",                          # on 11.12
    rf"{_ON}\b{_DAY}\s+(?P<mon>{_EN}|{_RU})\.?(?!\w){_YEAR}",                              # 11 декабря
    # Month first in English only: in Russian "декабря 07" is the date's tail and a time.
    rf"{_ON}\b(?P<mon>{_EN})(?P<dot>\.)?\s+{_DAY}(?!\w){_YEAR}",                            # December 11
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
_RELATIVE = [(re.compile(p, re.I), fn, back) for p, fn, back in (
    (r"\b(?:the\s+)?day\s+before\s+yesterday\b|\bпозавчера\w*", lambda t: (t - timedelta(2),) * 2, True),
    (r"\byesterday\b|\bвчера\w*", lambda t: (t - timedelta(1),) * 2, True),
    (r"\btoday\b|\bсегодня\w*", lambda t: (t, t), False),
    (r"\bthis\s+week\b|\bэт(?:а|ой|у)\s+недел\w*", lambda t: _week(t, 0), False),
    (r"\blast\s+week\b|\bпрошл(?:ая|ой|ую)\s+недел\w*", lambda t: _week(t, 1), True),
    (r"\bthis\s+month\b|\bэт(?:ом|от)\s+месяц\w*", lambda t: _month(t, 0), False),
    (r"\blast\s+month\b|\bпрошл(?:ом|ый)\s+месяц\w*", lambda t: _month(t, 1), True),
)]
# Written without a dot, these are also first names ("ask Jan 3 questions"): a date only at the end or before punctuation.
_SHORT = {"jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec"}


def _explicit(m: re.Match, today: date) -> date | None:
    g = m.groupdict()
    mon = g.get("mon")
    if mon and mon.lower() == "may" and mon != "May" and not g["on"]:
        return None  # "2 may differ", "step 1 may fail"
    if mon and "dot" in g and not g["dot"] and mon.lower() in _SHORT and re.match(r"\s*\w", m.string[m.end():]):
        return None  # month first only
    month = int(g["month"]) if g.get("month") else _MONTHS[mon[:3].lower()]

    def on(years):  # the valid dates of this day and month in `years` (no 31.02)
        for year in years:
            try:
                yield date(year, month, int(g["day"]))
            except ValueError:
                pass

    if g.get("year"):
        return next(on([int(g["year"])]), None)
    day = next((d for d in on(range(today.year, today.year + 2)) if d > today), None)
    if day is None or day - today > _UPCOMING:
        day = next((d for d in on(range(today.year, today.year - 8, -1)) if d <= today), None)
    return day


def span(query: str, now: datetime) -> tuple[date, date, bool] | None:
    """(first, last, past) the query names, dates inclusive; None when it names none or several."""
    text = str(query or "")
    today = now.date()
    found: set[tuple[date, date]] = set()
    back: list[bool] = []

    def take(days, past: bool, m: re.Match) -> str:
        """Keep a match's dates and blank it, so a shorter phrase never matches it again."""
        if None in days:
            return m.group(0)
        found.add((min(days), max(days)))
        back.append(past)
        return " " * len(m.group(0))

    for pattern in _EXPLICIT:
        text = pattern.sub(lambda m: (lambda d: take((d,), d is not None and d <= today, m))(_explicit(m, today)),
                           text)
    for pattern, resolve, past in _RELATIVE:
        text = pattern.sub(lambda m: take(resolve(today), past, m), text)
    return (*next(iter(found)), all(back)) if len(found) == 1 else None
