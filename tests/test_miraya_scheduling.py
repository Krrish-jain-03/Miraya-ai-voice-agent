"""Miraya scheduling spec as one checklist, against a real PostgreSQL schema (TEXT[], INTERVAL,
CHECKs, named partial unique indexes, the shift trigger). No mocks.

Time is injected: NOW is Thursday 2 January 2031, 10:00 IST, passed as `now` to every tool.
January 2031: Mondays 6, 13, 20, 27; Sundays 5, 12, 19, 26; the 30-day window ends on 1 Feb.
"""

import asyncio
from datetime import UTC, date, datetime, time, timedelta

import asyncpg
import pytest
from dbutil import NOW, FakePool, jan, run_db, seeded_schema

from tools.availability import diagnose
from tools.booking import book, reschedule
from tools.lookup import route_condition

MON, SUN = jan(6), jan(12)
ASHA, BALA = "98765 43210", "9876500002"


@pytest.fixture(scope="module")
def db():
    yield from seeded_schema()


def doc(clinic, name):
    return next(d for d in clinic.doctors.values() if name in d.name)


async def make(c, clinic, who="Joshi", day=MON, at=time(11, 0), name="Asha Rao", phone=ASHA,
               now=NOW):  # fmt: skip
    return await book(c, clinic, doc(clinic, who).id, day, at, name, phone, now)


def ask(db, day, at=None, specialty=None, who=None, setup=None, now=NOW):
    async def fn(c, clinic):
        if setup:
            await setup(c, clinic)
        d = doc(clinic, who) if who else None
        return await diagnose(c, clinic, day, at, specialty, d, now)

    return run_db(db, fn)


def offers(av):
    """Alternatives as (doctor surname, "HH:MM", day of month)."""
    return [(s.doctor.split()[-1], s.start.strftime("%H:%M"), s.day.day) for s in av.alternatives]


# ---------- slot grid and boundaries ----------


@pytest.mark.parametrize(("who", "at"), [("Joshi", time(13, 45)), ("Rohan", time(19, 45))])
def test_the_last_slot_of_each_shift_books(db, who, at):
    r = run_db(db, lambda c, clinic: make(c, clinic, who, MON, at))
    assert r.status == "booked" and r.booking_code.startswith("MRC-")


@pytest.mark.parametrize(
    ("who", "at"), [("Joshi", time(14, 0)), ("Rohan", time(20, 0)), ("Joshi", time(10, 7))]
)
def test_shift_end_and_off_grid_times_are_refused_by_the_tool(db, who, at):
    async def fn(c, clinic):
        r = await make(c, clinic, who, MON, at)
        return r, await c.fetchval("SELECT count(*) FROM appointments")

    r, rows = run_db(db, fn)
    assert r.status in ("unavailable", "invalid") and rows == 0


@pytest.mark.parametrize(
    ("who", "start", "end"),
    [("Joshi", time(14, 0), time(14, 15)), ("Rohan", time(20, 0), time(20, 15)),
     ("Joshi", time(10, 7), time(10, 22))],
)  # fmt: skip
def test_the_database_itself_refuses_them_even_with_raw_sql(db, who, start, end):
    """Bypasses every tool: the trigger and the grid CHECK are the last line of defence."""

    async def fn(c, clinic):
        pid = await c.fetchval("INSERT INTO patients (phone, name) VALUES ('+919876500009', 'Raw')"
                               " RETURNING id")  # fmt: skip
        with pytest.raises((asyncpg.CheckViolationError, asyncpg.RaiseError)):
            async with c.transaction():
                await c.execute(
                    "INSERT INTO appointments (booking_code, doctor_id, patient_id,"
                    " appointment_date, slot_start, slot_end, idempotency_key, quoted_fee_inr)"
                    " VALUES ('MRC-0001', $1, $2, $3, $4, $5, 'raw', 500)",
                    doc(clinic, who).id, pid, MON, start, end,
                )  # fmt: skip

    run_db(db, fn)


# ---------- reason codes and nearest alternatives ----------


def test_sunday_is_closed_and_monday_is_offered(db):
    av = ask(db, SUN, time(11, 0), "Dental")
    assert av.code == "closed_sunday" and offers(av)[0] == ("Joshi", "10:00", 13)


