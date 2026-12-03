"""Seed data tests: a no-DB sanity check, plus a real-DB load into a throwaway schema."""

import asyncio
import json
import os
import uuid

import pytest
from dbutil import FIXTURE_SEED as SEED_FILE
from dotenv import load_dotenv

from db.migrate import connect, migrate
from db.seed import load_seed

DATA = json.loads(SEED_FILE.read_text(encoding="utf-8"))
CLINIC = DATA["clinics"][0]


def test_seed_data_is_internally_consistent():
    service_names = {s["name"] for s in CLINIC["services"]}
    assert len(CLINIC["practitioners"]) == 3
    for p in CLINIC["practitioners"]:
        assert set(p["services"]) <= service_names  # no doctor offers an undefined service
    # Shifts must differ: morning, afternoon, evening (distinct start times).
    starts = {p["hours"][0]["start"] for p in CLINIC["practitioners"]}
    assert len(starts) == 3


@pytest.fixture(scope="module")
def loaded_schema():
    load_dotenv()
    url = os.environ.get("DATABASE_URL", "")
    if not url or "user:password@host" in url:
        pytest.skip("DATABASE_URL not configured")
    schema = f"test_{uuid.uuid4().hex[:10]}"

    async def run(sql_fn):
        conn = await connect()
        try:
            return await sql_fn(conn)
        finally:
            await conn.close()

    async def setup(conn):
        await migrate(conn, schema)
        async with conn.transaction():
            await conn.execute(f'SET LOCAL search_path TO "{schema}", public')
            return await load_seed(conn, DATA), await load_seed(conn, DATA)  # 2nd = re-run

    first_second = asyncio.run(run(setup))
    yield schema, first_second, run
    asyncio.run(run(lambda c: c.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')))


def test_load_is_idempotent(loaded_schema):
    _, (first, second), _ = loaded_schema
    assert (first, second) == (1, 0)  # re-running never duplicates a clinic


def test_who_can_do_an_ultrasound_comes_from_data(loaded_schema):
    schema, _, run = loaded_schema

    async def query(conn):
        async with conn.transaction():
            await conn.execute(f'SET LOCAL search_path TO "{schema}", public')
            return await conn.fetch(
                "SELECT p.name, min(h.start_time) AS start FROM practitioners p"
                " JOIN practitioner_services ps ON ps.practitioner_id = p.id"
                " JOIN services s ON s.id = ps.service_id AND s.name = 'Ultrasound'"
                " JOIN doctor_schedules h ON h.practitioner_id = p.id GROUP BY p.name"
            )

    rows = asyncio.run(run(query))
    assert [r["name"] for r in rows] == ["Dr. Rohan Mehta"]
    assert rows[0]["start"].hour == 12
