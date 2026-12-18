"""Booking, cancelling and moving against a real database: idempotency, concurrency, the booking
window in IST, atomic rescheduling. Time is fixed: NOW is Thursday 2 January 2031, 10:00 IST."""

import asyncio
from datetime import UTC, date, datetime, time

import pytest
from dbutil import NOW, FakePool, jan, seeded_schema

from db.migrate import connect
from tools.booking import book, cancel, find_appointments, reschedule
from tools.lookup import load_clinic

MON, TUE = jan(6), jan(7)


class AutoCommit:
    """A connection outside any transaction, as production has, pinned to the test schema.
    Each statement runs in its own transaction with SET LOCAL: that IS autocommit, and unlike a
    session SET it cannot reach the live schema through Neon's transaction-mode pooler (a
    session SET did, once: one row, removed by hand)."""

    def __init__(self, conn, schema):
        self._conn, self._schema = conn, schema

    def is_in_transaction(self):
        return False

    def __getattr__(self, name):  # fetch, fetchrow, fetchval, execute
        async def one(*args, **kwargs):
            async with self._conn.transaction():
                await self._conn.execute(f'SET LOCAL search_path TO "{self._schema}", public')
                return await getattr(self._conn, name)(*args, **kwargs)

        return one


async def run_async(db, fn):
    pool = FakePool(db["schema"])
    try:
        async with pool.acquire() as c:
            return await fn(c)
    finally:
        await pool.close()
ASHA, BALA, CHIT = "98765 43210", "9876500002", "9876500003"


@pytest.fixture(scope="module")
def db():
    yield from seeded_schema()


def run(db, fn):
    """fn(conn, clinic), like production: one pooled transaction with SET LOCAL (the Neon pooler
    does not keep session settings). The appointments table is emptied first."""

    async def go():
        pool = FakePool(db["schema"])
        try:
            async with pool.acquire() as c:
                await c.execute("DELETE FROM appointments")
                await c.execute("DELETE FROM patients")
                clinic = await load_clinic(c)
            async with pool.acquire() as c:
                return await fn(c, clinic)
        finally:
            await pool.close()

    return asyncio.run(go())


async def race(db, clinic, requests):
    """Run the requests at the same moment, each on its own connection and transaction."""

    async def one(request):
        pool = FakePool(db["schema"])
        try:
            async with pool.acquire() as c:
                return await request(c)
        finally:
            await pool.close()

    return await asyncio.gather(*(one(r) for r in requests))


def doc(clinic, name):
    return next(d for d in clinic.doctors.values() if name in d.name)


async def make(conn, clinic, who="Joshi", day=MON, at=time(10, 0), name="Asha Rao", phone=ASHA,
               now=NOW):  # fmt: skip
    return await book(conn, clinic, doc(clinic, who).id, day, at, name, phone, now)


def test_a_booking_stores_the_normalized_phone_the_fee_and_a_spoken_code(db):
    async def fn(c, clinic):
        r = await make(c, clinic)
        row = await c.fetchrow("SELECT a.*, p.phone, p.name FROM appointments a"
                               " JOIN patients p ON p.id = a.patient_id")  # fmt: skip
        return r, row

    r, row = run(db, fn)
    assert r.status == "booked" and r.booking_code.startswith("MRC-") and len(r.booking_code) == 8
    assert row["phone"] == "+919876543210" and row["name"] == "Asha Rao"
    assert row["quoted_fee_inr"] == 500 and row["status"] == "booked"
    assert (row["appointment_date"], row["slot_start"], row["slot_end"]) == (
        MON, time(10, 0), time(10, 15))  # fmt: skip


def test_the_fee_is_a_snapshot_so_a_later_price_change_does_not_touch_old_bookings(db):
    async def fn(c, clinic):
        await make(c, clinic)
        await c.execute("UPDATE doctors SET consultation_fee_inr = 900 WHERE name LIKE '%Joshi%'")
        stored = await c.fetchval("SELECT quoted_fee_inr FROM appointments")
        await c.execute("UPDATE doctors SET consultation_fee_inr = 500 WHERE name LIKE '%Joshi%'")
        return stored

    assert run(db, fn) == 500


def test_a_retry_of_the_same_request_returns_the_same_booking(db):
    async def fn(c, clinic):
        first = await make(c, clinic)
        again = await make(c, clinic, phone="+91 98765-43210")  # same person, other spelling
        return first, again, await c.fetchval("SELECT count(*) FROM appointments")

    first, again, rows = run(db, fn)
    assert again.status == "booked" and again.replayed
    assert (again.appointment_id, again.booking_code) == (first.appointment_id, first.booking_code)
    assert rows == 1