def test_3pm_is_the_lunch_break_and_5pm_is_offered(db):
    av = ask(db, MON, time(15, 0), "Dental")
    assert av.code == "lunch_break_14_to_17" and ("Sharma", "17:00", 6) in offers(av)


def test_hair_at_11_is_outside_the_shift_and_varun_at_5pm_is_offered(db):
    av = ask(db, MON, time(11, 0), "Hair")
    assert av.code == "service_unavailable_in_shift" and ("Kumar", "17:00", 6) in offers(av)


def test_skin_at_1030_is_outside_the_shift_and_ananya_at_noon_is_offered(db):
    av = ask(db, MON, time(10, 30), "Skin")
    assert av.code == "service_unavailable_in_shift" and ("Singh", "12:00", 6) in offers(av)


def test_rohan_at_11_is_not_in_shift_and_priya_at_11_and_rohan_at_5pm_are_offered(db):
    av = ask(db, MON, time(11, 0), "Dental", who="Rohan")
    assert av.code == "doctor_not_in_shift"
    assert ("Joshi", "11:00", 6) in offers(av) and ("Sharma", "17:00", 6) in offers(av)


def test_doctor_leave_and_clinic_holiday_both_use_one_code(db):
    async def setup(c, clinic):
        await c.execute("INSERT INTO schedule_exceptions (clinic_id, doctor_id, exception_date,"
                        " reason) VALUES ($1, $2, '2031-01-14', 'T: Leave')",
                        clinic.id, doc(clinic, "Joshi").id)  # fmt: skip
        await c.execute("INSERT INTO schedule_exceptions (clinic_id, exception_date, reason)"
                        " VALUES ($1, '2031-01-15', 'T: Holiday')", clinic.id)  # fmt: skip

    leave = ask(db, jan(14), time(11, 0), who="Joshi", setup=setup)
    holiday = ask(db, jan(15), time(11, 0), "Dental", setup=setup)
    assert leave.code == holiday.code == "clinic_holiday_or_doctor_leave"
    assert leave.alternatives and holiday.alternatives


# ---------- IST clock and the 30-day horizon ----------


@pytest.mark.parametrize(
    ("day", "at", "code"),
    [(jan(2), time(9, 0), "date_in_past"), (jan(2), time(10, 10), "slot_too_soon"),
     (jan(2) + timedelta(days=31), time(11, 0), "beyond_booking_window")],
)  # fmt: skip
def test_past_too_soon_and_beyond_horizon_slots_are_refused(db, day, at, code):
    assert ask(db, day, at, "Dental").code == code
    r = run_db(db, lambda c, clinic: make(c, clinic, "Joshi", day, at))
    assert r.status == "unavailable" and r.reason == code


def test_the_clock_is_read_in_india_not_utc(db):
    """18:30 UTC on 2 Jan is already 00:00 on 3 Jan in Kolkata, so 2 Jan is the past."""
    late = datetime(2031, 1, 2, 18, 30, tzinfo=UTC)
    assert ask(db, jan(2), time(11, 0), "Dental", now=late).code == "date_in_past"
    assert ask(db, jan(3), time(11, 0), "Dental", now=late).code in ("slot_too_soon", "available")


# ---------- idempotency, double-booking, concurrency ----------


def test_a_duplicate_idempotency_key_returns_the_first_booking_code(db):
    async def fn(c, clinic):
        a, b = await make(c, clinic), await make(c, clinic)
        return a, b, await c.fetchval("SELECT count(*) FROM appointments")

    a, b, rows = run_db(db, fn)
    assert a.status == b.status == "booked" and a.booking_code == b.booking_code
    assert b.replayed and rows == 1


