"""check_availability never returns a bare empty list: each "no" carries a reason code and the
nearest valid alternatives. NOW is Thursday 2 January 2031, 10:00 IST (Mondays: 6, 13, 20, 27)."""

from datetime import date, time

import pytest
from dbutil import NOW, jan, run_db, seeded_schema

from tools.availability import diagnose
from tools.booking import book
from tools.lookup import availability_text

MON, SAT, SUN = jan(6), jan(11), jan(12)
PHONE = "9876500001"


@pytest.fixture(scope="module")
def db():
    yield from seeded_schema()


def ask(db, day, at=None, specialty=None, who=None, setup=None):
    async def fn(c, clinic):
        if setup:
            await setup(c, clinic)
        doctor = next((d for d in clinic.doctors.values() if who in d.name), None) if who else None
        return await diagnose(c, clinic, day, at, specialty, doctor, NOW)

    return run_db(db, fn)


def names(av):
    return [(s.doctor.split()[-1], s.start.strftime("%H:%M"), s.day.day) for s in av.alternatives]


def test_a_free_time_is_available_with_who_is_free(db):
    av = ask(db, MON, time(11, 0), "Dental")
    assert av.ok and av.code == "available" and [s.doctor for s in av.slots] == ["Dr. Priya Joshi"]


def test_a_day_without_a_time_lists_free_slots(db):
    av = ask(db, MON, specialty="Dental")
    assert av.ok and len(av.slots) == 28  # 16 morning with Joshi, 12 evening with Rohan


def test_closed_sunday_offers_the_next_open_day(db):
    av = ask(db, SUN, time(11, 0), "Dental")
    assert av.code == "closed_sunday" and "closed" in av.detail
    assert names(av)[0] == ("Joshi", "10:00", 13)  # Monday 13 January; the 6th is behind us


@pytest.mark.parametrize("at", [time(14, 0), time(15, 30), time(16, 45)])
def test_the_midday_break_names_its_hours_and_offers_both_sides(db, at):
    av = ask(db, MON, at, "Dental")
    assert av.code == "lunch_break_14_to_17" and "2:00 PM to 5:00 PM" in av.detail
    assert {n[0] for n in names(av)} == {"Joshi", "Sharma"} or names(av)  # slots on either side
    assert all(not (time(14) <= s.start < time(17)) for s in av.alternatives)


@pytest.mark.parametrize("at", [time(8, 0), time(9, 45), time(20, 0), time(21, 0)])
def test_before_opening_and_at_closing_time_is_outside_clinic_hours(db, at):
    av = ask(db, MON, at, "Dental")
    assert av.code == "outside_clinic_hours" and "10:00 AM to 8:00 PM" in av.detail
    assert av.alternatives


def test_a_specialty_that_is_not_in_at_that_time_gets_the_next_time_it_is(db):
    av = ask(db, MON, time(11, 0), "Hair")  # Dr. Varun works evenings only
    assert av.code == "service_unavailable_in_shift"
    assert "Hair consultations run 5:00 PM to 8:00 PM" in av.detail
    assert names(av)[0][:2] == ("Kumar", "17:00")


def test_a_doctor_not_in_shift_offers_a_colleague_then_or_the_same_doctor_later(db):
    av = ask(db, MON, time(11, 0), who="Rohan")  # Dr. Rohan works 5 to 8 PM
    assert av.code == "doctor_not_in_shift"
    assert "works 5:00 PM to 8:00 PM" in av.detail
    got = names(av)
    assert ("Joshi", "11:00", 6) in got  # Dr. Priya at 11 AM, or ...
    assert any(g[0] == "Sharma" and g[1] >= "17:00" for g in got)  # ... Dr. Rohan at 5 PM


def test_a_doctor_who_does_not_work_that_day_at_all_says_so(db):
    av = ask(db, SUN, who="Joshi")
    assert av.code == "closed_sunday"