def test_five_identical_concurrent_requests_make_exactly_one_booking(db):
    async def fn(c, clinic):
        results = await race(db, clinic, [lambda x: make(x, clinic)] * 5)
        return results, await c.fetchval("SELECT count(*) FROM appointments")

    for _ in range(3):  # a race is only convincing when it keeps coming out the same
        results, rows = run(db, fn)
        assert rows == 1 and {r.status for r in results} == {"booked"}, [
            (r.reason, r.detail) for r in results if r.status != "booked"]
        assert len({(r.appointment_id, r.booking_code) for r in results}) == 1


def test_six_different_patients_racing_for_one_slot_get_one_booking_and_alternatives(db):
    async def fn(c, clinic):
        def patient(i):
            return lambda x: make(x, clinic, name=f"P{i}", phone=f"987650010{i}")

        results = await race(db, clinic, [patient(i) for i in range(6)])
        return results, await c.fetchval("SELECT count(*) FROM appointments")

    results, rows = run(db, fn)
    losers = [r for r in results if r.status != "booked"]
    assert rows == 1 and len(losers) == 5
    assert {r.reason for r in losers} == {"slot_already_booked"}
    assert all(r.alternatives for r in losers)  # never a bare "no"


def test_racing_new_patients_on_bare_connections_leave_one_booking_and_no_orphan_patients(db):
    """D-066: production books on a plain pooled connection, outside any transaction, so the
    one-statement path (no savepoint) runs. A loser's patient upsert must be undone with its
    failed insert: one booking and one patient row survive."""

    async def bare_book(clinic, i):
        conn = await connect()
        try:
            auto = AutoCommit(conn, db["schema"])
            return await make(auto, clinic, name=f"Q{i}", phone=f"987650020{i}")
        finally:
            await conn.close()

    async def fn(c, clinic):
        await c.execute("DELETE FROM appointments; DELETE FROM patients")
        return clinic

    clinic = run(db, fn)

    async def go():
        results = await asyncio.gather(*(bare_book(clinic, i) for i in range(6)))
        return results, await run_async(db, lambda c: c.fetchrow(
            "SELECT (SELECT count(*) FROM appointments) AS a, (SELECT count(*) FROM patients)"
            " AS p, (SELECT count(*) FROM patients WHERE phone LIKE '+91987650020%') AS q"))

    results, counts = asyncio.run(go())
    assert [r.status for r in results].count("booked") == 1
    assert (counts["a"], counts["p"], counts["q"]) == (1, 1, 1)


def test_a_cancelled_slot_can_be_booked_again_by_the_same_person(db):
    async def fn(c, clinic):
        first = await make(c, clinic)
        await cancel(c, first.booking_code, ASHA)
        second = await make(c, clinic)
        return first, second, await c.fetchval("SELECT count(*) FROM appointments")

    first, second, rows = run(db, fn)
    assert second.status == "booked" and not second.replayed
    assert second.booking_code != first.booking_code and rows == 2


def test_one_patient_cannot_hold_two_doctors_at_the_same_time(db):
    async def fn(c, clinic):
        await make(c, clinic, "Joshi", at=time(12, 0))
        return await make(c, clinic, "Ananya", at=time(12, 0))

    r = run(db, fn)
    assert r.status == "unavailable" and r.reason == "patient_double_booked"


@pytest.mark.parametrize(
    ("day", "at", "now", "reason"),
    [
        (jan(2), time(9, 45), NOW, "date_in_past"),
        (jan(1), time(10, 0), NOW, "date_in_past"),
        (jan(2), time(10, 0), NOW, "slot_too_soon"),  # the slot is starting right now
        (jan(2), time(10, 15), datetime(2031, 1, 2, 4, 40, tzinfo=UTC), "slot_too_soon"),
        (jan(6), time(10, 0), datetime(2031, 2, 10, tzinfo=UTC), "date_in_past"),
    ],
)  # fmt: skip
def test_past_and_too_soon_slots_are_refused_with_a_reason(db, day, at, now, reason):
    async def fn(c, clinic):
        return await make(c, clinic, "Joshi", day, at, now=now)

    r = run(db, fn)
    assert r.status == "unavailable" and r.reason == reason