def test_two_patients_racing_for_one_slot_get_one_booking_and_a_clean_refusal(db):
    async def one(clinic, name, phone):
        pool = FakePool(db["schema"])
        try:
            async with pool.acquire() as c:
                return await make(c, clinic, name=name, phone=phone)
        finally:
            await pool.close()

    async def fn(c, clinic):
        got = await asyncio.gather(one(clinic, "Asha", ASHA), one(clinic, "Bala", BALA))
        return got, await c.fetchval("SELECT count(*) FROM appointments")

    (r1, r2), rows = run_db(db, fn)
    assert rows == 1 and sorted([r1.status, r2.status]) == ["booked", "unavailable"]
    loser = r1 if r1.status == "unavailable" else r2
    assert loser.reason == "slot_already_booked" and loser.alternatives


def test_the_named_indexes_are_what_block_double_booking(db):
    async def fn(c, clinic):
        names = {r["indexname"] for r in await c.fetch(
            "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()"
            " AND tablename = 'appointments'")}  # fmt: skip
        defs = await c.fetchval("SELECT indexdef FROM pg_indexes WHERE indexname ="
                                " 'uq_appointments_doctor_slot'")  # fmt: skip
        return names, defs

    names, defs = run_db(db, fn)
    assert {"uq_appointments_doctor_slot", "uq_appointments_patient_slot"} <= names
    assert "UNIQUE" in defs and "'booked'" in defs  # partial: only booked rows hold a slot


def test_the_same_patient_cannot_hold_priya_and_ananya_at_1230(db):
    async def fn(c, clinic):
        first = await make(c, clinic, "Joshi", MON, time(12, 30))
        second = await make(c, clinic, "Singh", MON, time(12, 30))
        return first, second, await c.fetchval("SELECT count(*) FROM appointments")

    first, second, rows = run_db(db, fn)
    assert first.status == "booked" and rows == 1
    assert second.status == "unavailable" and second.reason == "patient_double_booked"


# ---------- atomic reschedule ----------


def test_moving_into_a_booked_slot_fails_and_the_original_stays_booked(db):
    async def fn(c, clinic):
        mine = await make(c, clinic, "Joshi", MON, time(11, 0))
        await make(c, clinic, "Joshi", MON, time(12, 0), name="Bala", phone=BALA)
        moved = await reschedule(c, clinic, mine.booking_code, ASHA, MON, time(12, 0), None, NOW)
        row = await c.fetchrow("SELECT status, slot_start FROM appointments WHERE id = $1",
                               mine.appointment_id)  # fmt: skip
        return moved, row, await c.fetchval("SELECT count(*) FROM appointments")

    moved, row, rows = run_db(db, fn)
    assert moved.status == "unavailable" and moved.reason == "slot_already_booked"
    assert row["status"] == "booked" and row["slot_start"] == time(11, 0) and rows == 2


# ---------- phone normalisation and routing ----------


def test_two_spellings_of_one_number_are_one_patient(db):
    async def fn(c, clinic):
        a = await make(c, clinic, "Joshi", MON, time(11, 0), phone="98765 43210")
        b = await make(c, clinic, "Joshi", jan(7), time(11, 0), phone="09876543210")
        phones = await c.fetch("SELECT phone FROM patients")
        return a, b, [p["phone"] for p in phones]

    a, b, phones = run_db(db, fn)
    assert a.status == b.status == "booked" and phones == ["+919876543210"]


@pytest.mark.parametrize(
    ("said", "specialty", "fee"),
    [("dandruff", "Hair", 300), ("acne", "Skin", 400), ("toothache", "Dental", 500)],
)
def test_a_condition_routes_to_one_specialty_with_its_flat_fee(db, said, specialty, fee):
    async def fn(c, clinic):
        spec, _ = route_condition(clinic, said)
        return spec, {d.fee for d in clinic.doctors_in(spec)}

    spec, fees = run_db(db, fn)
    assert spec == specialty and fees == {fee}


def test_the_fee_quoted_at_booking_is_the_doctors_flat_fee(db):
    async def fn(c, clinic):
        r = await make(c, clinic, "Kumar", MON, time(17, 0))
        return r, await c.fetchval("SELECT quoted_fee_inr FROM appointments WHERE id = $1",
                                   r.appointment_id)  # fmt: skip

    r, fee = run_db(db, fn)
    assert r.status == "booked" and fee == 300


def test_today_helper_unused_guard():
    assert date(2031, 1, 6).weekday() == 0  # the fixed calendar this file relies on
