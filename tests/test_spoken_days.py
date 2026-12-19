"""Days as callers say them resolve to the right date (D-067). No database.

Today is fixed: Wednesday 9 December 2026. Two cloud calls on 2026-12-09 hit "I could not
understand that day"; the prompt passes the caller's day words through as said, so a part of the
day ("tomorrow evening") or an ordinal word ("the tenth") must not break the parse.
"""

from datetime import date, timedelta

import pytest

from tools.lookup import DAY_HELP, parse_day, say_date

TODAY = date(2026, 12, 9)  # a Wednesday


def dec(d: int) -> date:
    return date(2026, 12, d)


CASES = [
    # already understood: must stay the same
    ("today", dec(9)),
    ("tomorrow", dec(10)),
    ("day after tomorrow", dec(11)),
    ("the day after tomorrow", dec(11)),
    ("friday", dec(11)),
    ("this friday", dec(11)),
    ("coming friday", dec(11)),
    ("next friday", dec(11)),  # kept: the read-back says the full date, so a wrong guess is fixed
    ("wednesday", dec(9)),  # today counts if it is that weekday
    ("the 10th", dec(10)),
    ("10th december", dec(10)),
    ("december 10th", dec(10)),
    ("10th of december", dec(10)),
    ("dec 12", dec(12)),
    ("the 1st", date(2027, 1, 1)),
    ("2026-12-15", dec(15)),
    # a part of the day: the time is its own argument
    ("tomorrow evening", dec(10)),
    ("tomorrow morning", dec(10)),
    ("tomorrow afternoon", dec(10)),
    ("friday evening", dec(11)),
    ("on saturday morning", dec(12)),
    ("tonight", dec(9)),
    ("today evening", dec(9)),
    # ordinal words
    ("the tenth", dec(10)),
    ("tenth", dec(10)),
    ("the tenth of december", dec(10)),
    ("twelfth december", dec(12)),
    ("the twenty first", dec(21)),
    ("twenty-first december", dec(21)),
    ("the thirtieth", dec(30)),
    ("the thirty first", dec(31)),
    ("the second of january", date(2027, 1, 2)),
    # this week / next week
    ("monday next week", dec(14)),
    ("friday next week", dec(18)),
    ("next week friday", dec(18)),
    ("thursday this week", dec(10)),
    ("upcoming tuesday", dec(15)),
]
ASK_AGAIN = ["next week", "this week", "weekend", "15/12", "in two days", "someday", "week"]


@pytest.mark.parametrize(("said", "expected"), CASES)
def test_a_day_as_callers_say_it(said, expected):
    assert parse_day(said, TODAY) == expected


@pytest.mark.parametrize("said", ASK_AGAIN)
def test_a_phrase_that_names_no_single_day_is_asked_again(said):
    with pytest.raises(ValueError, match=DAY_HELP.split(".")[0]):
        parse_day(said, TODAY)


WITH_DATE = ["Monday 21 December", "monday the 21st", "Monday, December 21st", "monday 21"]


@pytest.mark.parametrize("said", WITH_DATE)
def test_a_weekday_with_its_date_is_understood(said):
    """D-083: our own "Monday 21 December", passed back by the model, was "not understood"."""
    assert parse_day(said, TODAY) == dec(21)


def test_a_weekday_that_does_not_match_its_date_is_asked_not_guessed():
    with pytest.raises(ValueError, match="Monday 21 December is not a Friday. Ask the caller"):
        parse_day("friday the 21st", TODAY)


def test_every_day_the_agent_says_can_be_passed_back():
    for i in range(30):
        day = TODAY + timedelta(i)
        assert parse_day(say_date(day), TODAY) == day