def test_the_slot_exactly_15_minutes_ahead_is_allowed_and_one_minute_less_is_not(db):
    async def fn(c, clinic):
        ok = await make(c, clinic, "Joshi", jan(2), time(10, 15), now=NOW)  # NOW is 10:00 IST
        early = datetime(2031, 1, 2, 4, 31, tzinfo=UTC)  # 10:01 IST: 10:15 is only 14 min away
        soon = await make(c, clinic, "Joshi", jan(2), time(10, 15), name="Bala", phone=BALA,
                          now=early)  # fmt: skip
        return ok, soon

    ok, soon = run(db, fn)
    assert ok.status == "booked" and soon.reason in ("slot_too_soon", "slot_already_booked")


def test_the_booking_window_is_30_days_in_clinic_time(db):
    async def fn(c, clinic):
        edge = await make(c, clinic, "Joshi", jan(31), time(10, 0))  # 29 days ahead
        last = await make(c, clinic, "Rohan", date(2031, 2, 1), time(17, 0),
                          name="Bala", phone=BALA)  # 30 days ahead: allowed  # fmt: skip
        far = await make(c, clinic, "Joshi", date(2031, 2, 3), time(10, 0),
                         name="Chit", phone=CHIT)  # fmt: skip
        return edge, last, far

    edge, last, far = run(db, fn)
    assert edge.status == "booked" and last.status == "booked"
    assert far.reason == "beyond_booking_window"


def test_bad_input_is_refused_before_touching_the_schedule(db):
    async def fn(c, clinic):
        return (await make(c, clinic, phone="12345"), await make(c, clinic, name="  "),
                await make(c, clinic, phone="+14155552671"))  # fmt: skip

    bad_phone, no_name, foreign = run(db, fn)
    assert (bad_phone.reason, no_name.reason, foreign.reason) == (
        "bad_phone", "missing_name", "bad_phone")  # fmt: skip


def test_cancel_is_for_the_owner_only_and_safe_to_repeat(db):
    async def fn(c, clinic):
        r = await make(c, clinic)
        stranger = await cancel(c, r.booking_code, BALA)
        code = r.booking_code.lower().replace("-", " ")  # "mrc 1234" is understood
        first = await cancel(c, code, "+919876543210")
        again = await cancel(c, r.booking_code, ASHA)
        return stranger, first, again, await c.fetchval("SELECT status FROM appointments")

    stranger, first, again, status = run(db, fn)
    assert stranger.status == "not_found"
    assert first.status == "cancelled" and again.status == "already_cancelled"
    assert status == "cancelled"


def test_lookup_shows_only_this_phones_booked_appointments(db):
    async def fn(c, clinic):
        mine = await make(c, clinic)
        await make(c, clinic, "Rohan", at=time(17, 0), name="Bala", phone=BALA)
        await make(c, clinic, "Joshi", TUE, time(10, 0))
        gone = await make(c, clinic, "Joshi", TUE, time(10, 15))
        await cancel(c, gone.booking_code, ASHA)
        by_day = await find_appointments(c, ASHA, MON)
        everything = await find_appointments(c, ASHA)
        by_code = await find_appointments(c, ASHA, None, mine.booking_code)
        stranger = await find_appointments(c, BALA, MON, mine.booking_code)
        return by_day, everything, by_code, stranger

    by_day, everything, by_code, stranger = run(db, fn)
    assert [a.doctor for a in by_day] == ["Dr. Priya Joshi"]
    assert len(everything) == 2 and len(by_code) == 1 and stranger == []


def test_a_move_links_the_new_row_to_the_old_one_and_marks_the_old_rescheduled(db):
    async def fn(c, clinic):
        old = await make(c, clinic)
        moved = await reschedule(c, clinic, old.booking_code, ASHA, TUE, time(11, 0), None, NOW)
        rows = await c.fetch("SELECT id, status, rescheduled_from_id, quoted_fee_inr FROM"
                             " appointments ORDER BY id")  # fmt: skip
        return old, moved, rows

    old, moved, rows = run(db, fn)
    assert moved.status == "booked" and moved.booking_code != old.booking_code
    assert [r["status"] for r in rows] == ["rescheduled", "booked"]
    assert rows[1]["rescheduled_from_id"] == rows[0]["id"] == old.appointment_id
    assert rows[1]["quoted_fee_inr"] == 500


