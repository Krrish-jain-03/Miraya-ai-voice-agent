"""Seeded closures and the calendar-dependent day pickers of the tests and the evaluation runner."""

from datetime import date

import pytest

from db.seed import closed_dates
from evals.run import calendar_tokens
from tools.lookup import parse_day

FRIDAY = date(2026, 12, 18)  # next working days: Mon 21 .. Thu 24; next Saturday: 19


def clinic(*exceptions):
    return {"clinics": [{"name": "T", "exceptions": list(exceptions)}]}


def test_closed_dates_holds_clinic_closures_and_doctor_leave():
    data = clinic({"doctor": None, "date": "2026-12-21", "reason": "T: Closed"},
                  {"doctor": "Dr. A", "date": "2026-12-22", "reason": "T: Leave"})  # fmt: skip
    assert closed_dates(data) == {date(2026, 12, 21), date(2026, 12, 22)}
    assert closed_dates(clinic()) == frozenset()


def test_calendar_tokens_names_the_next_working_days_and_saturday():
    tokens = calendar_tokens(FRIDAY, frozenset())
    assert [tokens[f"{{WD{i}}}"] for i in range(1, 5)] == [
        "monday", "tuesday", "wednesday", "thursday"]  # fmt: skip
    assert tokens["{SAT}"] == "saturday"


@pytest.mark.parametrize("closed", [date(2026, 12, 23), date(2026, 12, 19)])
def test_a_closed_scenario_day_stops_the_run_instead_of_failing_scenarios(closed):
    with pytest.raises(ValueError, match=str(closed)):
        calendar_tokens(FRIDAY, frozenset({closed}))


def test_a_closure_outside_the_scenario_days_is_harmless():
    assert calendar_tokens(FRIDAY, frozenset({date(2026, 12, 25)}))["{WD4}"] == "thursday"


def test_on_a_saturday_the_scenarios_ask_for_next_saturday_by_date():
    """D-083: "saturday" said on Saturday 2026-12-19 meant that day, already over at 4 pm."""
    for today in (date(2026, 12, 19), date(2026, 12, 18)):  # a Saturday, and the Friday before
        day = parse_day(calendar_tokens(today, frozenset())["{SAT}"], today)
        assert day.weekday() == 5 and day > today
