"""Clinic loading, name matching and spoken-text lookups (Turn 5a-i). No LLM, real database."""

import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest
from dbutil import seeded_schema, tx

from tools.booking import book
from tools.lookup import (
    appointments_text,
    availability_text,
    load_clinic,
    parse_day,
    resolve,
    say_date,
    say_time,
)

IST = timezone(timedelta(hours=5, minutes=30))
MONDAY, SUNDAY, SATURDAY = date(2031, 1, 6), date(2031, 1, 5), date(2031, 1, 4)
SHARMA, CONSULT = "Dr. Anita Sharma", "General Consultation"


@pytest.fixture(scope="module")
def db():
    yield from seeded_schema()


def run(db, fn):
    """Run fn(connection, clinic) inside the test schema."""

    async def go():
        async with tx(db["schema"]) as c:
            return await fn(c, await load_clinic(c))

    return asyncio.run(go())


async def clinic_only(c, clinic):
    return clinic


def test_clinic_is_loaded_from_rows(db):
    clinic = run(db, clinic_only)
    assert clinic.name == "Sunrise Diagnostic Centre" and clinic.timezone == "Asia/Kolkata"
    assert clinic.services["Blood Test"][1] == 15
    assert clinic.doctors[SHARMA][1] == "General Physician"


@pytest.mark.parametrize(
    ("said", "expected"),
    [("blood test", "Blood Test"), ("BLOOD", "Blood Test"), ("sharma", SHARMA), ("ecg", "ECG")],
)
def test_resolve_matches_loosely(said, expected):
    options = {"Blood Test": 1, "ECG": 2, "General Consultation": 3, SHARMA: 4, "Dr. Rohan": 5}
    assert resolve(options, said, "thing") == expected


@pytest.mark.parametrize("said", ["", "x-ray", "dr."])  # empty, no match, matches two
def test_resolve_refuses_to_guess(said):
    options = {"Dr. Anita": 1, "Dr. Rohan": 2, "ECG": 3}
    with pytest.raises(ValueError, match="Valid things: Dr. Anita, Dr. Rohan, ECG"):
        resolve(options, said, "thing")


TODAY = date(2026, 11, 29)  # a Sunday


@pytest.mark.parametrize(
    ("said", "expected"),
    [
        ("monday", date(2026, 11, 30)), ("Monday", date(2026, 11, 30)),
        ("on monday", date(2026, 11, 30)), ("next monday", date(2026, 11, 30)),
        ("mon", date(2026, 11, 30)), ("sunday", date(2026, 11, 29)),  # today counts
        ("friday", date(2026, 12, 4)),
        ("today", date(2026, 11, 29)), ("tomorrow", date(2026, 11, 30)),
        ("day after tomorrow", date(2026, 12, 1)),
        ("the 15th", date(2026, 12, 15)),  # 15th already passed this month: next month
        ("30", date(2026, 11, 30)), ("29th", date(2026, 11, 29)),
        ("31st", date(2026, 12, 31)),  # November has no 31st
        ("15 december", date(2026, 12, 15)), ("dec 15th", date(2026, 12, 15)),
        ("5 January", date(2027, 1, 5)), ("28 november", date(2027, 11, 28)),  # passed: next year
        ("2026-12-15", date(2026, 12, 15)), (" 2031-01-06 ", date(2031, 1, 6)),
    ],
)  # fmt: skip
def test_days_are_understood_the_way_callers_say_them(said, expected):
    assert parse_day(said, TODAY) == expected


@pytest.mark.parametrize("said", ["", "sometime", "monday tuesday", "32", "0", "31 february"])
def test_unclear_days_ask_the_caller_which_day_not_for_a_format(said):
    with pytest.raises(ValueError, match="Ask which day, e.g. Monday, tomorrow or the 15th"):
        parse_day(said, TODAY)


def test_dates_and_times_are_spoken_naturally():
    assert say_date(MONDAY) == "Monday 6 January"
    spoken = [say_time(datetime(2031, 1, 6, h, m)) for h, m in [(0, 5), (9, 0), (12, 30), (18, 45)]]
    assert spoken == ["12:05 AM", "9:00 AM", "12:30 PM", "6:45 PM"]


def test_availability_offers_a_few_spread_out_times(db):
    text = run(db, lambda c, k: availability_text(c, k, "blood", MONDAY))
    assert text.startswith("Free Blood Test times on Monday 6 January, for example:")
    assert text.count(" at ") <= 5 and "8:00 AM" in text  # Sharma opens at 8
    assert "Dr. Priya Nair" in text  # evening shift also offers blood tests


