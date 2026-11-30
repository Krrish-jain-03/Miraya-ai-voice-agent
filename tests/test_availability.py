"""find_free_slots against the real seeded schema (Sunrise Diagnostic Centre)."""

import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest
from dbutil import seeded_schema, tx

from tools.booking import find_free_slots

IST = timezone(timedelta(hours=5, minutes=30))
SUNDAY, MONDAY, SATURDAY = date(2031, 1, 5), date(2031, 1, 6), date(2031, 1, 4)
SHARMA, MEHTA, NAIR = "Dr. Anita Sharma", "Dr. Rohan Mehta", "Dr. Priya Nair"


@pytest.fixture(scope="module")
def db():
    yield from seeded_schema()


def slots(db, service, day, doctor=None, **kw):
    async def run():
        async with tx(db["schema"]) as c:
            pid = db["prac"][doctor] if doctor else None
            return await find_free_slots(c, db["svc"][service], day, pid, **kw)

    return asyncio.run(run())


def local(slot):
    return slot.start.astimezone(IST).strftime("%H:%M")


def test_calendar_assumptions():
    assert (SUNDAY.weekday(), MONDAY.weekday(), SATURDAY.weekday()) == (6, 0, 5)


def test_shift_boundaries_are_in_clinic_time_not_utc(db):
    s = slots(db, "General Consultation", MONDAY, SHARMA)  # shift 08:00-11:00, 20 min
    assert local(s[0]) == "08:00" and local(s[-1]) == "10:40"  # last slot ends exactly 11:00
    assert s[0].start.utcoffset() == timedelta(0)  # stored/returned in UTC
    assert len(s) == 33  # (180 - 20) / 5 + 1


def test_long_service_does_not_spill_past_shift_end(db):
    s = slots(db, "Ultrasound", MONDAY)  # only Dr. Mehta, 12:00-15:00, 30 min
    assert {x.practitioner_name for x in s} == {MEHTA}
    assert local(s[-1]) == "14:30" and len(s) == 31


def test_no_slots_when_nobody_works_or_offers_it(db):
    assert slots(db, "General Consultation", SUNDAY) == []
    assert slots(db, "General Consultation", SATURDAY, NAIR) == []  # Nair works Mon-Fri
    assert slots(db, "General Consultation", SATURDAY, SHARMA) != []
    assert slots(db, "Ultrasound", MONDAY, SHARMA) == []  # Sharma does not offer it


def test_booked_slot_removed_but_back_to_back_stays_free(db):
    async def book():
        async with tx(db["schema"]) as c:
            start = datetime(2031, 1, 13, 8, 0, tzinfo=IST)  # next Monday, 08:00-08:20
            await c.execute(
                "INSERT INTO appointments (practitioner_id, service_id, patient_name,"
                " patient_phone, start_time, end_time) VALUES ($1, $2, 'T', '+919876543210',"
                " $3, $4)",
                db["prac"][SHARMA], db["svc"]["General Consultation"], start,
                start + timedelta(minutes=20),
            )  # fmt: skip
            return start

    start = asyncio.run(book())
    times = [local(x) for x in slots(db, "General Consultation", start.date(), SHARMA)]
    assert times[0] == "08:20"  # starts right when the booking ends
    assert not {"08:00", "08:05", "08:10", "08:15"} & set(times)


def test_earliest_and_limit(db):
    cut = datetime(2031, 1, 6, 9, 0, tzinfo=IST)
    s = slots(db, "General Consultation", MONDAY, SHARMA, earliest=cut, limit=3)
    assert [local(x) for x in s] == ["09:00", "09:05", "09:10"]


def test_earliest_after_the_shift_returns_nothing(db):
    late = datetime(2031, 1, 6, 23, 0, tzinfo=IST)  # after Dr. Sharma's shift has ended
    assert slots(db, "General Consultation", MONDAY, SHARMA, earliest=late) == []