def test_a_taken_new_slot_never_cancels_the_original(db):
    async def fn(c, clinic):
        mine = await make(c, clinic)
        await make(c, clinic, "Joshi", TUE, time(11, 0), name="Bala", phone=BALA)
        moved = await reschedule(c, clinic, mine.booking_code, ASHA, TUE, time(11, 0), None, NOW)
        status = await c.fetchval("SELECT status FROM appointments WHERE id = $1",
                                  mine.appointment_id)  # fmt: skip
        return moved, status, await c.fetchval("SELECT count(*) FROM appointments")

    moved, status, rows = run(db, fn)
    assert moved.status == "unavailable" and moved.reason == "slot_already_booked"
    assert moved.alternatives and status == "booked" and rows == 2


def test_a_move_that_clashes_with_the_patients_own_other_booking_changes_nothing(db):
    async def fn(c, clinic):
        mine = await make(c, clinic, "Joshi", at=time(12, 0))
        await make(c, clinic, "Ananya", TUE, time(12, 30))
        moved = await reschedule(c, clinic, mine.booking_code, ASHA, TUE, time(12, 30), None, NOW)
        return moved, [r["status"] for r in await c.fetch("SELECT status FROM appointments")]

    moved, statuses = run(db, fn)
    assert moved.status == "unavailable" and statuses == ["booked", "booked"]


def test_a_retried_move_finds_the_committed_move_and_a_stranger_cannot_move_anything(db):
    async def fn(c, clinic):
        old = await make(c, clinic)
        first = await reschedule(c, clinic, old.booking_code, ASHA, TUE, time(11, 0), None, NOW)
        again = await reschedule(c, clinic, old.booking_code, ASHA, TUE, time(11, 0), None, NOW)
        other = (BALA, TUE, time(11, 15), None, NOW)
        stranger = await reschedule(c, clinic, first.booking_code, *other)
        same = await reschedule(c, clinic, first.booking_code, ASHA, TUE, time(11, 0), None, NOW)
        return first, again, stranger, same, await c.fetchval("SELECT count(*) FROM appointments")

    first, again, stranger, same, rows = run(db, fn)
    assert again.replayed and again.appointment_id == first.appointment_id and rows == 2
    assert stranger.reason == "not_found" and same.replayed  # the same request is the same move


def test_moving_an_appointment_to_where_it_already_is_is_refused(db):
    async def fn(c, clinic):
        mine = await make(c, clinic)
        return await reschedule(c, clinic, mine.booking_code, ASHA, MON, time(10, 0), None, NOW)

    assert run(db, fn).reason == "same_slot"


def test_moving_to_a_time_the_doctor_does_not_work_says_why_and_offers_options(db):
    async def fn(c, clinic):
        mine = await make(c, clinic)
        return await reschedule(c, clinic, mine.booking_code, ASHA, TUE, time(14, 0), None, NOW)

    r = run(db, fn)
    assert r.reason.startswith("lunch_break") and r.alternatives


def test_a_callback_request_is_stored_once_and_a_repeat_finds_it(db):
    """D-081: asking twice, or a retry after an unknown outcome, never queues a second call."""
    from tools.booking import request_callback

    async def go(c, clinic):
        first = await request_callback(c, clinic, "9876500191", "Kavya Rao", "insurance", MON)
        again = await request_callback(c, clinic, "+919876500191", "Kavya Rao", "insurance", MON)
        other = await request_callback(c, clinic, "9876500191", "Kavya Rao", "reports", MON)
        bad = await request_callback(c, clinic, "12345", "Kavya Rao", "insurance", MON)
        rows = await c.fetch("SELECT phone, topic, status FROM callback_requests"
                             " WHERE phone = '+919876500191' ORDER BY id")  # fmt: skip
        return first, again, other, bad, [tuple(r) for r in rows]

    first, again, other, bad, rows = run(db, go)
    assert first.status == "requested" and not first.replayed
    assert again.request_id == first.request_id and again.replayed
    assert other.request_id != first.request_id
    assert bad.status == "invalid" and bad.reason == "bad_phone"
    assert rows == [("+919876500191", "insurance", "open"), ("+919876500191", "reports", "open")]


def test_a_callback_request_with_an_unknown_topic_is_refused_by_the_database(db):
    import asyncpg

    async def go(c, clinic):
        with pytest.raises(asyncpg.CheckViolationError):
            await c.execute("INSERT INTO callback_requests (clinic_id, phone, caller_name, topic,"
                            " idempotency_key) VALUES ($1, '+919876500192', 'X', 'my rash', 'k')",
                            clinic.id)  # fmt: skip

    run(db, go)
