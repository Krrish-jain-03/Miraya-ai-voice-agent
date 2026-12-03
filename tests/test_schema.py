"""The database enforces the rules by itself: grid, 15-minute length, shift boundaries, leave,
double-booking, idempotency, phone format. Raw SQL on a throwaway schema seeded with Miraya."""

import asyncio
import itertools
from datetime import date, time

import asyncpg
import pytest
from dbutil import jan, seeded_schema

from db.migrate import connect

MON = jan(6)  # Monday 6 January 2031
_n = itertools.count(1)


@pytest.fixture(scope="module")
def db():
    yield from seeded_schema()


def run(db, fn):
    """Run fn in a transaction that is ALWAYS rolled back, so tests never see each other's rows."""

    async def go():
        conn = await connect()
        tr = conn.transaction()
        await tr.start()
        try:
            await conn.execute(f'SET LOCAL search_path TO "{db["schema"]}", public')
            return await fn(conn)
        finally:
            await tr.rollback()
            await conn.close()

    return asyncio.run(go())


async def doctor(c, name):
    return await c.fetchval("SELECT id FROM doctors WHERE name LIKE $1", f"%{name}%")


async def patient(c, phone="+919876500001", name="Test Patient"):
    return await c.fetchval(
        "INSERT INTO patients (phone, name) VALUES ($1, $2) ON CONFLICT (phone, name_key)"
        " DO UPDATE SET name = patients.name RETURNING id", phone, name,
    )  # fmt: skip


