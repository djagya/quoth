"""Date phrases in a query -> the inclusive date range recall puts first (`quoth.when`)."""
from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from quoth.when import span

BERLIN = ZoneInfo("Europe/Berlin")
# Sunday 13 December 2026, mid-morning in Berlin.
NOW = datetime(2026, 12, 13, 10, 0, tzinfo=BERLIN)
D = date


def days(query, now):
    """The (first, last) dates `span` finds, without its look-back flag."""
    found = span(query, now)
    return found[:2] if found else None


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
    ("11 December", (D(2026, 12, 11), D(2026, 12, 11))),
    ("on December 20", (D(2026, 12, 20), D(2026, 12, 20))),  # at most a month ahead: upcoming
    ("on January 20", (D(2026, 1, 20), D(2026, 1, 20))),     # further ahead: the past one
    ("встреча 14 декабря 07:00", (D(2026, 12, 14), D(2026, 12, 14))),  # "декабря 07" is no date
    ("on 3 May", (D(2026, 5, 3), D(2026, 5, 3))),
    ("May 3rd", (D(2026, 5, 3), D(2026, 5, 3))),
    ("what did I write on may 5", (D(2026, 5, 5), D(2026, 5, 5))),
    ("Dec 11", (D(2026, 12, 11), D(2026, 12, 11))),
    ("заплатил 5 мая 2000 рублей", (D(2026, 5, 5), D(2026, 5, 5))),   # 2000 is an amount, not the year
    ("on 5 May 2000 km we drove", (D(2026, 5, 5), D(2026, 5, 5))),
    ("заплатил 5 мая 2000 ₽", (D(2026, 5, 5), D(2026, 5, 5))),
    ("on 5 May 2000 rubles", (D(2026, 5, 5), D(2026, 5, 5))),
    ("5 мая 2000 тыс", (D(2026, 5, 5), D(2026, 5, 5))),
    ("11 декабря 2025 Европа", (D(2025, 12, 11), D(2025, 12, 11))),   # "Европа" is not the euro
    ("11 декабря 2025 рубеж", (D(2025, 12, 11), D(2025, 12, 11))),    # nor is "рубеж" the rouble
    ("on 5 May 2000 EUR", (D(2026, 5, 5), D(2026, 5, 5))),
    ("5 мая 2000 р. заплатил", (D(2026, 5, 5), D(2026, 5, 5))),
    ("5 мая 2025 года", (D(2025, 5, 5), D(2025, 5, 5))),
    ("on 11.12.2025.", (D(2025, 12, 11), D(2025, 12, 11))),
    ("что я писал 11 декабря", (D(2026, 12, 11), D(2026, 12, 11))),
    ("11-го декабря", (D(2026, 12, 11), D(2026, 12, 11))),
    ("3 мая", (D(2026, 5, 3), D(2026, 5, 3))),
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
])
def test_a_date_phrase_resolves_to_its_range(query, expected):
    assert days(query, NOW) == expected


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
    "how did I set up Ubuntu 22.04", "what changed in Ubuntu 24.04", "macOS 15.10 bug",
    "macOS 14.10 update broke wifi", "upgrade node 20.11", "paid 15.03 euro for the taxi", "price 12.05 EUR",
    "I paid 12.05 for lunch", "встреча в 10.05", "в 09.05 встреча", "в 12.10 созвон", "версия 12.10",
    "version 2.10.12", "Next.js 14.2.25 CVE", "Ruby 3.3.10", "11.12", "11.12.99", "5.3.25",
    # a bare day.month is never read, even after a preposition (it was, before r4: these accept less)
    "on 11.12", "на 11.12 была заметка", "on 22.04 Ubuntu", "price of 12.05 EUR", "cost of 15.03 euro",
    "за 12.10 евро",
    # "may" the verb and "Jan" the name
    "maybe 3 may be enough", "may 5 people join?", "option 2 may be cheaper", "step 1 may fail",
    "the 2 may differ", "we may 3D print it", "ask Jan 3 questions",
    # a query naming two different dates names none
    "сегодня или вчера", "yesterday or on 3 May",
    "between December 1 and December 5", "yesterday and today", "yesterday and last week",
    "last week and this week", "2026-12-11 and 11 декабря 2025",
    "the day before 0001-01-01",  # no such year (and no shift grammar to overflow on it)
    "",
])
def test_no_date_phrase_resolves_to_none(query):
    assert span(query, NOW) is None


def test_the_same_date_named_twice_is_one_date():
    assert days("on December 11 or 2026-12-11", NOW) == (D(2026, 12, 11), D(2026, 12, 11))


def test_today_is_the_calendar_date_of_now_in_its_own_timezone():
    # 23:30 UTC on 12 December is already 13 December in Berlin.
    instant = datetime(2026, 12, 12, 23, 30, tzinfo=timezone.utc)
    assert days("yesterday", instant) == (D(2026, 12, 11), D(2026, 12, 11))
    assert days("yesterday", instant.astimezone(BERLIN)) == (D(2026, 12, 12), D(2026, 12, 12))


def test_week_and_month_edges():
    monday = datetime(2026, 12, 7, 8, 0, tzinfo=BERLIN)
    assert days("this week", monday) == (D(2026, 12, 7), D(2026, 12, 13))
    new_year = datetime(2027, 1, 2, 8, 0, tzinfo=BERLIN)
    assert days("last month", new_year) == (D(2026, 12, 1), D(2026, 12, 31))
    assert days("on December 11", new_year) == (D(2026, 12, 11), D(2026, 12, 11))
    assert days("on 2 January", new_year) == (D(2027, 1, 2), D(2027, 1, 2))
    assert days("on January 10", datetime(2026, 12, 28, tzinfo=BERLIN)) == (D(2027, 1, 10), D(2027, 1, 10))
    assert days("29 февраля", NOW) == (D(2024, 2, 29), D(2024, 2, 29))  # the latest that exists
    assert days("last week", new_year) == (D(2026, 12, 21), D(2026, 12, 27))


@pytest.mark.parametrize("query, past", [
    # a look back at notes: past
    ("what did I write yesterday", True),
    ("вчера", True),
    ("the day before yesterday", True),
    ("позавчера", True),
    ("what happened last week", True),
    ("на прошлой неделе", True),
    ("spending last month", True),
    ("в прошлом месяце", True),
    ("on December 11", True),
    ("11 декабря", True),
    ("2025-01-02", True),
    ("on December 13", True),          # an explicit date that is today
    # plans and the present: only ranked first
    ("what should I train today", False),
    ("сегодня", False),
    ("what happened this week", False),
    ("на этой неделе", False),
    ("plans this month", False),
    ("on December 20", False),         # upcoming
    ("14 декабря", False),
])
def test_only_a_look_back_is_past(query, past):
    assert span(query, NOW)[2] is past
