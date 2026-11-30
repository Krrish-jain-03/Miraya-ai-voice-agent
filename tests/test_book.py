"""book() happy path and validation, against the real seeded schema."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from dbutil import seeded_schema, tx

from tools.booking import book, find_free_slots
from tools.keys import idempotency_key

IST = timezone(timedelta(hours=5, minutes=30))
SHARMA, MEHTA = "Dr. Anita Sharma", "Dr. Rohan Mehta"
CONSULT, ULTRASOUND = "General Consultation", "Ultrasound"


def at(day, hour, minute=0):
    """Mondays in Jan 2031: 6, 13, 20. Sundays: 5, 12."""
    return datetime(2031, 1, day, hour, minute, tzinfo=IST)


@pytest.fixture(scope="module")
def db():
    yield from seeded_schema()


def run(db, fn):
    async def go():
        async with tx(db["schema"]) as c:
            return await fn(c)

    return asyncio.run(go())


def try_book(db, doctor, service, start, name="Asha Rao", phone="98765 43210", now=None):
    return run(
        db,
        lambda c: book(c, db["svc"][service], db["prac"][doctor], start, name, phone, now=now),
    )


def count(db, sql="SELECT count(*) FROM appointments"):
    async def q(c):
        return await c.fetchval(sql)

    return run(db, q)


def test_happy_path_writes_appointment_and_key_together(db):
    start = at(6, 9, 0)
    result = try_book(db, SHARMA, CONSULT, start)
    assert result.status == "booked" and isinstance(result.appointment_id, int)

    async def fetch(c):
        appt = await c.fetchrow("SELECT * FROM appointments WHERE id = $1", result.appointment_id)
        key = await c.fetchrow("SELECT * FROM idempotency_keys WHERE appointment_id = $1",
                               result.appointment_id)  # fmt: skip
        clinic_id = await c.fetchval("SELECT clinic_id FROM practitioners WHERE id = $1",
                                     db["prac"][SHARMA])  # fmt: skip
        return appt, key, clinic_id

    appt, key, clinic_id = run(db, fetch)
    assert appt["patient_phone"] == "+919876543210"  # normalized before storing
    assert appt["end_time"] - appt["start_time"] == timedelta(minutes=20)  # DB-derived length
    expected = idempotency_key("book", clinic_id, db["prac"][SHARMA], db["svc"][CONSULT], start,
                               "9876543210")  # fmt: skip
    assert key["key"] == expected and key["action"] == "book"


def test_booked_slot_disappears_from_availability(db):
    async def free(c):
        slots = await find_free_slots(c, db["svc"][CONSULT], at(6, 0).date(), db["prac"][SHARMA])
        return {s.start for s in slots}

    assert at(6, 9, 0) not in run(db, free)  # booked in the previous test


@pytest.mark.parametrize(
    ("doctor", "service", "start", "kwargs", "reason"),
    [
        (SHARMA, CONSULT, at(13, 8, 7), {}, "not_a_valid_slot"),  # off the 5-minute grid
        (SHARMA, CONSULT, at(13, 7, 0), {}, "not_a_valid_slot"),  # before the shift
        (SHARMA, CONSULT, at(13, 10, 45), {}, "not_a_valid_slot"),  # 20 min would end 11:05
        (MEHTA, ULTRASOUND, at(13, 14, 35), {}, "not_a_valid_slot"),  # 30 min spills past 15:00
        (SHARMA, ULTRASOUND, at(13, 9, 0), {}, "not_a_valid_slot"),  # Sharma doesn't offer it
        (SHARMA, CONSULT, at(12, 9, 0), {}, "not_a_valid_slot"),  # Sunday
        (SHARMA, CONSULT, at(13, 9, 0), {"now": at(13, 9, 30)}, "not_a_valid_slot"),  # past
        (SHARMA, CONSULT, datetime(2031, 1, 13, 9, 0), {}, "bad_time"),  # naive datetime
        (SHARMA, CONSULT, at(13, 9, 0), {"phone": "12345"}, "bad_phone"),
        (SHARMA, CONSULT, at(13, 9, 0), {"name": "   "}, "missing_name"),
    ],
)
def test_invalid_requests_write_nothing(db, doctor, service, start, kwargs, reason):
    before = count(db)
    result = try_book(db, doctor, service, start, **kwargs)
    assert (result.status, result.reason) == ("invalid", reason)
    assert count(db) == before and count(db, "SELECT count(*) FROM idempotency_keys") == before


def test_unknown_service_is_rejected(db):
    result = run(db, lambda c: book(c, 999_999, db["prac"][SHARMA], at(13, 9), "A", "9876543210"))
    assert (result.status, result.reason) == ("invalid", "unknown_service")
