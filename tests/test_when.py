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


@pytest.mark.parametrize("query, expected", [
    # relative, English
    ("what did I write yesterday", (D(2026, 12, 12), D(2026, 12, 12))),
    ("What did I write today?", (D(2026, 12, 13), D(2026, 12, 13))),
    ("my notes from this morning", (D(2026, 12, 13), D(2026, 12, 13))),
    ("the day before yesterday", (D(2026, 12, 11), D(2026, 12, 11))),
    ("what happened this week", (D(2026, 12, 7), D(2026, 12, 13))),
    ("what happened last week", (D(2026, 11, 30), D(2026, 12, 6))),
    ("plans this month", (D(2026, 12, 1), D(2026, 12, 31))),
    ("spending last month", (D(2026, 11, 1), D(2026, 11, 30))),
    # relative, Russian (any case, ё/е)
    ("что я писал вчера", (D(2026, 12, 12), D(2026, 12, 12))),
    ("Вчерашние заметки", (D(2026, 12, 12), D(2026, 12, 12))),
    ("сегодня утром", (D(2026, 12, 13), D(2026, 12, 13))),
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
    ("11.12", (D(2026, 12, 11), D(2026, 12, 11))),
    ("что я писал 11 декабря", (D(2026, 12, 11), D(2026, 12, 11))),
    ("11-го декабря", (D(2026, 12, 11), D(2026, 12, 11))),
    ("3 мая", (D(2026, 5, 3), D(2026, 5, 3))),
    # explicit with a year
    ("December 11, 2025", (D(2025, 12, 11), D(2025, 12, 11))),
    ("11 декабря 2025 года", (D(2025, 12, 11), D(2025, 12, 11))),
    ("11.12.2025", (D(2025, 12, 11), D(2025, 12, 11))),
    ("5.3.25", (D(2025, 3, 5), D(2025, 3, 5))),
    ("2026-12-11", (D(2026, 12, 11), D(2026, 12, 11))),
    # one day off an explicit date
    ("morning pages the day before December 11", (D(2026, 12, 10), D(2026, 12, 10))),
    ("the day after 11.12", (D(2026, 12, 12), D(2026, 12, 12))),
    ("накануне 11 декабря", (D(2026, 12, 10), D(2026, 12, 10))),
    ("за день до 11.12", (D(2026, 12, 10), D(2026, 12, 10))),
    ("на следующий день после 11 декабря", (D(2026, 12, 12), D(2026, 12, 12))),
    # several phrases: the range spanning them all
    ("between December 1 and December 5", (D(2026, 12, 1), D(2026, 12, 5))),
    ("yesterday and today", (D(2026, 12, 12), D(2026, 12, 13))),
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
    "",
])
def test_no_date_phrase_resolves_to_none(query):
    assert span(query, NOW) is None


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