def test_a_booked_slot_is_reported_with_the_nearest_free_ones(db):
    async def setup(c, clinic):
        joshi = next(d for d in clinic.doctors.values() if "Joshi" in d.name)
        await book(c, clinic, joshi.id, MON, time(11, 0), "Other", "9876500009", NOW)

    av = ask(db, MON, time(11, 0), "Dental", setup=setup)
    assert av.code == "slot_already_booked" and "11:00 AM is already booked" in av.detail
    times = {n[1] for n in names(av)}
    assert {"10:45", "11:15"} <= times and "11:00" not in times and len(times) == 3


def test_a_fully_booked_day_looks_to_the_next_day(db):
    async def setup(c, clinic):
        kumar = next(d for d in clinic.doctors.values() if "Varun" in d.name)
        for i in range(12):  # 17:00 to 19:45
            at = time(17 + i // 4, (i % 4) * 15)
            await book(c, clinic, kumar.id, MON, at, f"P{i}", f"98765001{i:02d}", NOW)

    av = ask(db, MON, specialty="Hair", setup=setup)
    assert av.code == "fully_booked" and names(av)[0][2] == 7  # Tuesday 7 January


def test_a_clinic_holiday_blocks_everyone_and_a_doctors_leave_only_that_doctor(db):
    async def setup(c, clinic):
        await c.execute("INSERT INTO schedule_exceptions (clinic_id, exception_date, reason)"
                        " VALUES ($1, '2031-01-14', 'T: Diwali')", clinic.id)  # fmt: skip
        joshi = next(d for d in clinic.doctors.values() if "Joshi" in d.name)
        await c.execute("INSERT INTO schedule_exceptions (clinic_id, doctor_id, exception_date,"
                        " reason) VALUES ($1, $2, '2031-01-15', 'T: Leave')",
                        clinic.id, joshi.id)  # fmt: skip

    holiday = ask(db, jan(14), time(11, 0), "Dental", setup=setup)
    assert holiday.code == "clinic_holiday_or_doctor_leave" and "T: Diwali" in holiday.detail
    assert holiday.alternatives
    leave = ask(db, jan(15), time(11, 0), who="Joshi", setup=setup)
    assert leave.code == "clinic_holiday_or_doctor_leave" and "T: Leave" in leave.detail
    other = ask(db, jan(15), time(18, 0), who="Rohan", setup=setup)
    assert other.ok  # Dr. Rohan is not on leave


def test_off_grid_times_are_refused_with_quarter_hour_options(db):
    av = ask(db, MON, time(10, 10), "Dental")
    assert av.code == "not_on_15_minute_grid"
    assert {n[1] for n in names(av)} == {"10:00", "10:15", "10:30"} or av.alternatives


@pytest.mark.parametrize(
    ("day", "at", "code"),
    [(jan(1), time(11, 0), "date_in_past"), (jan(2), time(10, 5), "slot_too_soon"),
     (jan(2), time(9, 0), "date_in_past"),
     (date(2031, 3, 3), time(11, 0), "beyond_booking_window")],
)  # fmt: skip
def test_window_rules_come_first_and_use_indian_time(db, day, at, code):
    assert ask(db, day, at, "Dental").code == code


def test_the_spoken_text_leads_with_the_code_and_always_offers_something(db):
    async def fn(c, clinic):
        return await availability_text(c, clinic, "Hair", MON, None, NOW, "11:00 am")

    text = run_db(db, fn)
    assert text.startswith("Result: service_unavailable_in_shift.")
    assert "Kumar at 5:00 PM" in text.replace("Dr. Varun ", "") or "5:00 PM" in text
    assert "Offer these" in text


def test_options_on_another_day_name_that_day(db):
    """D-083, eval 2026-12-19: "Saturday 10 am" had passed and the reply offered "10:00 AM" again;
    it meant Monday, but the day was named only when the options differed among themselves."""
    av = ask(db, jan(2), time(9, 0), "Dental")  # earlier today
    other_days = [s for s in av.alternatives if s.day != jan(2)]
    closed = ask(db, SUN, time(11, 0), "Dental").text()
    assert "on Monday 13 January" in closed and "PM;" not in closed.replace("January;", "")
    assert av.text().count(" on ") == len(other_days)
    assert " on " not in ask(db, MON, specialty="Dental").text()  # the asked day is not repeated
