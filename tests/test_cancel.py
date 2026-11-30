"""find_appointments and cancel against the real seeded schema (Turn 4a)."""

import asyncio
from datetime import date, datetime, timedelta, timezone

import asyncpg
import pytest
from dbutil import seeded_schema, tx

from tools.booking import book, cancel, find_appointments, find_free_slots

IST = timezone(timedelta(hours=5, minutes=30))
SHARMA, CONSULT = "Dr. Anita Sharma", "General Consultation"
ASHA, BOB = "9876543210", "9123456780"


def at(day, hour):
    return datetime(2031, 1, day, hour, 0, tzinfo=IST)  # Jan 2031: Mon 6/13/20/27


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


def status_of(db, appt_id):
    return run(db, lambda c: c.fetchval("SELECT status FROM appointments WHERE id = $1", appt_id))


def test_find_returns_only_own_appointments_on_that_day(db):
    mine = make(db, at(6, 9), ASHA)
    make(db, at(6, 10), BOB)
    found = run(db, lambda c: find_appointments(c, "+91 98765 43210", date(2031, 1, 6)))
    assert [a.id for a in found] == [mine]
    assert found[0].service == CONSULT and found[0].practitioner_name == SHARMA
    assert run(db, lambda c: find_appointments(c, ASHA, date(2031, 1, 7))) == []  # other day


def test_unknown_or_bad_phone_looks_the_same_as_no_appointments(db):
    day = date(2031, 1, 6)
    assert run(db, lambda c: find_appointments(c, "9000000000", day)) == []
    assert run(db, lambda c: find_appointments(c, "12345", day)) == []


def test_cancel_frees_the_slot_and_hides_the_appointment(db):
    appt = make(db, at(13, 9))
    assert run(db, lambda c: cancel(c, appt, ASHA)).status == "cancelled"
    assert status_of(db, appt) == "cancelled"
    assert run(db, lambda c: find_appointments(c, ASHA, date(2031, 1, 13))) == []
    slots = run(db, lambda c: find_free_slots(c, db["svc"][CONSULT], date(2031, 1, 13)))
    assert at(13, 9) in {s.start for s in slots}


def test_wrong_phone_cannot_cancel(db):
    appt = make(db, at(20, 9))
    result = run(db, lambda c: cancel(c, appt, BOB))
    assert (result.status, result.reason) == ("not_found", "not_found")
    assert status_of(db, appt) == "booked"  # untouched


def test_double_cancel_is_safe(db):
    appt = make(db, at(27, 9))
    first = run(db, lambda c: cancel(c, appt, ASHA))
    second = run(db, lambda c: cancel(c, appt, ASHA))
    assert (first.status, second.status) == ("cancelled", "already_cancelled")


def test_unknown_id_and_bad_phone(db):
    assert run(db, lambda c: cancel(c, 999_999, ASHA)).status == "not_found"
    result = run(db, lambda c: cancel(c, 1, "12345"))
    assert (result.status, result.reason) == ("invalid", "bad_phone")


class Boom:
    def __init__(self, exc):
        self.exc = exc

    async def fetchval(self, *args, **kwargs):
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
    result = asyncio.run(cancel(Boom(exc), 1, ASHA))
    assert (result.status, result.reason) == ("error", reason)