def test_availability_can_be_limited_to_one_doctor(db):
    text = run(db, lambda c, k: availability_text(c, k, CONSULT, MONDAY, "mehta"))
    assert "Dr. Rohan Mehta" in text and "Sharma" not in text and "Nair" not in text


def test_a_doctor_off_that_day_comes_with_the_others_free_that_day(db):
    text = run(db, lambda c, k: availability_text(c, k, "blood test", SATURDAY, "nair"))
    assert text.startswith("Dr. Priya Nair has no free Blood Test times on Saturday 4 January.")
    assert "Other doctors are free that day, for example: Dr. Anita Sharma at 8:00 AM" in text
    assert "The next day with free times is Monday 6 January" in text  # Nair: no Sundays


def test_availability_when_nothing_is_free_or_input_is_unusable(db):
    closed = run(db, lambda c, k: availability_text(c, k, CONSULT, SUNDAY))
    assert closed.startswith("No free General Consultation times on Sunday 5 January.")
    assert "do not ask for a time on Sunday 5 January" in closed
    assert "The next day with free times is Monday 6 January" in closed  # Sunday is closed
    with pytest.raises(ValueError, match="Valid services"):
        run(db, lambda c, k: availability_text(c, k, "massage", MONDAY))
    now = datetime(2031, 1, 10, tzinfo=IST)
    with pytest.raises(ValueError, match="already passed"):
        run(db, lambda c, k: availability_text(c, k, CONSULT, MONDAY, now=now))


def test_appointments_text_shows_only_this_phones_bookings(db):
    start = datetime(2031, 1, 13, 9, 0, tzinfo=IST)

    async def go(c, k):
        svc, doc = k.services[CONSULT][0], k.doctors[SHARMA][0]
        r = await book(c, svc, doc, start, "Asha", "9876543210")
        mine = await appointments_text(c, k, "98765 43210", date(2031, 1, 13))
        other = await appointments_text(c, k, "9123456780", date(2031, 1, 13))
        return r.appointment_id, mine, other

    appt_id, mine, other = run(db, go)
    assert mine == f"{CONSULT} with {SHARMA} at 9:00 AM (id {appt_id})"
    assert other == "No booked appointments found for that number on Monday 13 January."


def named(db, at_time, doctor="nair"):
    return run(
        db, lambda c, k: availability_text(c, k, "blood test", MONDAY, doctor, at_time=at_time)
    )


def test_a_named_time_gets_a_yes_or_no_not_just_samples(db):
    assert named(db, "5:30 pm") == (
        "Yes, Blood Test at 5:30 PM on Monday 6 January is free with Dr. Priya Nair."
    )
    # 5:32 is off the 5-minute grid, so it can never be booked: say so and offer real times
    off = named(db, "5:32 pm")
    assert off.startswith("Blood Test at 5:32 PM on Monday 6 January is not free. Nearest free")
    assert off.count(" at ") == 4 and "Dr. Priya Nair at 5:30 PM" in off


def test_a_named_time_nobody_works_is_not_free_with_the_closest_alternatives(db):
    text = run(db, lambda c, k: availability_text(c, k, "blood test", MONDAY, at_time="3 am"))
    assert "is not free" in text and "Dr. Anita Sharma at 8:00 AM" in text
    with pytest.raises(ValueError, match="could not understand that time"):
        run(db, lambda c, k: availability_text(c, k, "blood test", MONDAY, at_time="banana"))


def test_the_clinic_knows_which_doctors_offer_which_service(db):
    clinic = run(db, clinic_only)
    assert clinic.offers["Ultrasound"] == ("Dr. Rohan Mehta",)
    assert set(clinic.offers["General Consultation"]) == {
        "Dr. Anita Sharma", "Dr. Rohan Mehta", "Dr. Priya Nair"
    }


def test_working_hours_are_put_in_words():
    from datetime import time

    from tools.lookup import weekly_hours

    rows = [{"doctor": "Dr. A", "weekday": d, "start_time": time(8), "end_time": time(11)}
            for d in range(6)] + [
           {"doctor": "Dr. B", "weekday": d, "start_time": time(16), "end_time": time(19, 30)}
            for d in (0, 2)]  # fmt: skip
    assert weekly_hours(rows) == {
        "Dr. A": "Monday to Saturday, 8:00 AM to 11:00 AM",
        "Dr. B": "Monday, Wednesday, 4:00 PM to 7:30 PM",
    }
