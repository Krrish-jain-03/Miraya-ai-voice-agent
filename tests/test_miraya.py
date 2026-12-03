"""The live clinic's seed (Miraya Clinic) loaded into a throwaway schema: windows, fees, rules.

Everything here is derived from rows in doctor_schedules. No test or code path names a shift.
"""

import asyncio
from datetime import date

import pytest
from dbutil import seeded_schema, tx

from db.seed import SEED_FILE
from tools.actions import prepare_booking
from tools.booking import find_free_slots
from tools.lookup import availability_text, load_clinic, say_time

MON, SAT, SUN = date(2031, 1, 6), date(2031, 1, 11), date(2031, 1, 12)
PHONE = "9876543210"
DENTAL, SKIN, HAIR = "Dental Consultation", "Skin Consultation", "Hair Consultation"


@pytest.fixture(scope="module")
def db():
    yield from seeded_schema(SEED_FILE)


def run(db, fn):
    async def go():
        async with tx(db["schema"]) as c:
            return await fn(c, await load_clinic(c))

    return asyncio.run(go())


def times_by_doctor(db, service, day):
    async def fn(c, clinic):
        slots = await find_free_slots(c, clinic.services[service][0], day)
        out: dict[str, list[str]] = {}
        for s in slots:
            when = say_time(s.start.astimezone(_tz(clinic)))
            out.setdefault(s.practitioner_name, []).append(when)
        return out

    return run(db, fn)


def _tz(clinic):
    from zoneinfo import ZoneInfo

    return ZoneInfo(clinic.timezone)


def test_the_clinic_facts_load_from_rows(db):
    clinic = run(db, _ident)
    assert clinic.name == "Miraya Clinic" and clinic.timezone == "Asia/Kolkata"
    assert clinic.fees == {DENTAL: 500, SKIN: 400, HAIR: 300}
    assert "toothache" in clinic.conditions[DENTAL] and "hair fall" in clinic.conditions[HAIR]
    assert clinic.pronouns["Dr. Priya Joshi"] == "she/her"
    assert "Procedures" in clinic.policy_note and "closed on Sundays" in clinic.policy_note
    assert {s: m for s, (_, m) in clinic.services.items()} == {DENTAL: 15, SKIN: 15, HAIR: 15}


async def _ident(c, clinic):
    return clinic


def test_dental_morning_is_joshi_only_and_ends_with_the_last_slot_at_1345(db):
    t = times_by_doctor(db, DENTAL, MON)
    assert t["Dr. Priya Joshi"][0] == "10:00 AM" and t["Dr. Priya Joshi"][-1] == "1:45 PM"
    assert len(t["Dr. Priya Joshi"]) == 16  # 10:00 to 13:45, every 15 minutes
    assert t["Dr. Rohan Sharma"][0] == "5:00 PM" and t["Dr. Rohan Sharma"][-1] == "7:45 PM"


def test_nobody_works_the_midday_break(db):
    for service in (DENTAL, SKIN, HAIR):
        for times in times_by_doctor(db, service, MON).values():
            assert not [t for t in times if t.endswith("PM") and 2 <= int(t.split(":")[0]) <= 4]
            assert "2:00 PM" not in times and "4:45 PM" not in times


def test_skin_has_two_windows_and_hair_is_evening_only(db):
    skin = times_by_doctor(db, SKIN, SAT)["Dr. Ananya Singh"]
    assert skin[0] == "12:00 PM" and "1:45 PM" in skin and "2:00 PM" not in skin
    assert "5:00 PM" in skin and skin[-1] == "7:45 PM"
    hair = times_by_doctor(db, HAIR, SAT)["Dr. Varun Kumar"]
    assert hair[0] == "5:00 PM" and hair[-1] == "7:45 PM"


def test_the_clinic_is_closed_on_sunday_and_the_next_free_day_is_offered(db):
    assert times_by_doctor(db, DENTAL, SUN) == {}
    text = run(db, lambda c, k: availability_text(c, k, DENTAL, SUN))
    assert "No free Dental Consultation times on Sunday 12 January" in text
    assert "The next day with free times is Monday 13 January" in text


def test_slots_are_on_the_15_minute_grid_so_10_05_is_not_a_time(db):
    async def fn(c, clinic):
        with pytest.raises(ValueError, match="not free"):
            await prepare_booking(c, clinic, DENTAL, "joshi", MON, "10:05", "Asha", PHONE)
        p = await prepare_booking(c, clinic, DENTAL, "joshi", MON, "10:15", "Asha", PHONE)
        return p.readback

    readback = run(db, fn)
    assert readback.startswith("Dental Consultation with Dr. Priya Joshi")
    assert "rupees" not in readback and "500" not in readback  # the fee is never in the read-back


def test_a_morning_dental_booking_needs_no_doctor_choice(db):
    async def fn(c, clinic):
        p = await prepare_booking(c, clinic, DENTAL, None, MON, "11:00", "Asha Rao", "9876543210")
        return p.readback

    assert "Dr. Priya Joshi" in run(db, fn)  # Rohan works evenings, so only one is free at 11
