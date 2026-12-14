"""Date phrases in a query -> the inclusive date range recall nudges up (`quoth.when`)."""
from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from quoth.when import span

BERLIN = ZoneInfo("Europe/Berlin")
# Sunday 13 December 2026, mid-morning in Berlin.
NOW = datetime(2026, 12, 13, 10, 0, tzinfo=BERLIN)
D = date


@pytest.mark.parametrize("query, expected", [
    # relative, English
    ("what did I write yesterday", (D(2026, 12, 12), D(2026, 12, 12))),
    ("What did I write today?", (D(2026, 12, 13), D(2026, 12, 13))),
    ("the day before yesterday", (D(2026, 12, 11), D(2026, 12, 11))),
    ("what happened this week", (D(2026, 12, 7), D(2026, 12, 13))),
    ("what happened last week", (D(2026, 11, 30), D(2026, 12, 6))),
    ("plans this month", (D(2026, 12, 1), D(2026, 12, 31))),
    ("spending last month", (D(2026, 11, 1), D(2026, 11, 30))),
    # relative, Russian (any case, ё/е)
    ("что я писал вчера", (D(2026, 12, 12), D(2026, 12, 12))),
    ("Вчерашние заметки", (D(2026, 12, 12), D(2026, 12, 12))),
    ("позавчера", (D(2026, 12, 11), D(2026, 12, 11))),
    ("что было на этой неделе", (D(2026, 12, 7), D(2026, 12, 13))),
    ("на прошлой неделе", (D(2026, 11, 30), D(2026, 12, 6))),
    ("в прошлом месяце", (D(2026, 11, 1), D(2026, 11, 30))),
    # explicit, no year: the latest such date not after today
    ("what did I write on December 11", (D(2026, 12, 11), D(2026, 12, 11))),
    ("on Dec. 11th", (D(2026, 12, 11), D(2026, 12, 11))),
    # a short month is a name before a word ("ask Jan 3 questions"), but after "on" it is the month
    ("on Dec 11 meeting", (D(2026, 12, 11), D(2026, 12, 11))),
    ("on dec 11 what happened", (D(2026, 12, 11), D(2026, 12, 11))),
    ("in Nov 5 we met", (D(2026, 11, 5), D(2026, 11, 5))),
    ("11 December", (D(2026, 12, 11), D(2026, 12, 11))),
    ("on December 20", (D(2026, 12, 20), D(2026, 12, 20))),  # at most a month ahead: upcoming
    ("on January 20", (D(2026, 1, 20), D(2026, 1, 20))),     # further ahead: the past one
    ("my flight on 20 March", (D(2026, 3, 20), D(2026, 3, 20))),  # a plan reads as last March: it only nudges
    ("встреча 14 декабря 07:00", (D(2026, 12, 14), D(2026, 12, 14))),  # "декабря 07" is no date
    ("on 3 May", (D(2026, 5, 3), D(2026, 5, 3))),
    ("May 3rd", (D(2026, 5, 3), D(2026, 5, 3))),
    ("what did I write on may 5", (D(2026, 5, 5), D(2026, 5, 5))),
    ("Dec 11", (D(2026, 12, 11), D(2026, 12, 11))),
    # four digits after day and month are the year, even an amount: 5 May 2000 matches no note
    ("заплатил 5 мая 2000 рублей", (D(2000, 5, 5), D(2000, 5, 5))),
    ("on 5 May 2000 km we drove", (D(2000, 5, 5), D(2000, 5, 5))),
    ("11 декабря 2025 Европа", (D(2025, 12, 11), D(2025, 12, 11))),
    ("on ſept 3", (D(2026, 9, 3), D(2026, 9, 3))),  # re.I reads "ſ" as "s"; the month key is casefolded
    ("3 ſeptember", (D(2026, 9, 3), D(2026, 9, 3))),
    ("5 мая 2025 года", (D(2025, 5, 5), D(2025, 5, 5))),
    ("on 11.12.2025.", (D(2025, 12, 11), D(2025, 12, 11))),
    ("что я писал 11 декабря", (D(2026, 12, 11), D(2026, 12, 11))),
    ("11-го декабря", (D(2026, 12, 11), D(2026, 12, 11))),
    ("3 мая", (D(2026, 5, 3), D(2026, 5, 3))),
    # a bare dd.mm: two digits, a dot and two digits, alone
    ("что было 11.12", (D(2026, 12, 11), D(2026, 12, 11))),
    ("what happened on 11.12", (D(2026, 12, 11), D(2026, 12, 11))),
    ("на 11.12", (D(2026, 12, 11), D(2026, 12, 11))),
    ("на 11.12 была заметка", (D(2026, 12, 11), D(2026, 12, 11))),
    ("what did I write on 11.12.", (D(2026, 12, 11), D(2026, 12, 11))),  # a full stop after it ends the sentence
    ("on 20.12", (D(2026, 12, 20), D(2026, 12, 20))),  # upcoming
    # a number that looks like one may be read as a date: it only nudges the notes of that day
    ("price 12.05 EUR", (D(2026, 5, 12), D(2026, 5, 12))),
    ("Ubuntu 22.04", (D(2026, 4, 22), D(2026, 4, 22))),
    ("встреча в 10.05", (D(2026, 5, 10), D(2026, 5, 10))),
    # explicit with a year
    ("December 11, 2025", (D(2025, 12, 11), D(2025, 12, 11))),
    ("11 декабря 2025 года", (D(2025, 12, 11), D(2025, 12, 11))),
    ("11.12.2025", (D(2025, 12, 11), D(2025, 12, 11))),
    # a year after the month, then any word (typed by hand)
    ("what did I write on 11 December 2025 about the move", (D(2025, 12, 11), D(2025, 12, 11))),
    ("what did I write on December 11, 2025 about the move", (D(2025, 12, 11), D(2025, 12, 11))),
    ("December 11, 2025 notes", (D(2025, 12, 11), D(2025, 12, 11))),
    ("что я писал 11 декабря 2025 про работу", (D(2025, 12, 11), D(2025, 12, 11))),
    ("on 5 May 2025 we", (D(2025, 5, 5), D(2025, 5, 5))),
    ("on 11 December 2025 I wrote", (D(2025, 12, 11), D(2025, 12, 11))),
    ("2026-12-11", (D(2026, 12, 11), D(2026, 12, 11))),
    # numbers before a word are no span of days
    ("steps 1 and 2 may differ, as I wrote yesterday", (D(2026, 12, 12), D(2026, 12, 12))),
    ("1 to 5 marshmallows yesterday", (D(2026, 12, 12), D(2026, 12, 12))),
])
def test_a_date_phrase_resolves_to_its_range(query, expected):
    assert span(query, NOW) == expected


