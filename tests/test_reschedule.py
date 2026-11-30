"""reschedule(): move, conflicts, ownership, retries, concurrency (Turn 4b)."""

import asyncio
from datetime import datetime, timedelta, timezone

import asyncpg
import pytest
from dbutil import seeded_schema, tx

from tools.booking import book, find_free_slots, reschedule

IST = timezone(timedelta(hours=5, minutes=30))
SHARMA, CONSULT = "Dr. Anita Sharma", "General Consultation"
ASHA, BOB = "9876543210", "9123456780"


def at(day, hour, minute=0):
    """Jan 2031: Mon 6/13/20/27, Sun 5/12/19/26. Sharma works Mon-Sat 08-11."""
    return datetime(2031, 1, day, hour, minute, tzinfo=IST)


@pytest.fixture(scope="module")
def db():
    yield from seeded_schema()


def run(db, fn):
    async def go():
        async with tx(db["schema"]) as c:
            return await fn(c)

    return asyncio.run(go())


def make(db, start, phone=ASHA):
    r = run(db, lambda c: book(c, db["svc"][CONSULT], db["prac"][SHARMA], start, "Asha", phone))
    assert r.status == "booked", r  # show the result if a slow database made it an error
    return r.appointment_id


def move(db, appt, start, phone=ASHA):
    return run(db, lambda c: reschedule(c, appt, phone, start))


def history(db, phone):
    """(start, status) of every appointment this phone has, oldest first."""
    rows = run(db, lambda c: c.fetch(
        "SELECT start_time, status FROM appointments WHERE patient_phone = $1"
        " ORDER BY id", "+91" + phone))  # fmt: skip
    return [(r["start_time"], r["status"]) for r in rows]


def test_move_to_a_free_slot(db):
    old = make(db, at(6, 9), "9000000001")
    r = move(db, old, at(6, 10), "9000000001")
    assert r.status == "booked" and r.appointment_id != old and not r.replayed
    assert history(db, "9000000001") == [(at(6, 9), "cancelled"), (at(6, 10), "booked")]
    free = run(db, lambda c: find_free_slots(c, db["svc"][CONSULT], at(6, 9).date()))
    assert at(6, 9) in {s.start for s in free}  # the old slot is open again


def test_move_may_overlap_the_patients_own_old_slot(db):
    old = make(db, at(7, 9), "9000000002")
    r = move(db, old, at(7, 9, 10), "9000000002")  # 09:00-09:20 -> 09:10-09:30
    assert r.status == "booked", r  # show the result if a slow database made it an error
    assert history(db, "9000000002")[-1] == (at(7, 9, 10), "booked")


def test_taken_slot_keeps_the_old_booking(db):
    old = make(db, at(8, 9), "9000000003")
    make(db, at(8, 10), BOB)
    r = move(db, old, at(8, 10), "9000000003")
    assert r.status == "slot_taken" and 1 <= len(r.alternatives) <= 3
    assert history(db, "9000000003") == [(at(8, 9), "booked")]  # rollback restored it


def test_wrong_phone_cannot_move_someone_elses_appointment(db):
    old = make(db, at(9, 9), "9000000004")
    r = move(db, old, at(9, 10), BOB)
    assert (r.status, r.reason) == ("invalid", "not_found")
    assert history(db, "9000000004") == [(at(9, 9), "booked")]


def test_identical_retry_is_replayed_and_moves_once(db):
    old = make(db, at(10, 9), "9000000005")
    a = move(db, old, at(10, 10), "9000000005")
    b = move(db, old, at(10, 10), "+91 90000 00005")
    assert (a.status, b.status) == ("booked", "booked")
    assert b.appointment_id == a.appointment_id and b.replayed
    assert history(db, "9000000005") == [(at(10, 9), "cancelled"), (at(10, 10), "booked")]


@pytest.mark.parametrize(
    ("phone", "old_start", "new_start", "reason"),
    [
        ("9000000011", at(11, 9), at(11, 9), "same_slot"),
        ("9000000012", at(11, 10), at(11, 9, 7), "not_a_valid_slot"),  # off the 5-minute grid
        ("9000000013", at(11, 8), at(12, 9), "not_a_valid_slot"),  # Sunday
    ],
)
def test_invalid_moves_change_nothing(db, phone, old_start, new_start, reason):
    old = make(db, old_start, phone)
    r = move(db, old, new_start, phone)
    assert (r.status, r.reason) == ("invalid", reason)
    assert history(db, phone) == [(old_start, "booked")]


def test_ten_patients_moving_into_one_slot_one_wins_nobody_loses_theirs(db):
    days = [13, 14, 15, 16, 17, 18, 20, 21, 22, 23]
    phones = [f"98000000{i:02d}" for i in range(10)]
    olds = [make(db, at(d, 8), p) for d, p in zip(days, phones, strict=True)]
    target = at(24, 9)

    async def race():
        async def one(appt, phone):
            async with tx(db["schema"]) as c:
                return await reschedule(c, appt, phone, target)

        return await asyncio.gather(*(one(a, p) for a, p in zip(olds, phones, strict=True)))

    results = asyncio.run(race())
    assert sorted(r.status for r in results) == ["booked"] + ["slot_taken"] * 9
    for r, d, p in zip(results, days, phones, strict=True):
        expected = [(at(d, 8), "cancelled"), (target, "booked")] if r.status == "booked" else [
            (at(d, 8), "booked")]  # fmt: skip
        assert history(db, p) == expected  # every patient still has exactly one booking


def test_five_identical_concurrent_requests_move_once(db):
    old = make(db, at(27, 8), "9000000008")

    async def race():
        async def one():
            async with tx(db["schema"]) as c:
                return await reschedule(c, old, "9000000008", at(27, 9))

        return await asyncio.gather(*(one() for _ in range(5)))

    results = asyncio.run(race())
    assert {r.status for r in results} == {"booked"}
    assert len({r.appointment_id for r in results}) == 1
    assert sum(not r.replayed for r in results) == 1
    assert history(db, "9000000008") == [(at(27, 8), "cancelled"), (at(27, 9), "booked")]


class Boom:
    def __init__(self, exc):
        self.exc = exc

    async def fetchrow(self, *args, **kwargs):
        raise self.exc


@pytest.mark.parametrize(
    ("exc", "reason"),
    [
        (TimeoutError(), "timeout"),
        (OSError(), "db_error"),
        (asyncpg.InterfaceError("x"), "db_error"),
    ],
)
def test_database_failure_is_an_error_never_success(exc, reason):
    r = asyncio.run(reschedule(Boom(exc), 1, ASHA, at(20, 9)))
    assert (r.status, r.reason) == ("error", reason)
