"""The seed is idempotent and data-driven: running it twice changes nothing, and editing the
JSON then re-running updates fees, tags and hours in place without touching appointments."""

import asyncio
import copy
import json
import os
import uuid

import pytest
from dotenv import load_dotenv

from db.migrate import connect, migrate
from db.seed import SEED_FILE, load_seed

DATA = json.loads(SEED_FILE.read_text(encoding="utf-8"))


def test_seed_data_matches_the_clinic_specification():
    clinic = DATA["clinics"][0]
    assert clinic["name"] == "Miraya Clinic" and clinic["timezone"] == "Asia/Kolkata"
    assert (clinic["window_days"], clinic["min_lead_minutes"]) == (30, 15)
    docs = {d["name"]: d for d in clinic["doctors"]}
    assert list(docs) == ["Dr. Priya Joshi", "Dr. Rohan Sharma", "Dr. Ananya Singh",
                          "Dr. Varun Kumar"]  # fmt: skip
    assert {n: (d["specialty"], d["consultation_fee_inr"]) for n, d in docs.items()} == {
        "Dr. Priya Joshi": ("Dental", 500), "Dr. Rohan Sharma": ("Dental", 500),
        "Dr. Ananya Singh": ("Skin", 400), "Dr. Varun Kumar": ("Hair", 300),
    }  # fmt: skip
    for d in docs.values():  # Monday to Saturday only: weekday 6 (Sunday) appears nowhere
        assert all(set(h["weekdays"]) == {0, 1, 2, 3, 4, 5} for h in d["hours"])
    shifts = {n: [(h["start"], h["end"]) for h in d["hours"]] for n, d in docs.items()}
    assert shifts == {
        "Dr. Priya Joshi": [("10:00", "14:00")], "Dr. Rohan Sharma": [("17:00", "20:00")],
        "Dr. Ananya Singh": [("12:00", "14:00"), ("17:00", "20:00")],
        "Dr. Varun Kumar": [("17:00", "20:00")],
    }  # fmt: skip
    assert "dandruff" in docs["Dr. Varun Kumar"]["treated_conditions"]
    assert "acne" in docs["Dr. Ananya Singh"]["treated_conditions"]
    tags: dict[str, set[str]] = {}
    for d in docs.values():
        tags.setdefault(d["specialty"], set()).update(t.lower() for t in d["treated_conditions"])
    # No tag routes to two specialties, except on purpose: "itch" can be skin or scalp, so the
    # tie makes the agent ask which (D-053). D-061 grew the lists; this keeps them apart.
    assert tags["Hair"] & tags["Skin"] == {"itch"}
    assert not tags["Dental"] & (tags["Hair"] | tags["Skin"])


@pytest.fixture(scope="module")
def schema():
    load_dotenv()
    url = os.environ.get("DATABASE_URL", "")
    if not url or "user:password@host" in url:
        pytest.skip("DATABASE_URL not configured")
    name = f"test_{uuid.uuid4().hex[:10]}"

    async def setup():
        conn = await connect()
        try:
            await migrate(conn, name)
        finally:
            await conn.close()

    asyncio.run(setup())
    yield name

    async def drop():
        conn = await connect()
        try:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')
        finally:
            await conn.close()

    asyncio.run(drop())


def seed_twice(schema, first, second):
    async def go():
        conn = await connect()
        try:
            async with conn.transaction():
                await conn.execute(f'SET LOCAL search_path TO "{schema}", public')
                added = [await load_seed(conn, first), await load_seed(conn, second)]
                counts = {
                    t: await conn.fetchval(f"SELECT count(*) FROM {t}")
                    for t in ("clinics", "doctors", "doctor_schedules", "schedule_exceptions")
                }
                fee = await conn.fetchval("SELECT consultation_fee_inr FROM doctors"
                                          " WHERE name = 'Dr. Priya Joshi'")  # fmt: skip
                return added, counts, fee
        finally:
            await conn.close()

    return asyncio.run(go())


def test_loading_the_seed_twice_creates_everything_once(schema):
    # The real seed has no closures; one is added so the exception insert is proven idempotent too.
    data = copy.deepcopy(DATA)
    closure = {"doctor": None, "date": "2031-01-15", "reason": "T: Closed"}
    data["clinics"][0]["exceptions"] = [closure]
    added, counts, fee = seed_twice(schema, data, data)
    assert added == [1, 0]
    assert counts == {"clinics": 1, "doctors": 4, "doctor_schedules": 30, "schedule_exceptions": 1}
    assert fee == 500


def test_editing_the_seed_updates_rows_in_place(schema):
    changed = copy.deepcopy(DATA)
    changed["clinics"][0]["doctors"][0]["consultation_fee_inr"] = 650
    changed["clinics"][0]["doctors"][3]["treated_conditions"].append("test tag")
    added, counts, fee = seed_twice(schema, changed, changed)
    assert added == [0, 0] and counts["doctors"] == 4 and fee == 650
    seed_twice(schema, DATA, DATA)  # put it back for any later test
