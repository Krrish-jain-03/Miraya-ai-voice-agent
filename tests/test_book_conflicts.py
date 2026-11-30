"""book() conflicts, retries, stale keys and concurrency (Turn 3b). Verified on Singapore Neon."""

import asyncio
from datetime import datetime, timedelta, timezone

import asyncpg
import pytest
from dbutil import seeded_schema, tx

from tools.booking import book

IST = timezone(timedelta(hours=5, minutes=30))
SHARMA, CONSULT = "Dr. Anita Sharma", "General Consultation"


def at(day, hour, minute=0):
    """Mondays in Jan 2031: 6, 13, 20, 27. Sharma works Mon-Sat, so days 20-25 are valid."""
    return datetime(2031, 1, day, hour, minute, tzinfo=IST)


@pytest.fixture(scope="module")
def db():
    yield from seeded_schema()


async def one(db, start, phone="9876543210", name="Asha Rao"):
    async with tx(db["schema"]) as c:
        return await book(c, db["svc"][CONSULT], db["prac"][SHARMA], start, name, phone)


def rows(db, sql, *args):
    async def q():
        async with tx(db["schema"]) as c:
            return await c.fetch(sql, *args)

    return asyncio.run(q())


def appointments_at(db, start):
    return len(rows(db, "SELECT 1 FROM appointments WHERE start_time = $1", start))


def test_second_patient_gets_slot_taken_with_alternatives(db):
    start = at(20, 9)
    first = asyncio.run(one(db, start, phone="9876543210"))
    second = asyncio.run(one(db, start, phone="9123456780"))
    assert first.status == "booked"
    assert second.status == "slot_taken" and second.appointment_id is None
    alts = second.alternatives
    assert 1 <= len(alts) <= 3
    assert list(alts) == sorted(alts, key=lambda s: s.start)  # in time order
    taken_end = start + timedelta(minutes=20)
    assert all(a.end <= start or a.start >= taken_end for a in alts)  # none overlaps the taken slot
    assert all(a.start.astimezone(IST).date() == start.date() for a in alts)  # same day
    assert appointments_at(db, start) == 1  # the loser wrote nothing


def test_identical_retry_returns_original_booking(db):
    start = at(21, 9)
    a = asyncio.run(one(db, start, phone="9876543210"))
    b = asyncio.run(one(db, start, phone="+91 98765 43210"))  # same person, spoken differently
    assert (a.status, b.status) == ("booked", "booked")
    assert b.appointment_id == a.appointment_id and b.replayed and not a.replayed
    assert appointments_at(db, start) == 1


def test_rebooking_after_cancel_makes_a_new_appointment(db):
    """The stale-key bug: an old key must not confirm a cancelled appointment."""
    start = at(22, 9)
    a = asyncio.run(one(db, start))

    async def cancel():
        async with tx(db["schema"]) as c:
            await c.execute("UPDATE appointments SET status = 'cancelled' WHERE id = $1",
                            a.appointment_id)  # fmt: skip

    asyncio.run(cancel())
    b = asyncio.run(one(db, start))
    assert b.status == "booked" and b.appointment_id != a.appointment_id and not b.replayed
    keys = rows(
        db,
        "SELECT appointment_id FROM idempotency_keys WHERE appointment_id = ANY($1::bigint[])",
        [a.appointment_id, b.appointment_id],
    )
    assert [k["appointment_id"] for k in keys] == [b.appointment_id]  # re-pointed, not duplicated


def test_twenty_identical_concurrent_requests_make_one_booking(db):
    start = at(23, 9)

    async def race():
        return await asyncio.gather(*(one(db, start) for _ in range(20)))

    results = asyncio.run(race())
    assert {r.status for r in results} == {"booked"}  # nobody is told "taken" or "error"
    assert len({r.appointment_id for r in results}) == 1  # everyone gets the same ID
    assert sum(not r.replayed for r in results) == 1  # exactly one real write
    assert appointments_at(db, start) == 1


def test_ten_different_patients_race_for_one_slot(db):
    start = at(24, 9)
    phones = [f"98765432{i:02d}" for i in range(10)]

    async def race():
        return await asyncio.gather(*(one(db, start, phone=p) for p in phones))

    results = asyncio.run(race())
    statuses = sorted(r.status for r in results)
    assert statuses == ["booked"] + ["slot_taken"] * 9
    assert appointments_at(db, start) == 1


class Boom:
    """Stands in for a connection whose first query fails."""

    def __init__(self, exc):
        self.exc = exc

    async def fetchrow(self, *args, **kwargs):
        raise self.exc


@pytest.mark.parametrize(
    ("exc", "reason"),
    [
        (TimeoutError(), "timeout"),
        (OSError(), "db_error"),
        (asyncpg.InterfaceError("closed"), "db_error"),
    ],
)
def test_database_failures_become_error_results_never_success(exc, reason):
    result = asyncio.run(book(Boom(exc), 1, 1, at(20, 9), "A", "9876543210"))
    assert (result.status, result.reason) == ("error", reason)
    assert result.appointment_id is None