@pytest.mark.parametrize("query", [
    "what is the sourdough starter ratio",
    "upgrade to Python 3.12",         # a version, not 3 December
    "it took 1.5 hours",
    "quoth 0.19.2 release",
    "price 12.50 eur",                # month 50
    "31.02",                          # no such day
    "the march to the sea",           # a month name with no day
    "may I ask something",
    "decide on 5 marks",
    "неделя отдыха",                  # a week, but not "this" or "last" one
    # numbers that look like dates: versions, prices, times
    "version 2.10.12", "Next.js 14.2.25 CVE", "Ruby 3.3.10", "11.12.99", "5.3.25", "Ubuntu 22.04.1", "quoth 0.19.2 and 11.12.2150",
    "Python 3.12", "node 8.1 and 2.5",  # one-digit parts: versions, amounts
    "12.99 EUR", "15.13",  # no month 99 or 13
    # "may" the verb and "Jan" the name
    "maybe 3 may be enough", "may 5 people join?", "option 2 may be cheaper", "step 1 may fail",
    "the 2 may differ", "we may 3D print it", "ask Jan 3 questions",
    # a query naming two different dates names none
    "сегодня или вчера", "yesterday or on 3 May",
    "between December 1 and December 5", "yesterday and today", "yesterday and last week",
    "last week and this week", "2026-12-11 and 11 декабря 2025",
    "the day before 0001-01-01",  # no such year (and no shift grammar to overflow on it)
    # a year outside 1990..2100 makes the date no date, never this year's day and month
    "born 12 May 1985", "on 3 May 1500 people came", "Dec 11, 2150",
    # a span of days names no single date
    "from 1 to 5 December", "с 1 по 5 декабря", "1-5 December", "1–5 декабря", "December 1 to 5",
    "between 3 and 4 May", "from Dec. 1 to 5",
    # month first, the month repeated before the second day
    "from Dec 1 to Dec 5", "Dec 1 to Dec 5", "between Dec 1 and Dec 5", "from December 1 to December 5",
    "Dec. 1 - Dec. 5",
    "",
])
def test_no_date_phrase_resolves_to_none(query):
    assert span(query, NOW) is None


def test_the_same_date_named_twice_is_one_date():
    assert span("on December 11 or 2026-12-11", NOW) == (D(2026, 12, 11), D(2026, 12, 11))


def test_today_is_the_calendar_date_of_now_in_its_own_timezone():
    # 23:30 UTC on 12 December is already 13 December in Berlin.
    instant = datetime(2026, 12, 12, 23, 30, tzinfo=timezone.utc)
    assert span("yesterday", instant) == (D(2026, 12, 11), D(2026, 12, 11))
    assert span("yesterday", instant.astimezone(BERLIN)) == (D(2026, 12, 12), D(2026, 12, 12))


def test_week_and_month_edges():
    monday = datetime(2026, 12, 7, 8, 0, tzinfo=BERLIN)
    assert span("this week", monday) == (D(2026, 12, 7), D(2026, 12, 13))
    new_year = datetime(2027, 1, 2, 8, 0, tzinfo=BERLIN)
    assert span("last month", new_year) == (D(2026, 12, 1), D(2026, 12, 31))
    assert span("on December 11", new_year) == (D(2026, 12, 11), D(2026, 12, 11))
    assert span("on 2 January", new_year) == (D(2027, 1, 2), D(2027, 1, 2))
    assert span("on January 10", datetime(2026, 12, 28, tzinfo=BERLIN)) == (D(2027, 1, 10), D(2027, 1, 10))
    assert span("29 февраля", NOW) == (D(2024, 2, 29), D(2024, 2, 29))  # the latest that exists
    assert span("last week", new_year) == (D(2026, 12, 21), D(2026, 12, 27))