async def appt(c, who, day, start, *, pid=None, status="booked", end=None, **over):
    """Insert one appointment row directly (so every constraint is the database's own)."""
    n = next(_n)
    doc = await doctor(c, who)
    pid = pid or await patient(c)
    end = end or (time(start.hour + (start.minute + 15) // 60, (start.minute + 15) % 60))
    args = dict(booking_code=f"MRC-{n:04d}", idempotency_key=f"k{n}", quoted_fee_inr=500) | over
    return await c.fetchval(
        "INSERT INTO appointments (booking_code, doctor_id, patient_id, appointment_date,"
        " slot_start, slot_end, status, idempotency_key, quoted_fee_inr)"
        " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) RETURNING id",
        args["booking_code"], doc, pid, day, start, end, status, args["idempotency_key"],
        args["quoted_fee_inr"],
    )  # fmt: skip


async def refused(c, coro, error=asyncpg.PostgresError):
    """The statement must fail; a savepoint keeps the surrounding transaction usable."""
    with pytest.raises(error) as info:
        async with c.transaction():
            await coro
    return info.value


def test_a_slot_inside_a_shift_is_accepted_including_the_last_one(db):
    async def fn(c):
        await appt(c, "Joshi", MON, time(10, 0))
        await appt(c, "Joshi", MON, time(13, 45))  # ends exactly at the 14:00 shift end
        await appt(c, "Rohan", MON, time(19, 45))  # ends exactly at 20:00

    run(db, fn)


@pytest.mark.parametrize(
    ("who", "start"),
    [("Joshi", time(14, 0)), ("Rohan", time(20, 0)), ("Joshi", time(9, 45)),
     ("Rohan", time(16, 45)), ("Ananya", time(15, 0)), ("Varun", time(12, 0))],
)  # fmt: skip
def test_a_slot_outside_the_doctors_shift_is_refused_by_the_trigger(db, who, start):
    async def fn(c):
        err = await refused(c, appt(c, who, MON, start), asyncpg.CheckViolationError)
        assert "slot_outside_shift" in str(err)

    run(db, fn)


def test_nobody_works_sunday(db):
    async def fn(c):
        await refused(c, appt(c, "Joshi", jan(5), time(10, 0)), asyncpg.CheckViolationError)

    run(db, fn)


@pytest.mark.parametrize("start", [time(10, 5), time(10, 10), time(10, 59), time(11, 1)])
def test_a_start_off_the_15_minute_grid_is_refused(db, start):
    async def fn(c):
        err = await refused(c, appt(c, "Joshi", MON, start), asyncpg.CheckViolationError)
        assert "appointments_on_grid" in str(err)

    run(db, fn)


def test_seconds_are_refused_and_so_is_any_length_but_15_minutes(db):
    async def fn(c):
        err = await refused(
            c, appt(c, "Joshi", MON, time(10, 0, 30), end=time(10, 15, 30)),
            asyncpg.CheckViolationError)  # fmt: skip
        assert "appointments_on_grid" in str(err)
        err = await refused(c, appt(c, "Joshi", MON, time(10, 0), end=time(10, 30)),
                            asyncpg.CheckViolationError)  # fmt: skip
        assert "appointments_slot_is_15_minutes" in str(err)

    run(db, fn)


def test_one_doctor_cannot_hold_a_slot_twice_but_a_cancelled_slot_is_free_again(db):
    async def fn(c):
        first = await appt(c, "Joshi", MON, time(10, 0))
        other = await patient(c, "+919876500002")
        err = await refused(c, appt(c, "Joshi", MON, time(10, 0), pid=other))
        assert err.constraint_name == "appointments_doctor_slot_uq"
        await c.execute("UPDATE appointments SET status = 'cancelled' WHERE id = $1", first)
        await appt(c, "Joshi", MON, time(10, 0), pid=await patient(c, "+919876500002"))

    run(db, fn)


def test_one_patient_cannot_be_booked_with_two_doctors_at_the_same_time(db):
    async def fn(c):
        me = await patient(c, "+919876500003", "Same Person")
        await appt(c, "Joshi", MON, time(12, 0), pid=me)
        err = await refused(c, appt(c, "Ananya", MON, time(12, 0), pid=me))
        assert err.constraint_name == "appointments_patient_slot_uq"
        await appt(c, "Ananya", MON, time(12, 15), pid=me)  # a different time is fine

    run(db, fn)


def test_a_family_sharing_one_phone_can_book_the_same_time(db):
    async def fn(c):
        a = await patient(c, "+919876500004", "Asha Rao")
        b = await patient(c, "+919876500004", "Bala Rao")
        assert a != b
        await appt(c, "Joshi", MON, time(12, 30), pid=a)  # the same time, two family members
        await appt(c, "Ananya", MON, time(12, 30), pid=b)

    run(db, fn)


def test_the_idempotency_key_and_the_booking_code_are_unique(db):
    async def fn(c):
        await appt(c, "Joshi", MON, time(10, 30), idempotency_key="same", booking_code="MRC-7001")
        err = await refused(c, appt(c, "Joshi", MON, time(10, 45), idempotency_key="same"))
        assert err.constraint_name == "appointments_idempotency_key_key"
        err = await refused(c, appt(c, "Joshi", MON, time(10, 45), booking_code="MRC-7001"))
        assert err.constraint_name == "appointments_booking_code_key"

    run(db, fn)


@pytest.mark.parametrize("code", ["MRC-12", "MRC-12345", "ABC-1234", "mrc-1234", "1234"])
def test_a_booking_code_must_look_like_mrc_and_four_digits(db, code):
    async def fn(c):
        await refused(c, appt(c, "Joshi", MON, time(11, 15), booking_code=code),
                      asyncpg.CheckViolationError)  # fmt: skip

    run(db, fn)


@pytest.mark.parametrize("phone", ["9876543210", "+14155552671", "+915876543210", "+91987654321"])
def test_only_plus_91_mobile_numbers_are_stored(db, phone):
    async def fn(c):
        await refused(c, patient(c, phone), asyncpg.CheckViolationError)

    run(db, fn)


def test_a_full_day_holiday_and_one_doctors_leave_block_booking(db):
    async def fn(c):
        d = date(2031, 1, 14)
        cid = await c.fetchval("SELECT id FROM clinics")
        await c.execute("INSERT INTO schedule_exceptions (clinic_id, exception_date, reason)"
                        " VALUES ($1, $2, 'Test holiday')", cid, d)  # fmt: skip
        err = await refused(c, appt(c, "Joshi", d, time(10, 0)), asyncpg.CheckViolationError)
        assert "doctor_or_clinic_unavailable" in str(err)
        leave = date(2031, 1, 15)
        await c.execute(
            "INSERT INTO schedule_exceptions (clinic_id, doctor_id, exception_date, reason)"
            " VALUES ($1, $2, $3, 'Leave')", cid, await doctor(c, "Joshi"), leave)  # fmt: skip
        await refused(c, appt(c, "Joshi", leave, time(10, 0)), asyncpg.CheckViolationError)
        await appt(c, "Rohan", leave, time(17, 0))  # another doctor is unaffected

    run(db, fn)


def test_a_part_day_exception_blocks_only_its_hours(db):
    async def fn(c):
        d, cid = date(2031, 1, 16), await c.fetchval("SELECT id FROM clinics")
        await c.execute(
            "INSERT INTO schedule_exceptions (clinic_id, doctor_id, exception_date, start_time,"
            " end_time, reason) VALUES ($1, $2, $3, '11:00', '12:00', 'Meeting')",
            cid, await doctor(c, "Joshi"), d)  # fmt: skip
        await refused(c, appt(c, "Joshi", d, time(11, 30)), asyncpg.CheckViolationError)
        await appt(c, "Joshi", d, time(10, 45))
        await appt(c, "Joshi", d, time(12, 0))

    run(db, fn)


def test_a_rescheduled_row_links_to_the_row_that_replaced_it(db):
    async def fn(c):
        old = await appt(c, "Joshi", MON, time(13, 0))
        await c.execute("UPDATE appointments SET status = 'rescheduled' WHERE id = $1", old)
        new = await appt(c, "Joshi", MON, time(13, 15))
        await c.execute("UPDATE appointments SET rescheduled_from_id = $1 WHERE id = $2", old, new)
        assert await c.fetchval("SELECT rescheduled_from_id FROM appointments WHERE id = $1",
                                new) == old  # fmt: skip
        await refused(c, c.execute("UPDATE appointments SET status = 'lost' WHERE id = $1", new),
                      asyncpg.CheckViolationError)  # fmt: skip

    run(db, fn)


def test_every_booking_must_carry_the_quoted_fee(db):
    async def fn(c):
        await refused(c, appt(c, "Joshi", MON, time(13, 30), quoted_fee_inr=None),
                      asyncpg.NotNullViolationError)  # fmt: skip

    run(db, fn)
