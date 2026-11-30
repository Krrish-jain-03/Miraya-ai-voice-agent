"""Schema tests against the REAL Neon database, inside a throwaway schema dropped afterwards."""

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
from dotenv import load_dotenv

from db.migrate import connect, migrate

INSERT_APPT = (
    "INSERT INTO appointments (practitioner_id, service_id, patient_name, patient_phone,"
    " start_time, end_time) VALUES ($1, $2, 'Test Patient', '+919876543210', $3, $4)"
)


@asynccontextmanager
async def tx(schema: str):
    """Fresh connection + transaction pinned to the test schema (SET LOCAL is pooler-safe)."""
    conn = await connect()
    try:
        async with conn.transaction():
            await conn.execute(f'SET LOCAL search_path TO "{schema}", public')
            yield conn
    finally:
        await conn.close()


async def _setup(schema: str) -> dict:
    conn = await connect()
    try:
        await migrate(conn, schema)
    finally:
        await conn.close()
    async with tx(schema) as c:
        clinic = await c.fetchval("INSERT INTO clinics (name) VALUES ('Test Clinic') RETURNING id")
        prac = await c.fetchval(
            "INSERT INTO practitioners (clinic_id, name, specialty) VALUES ($1, 'Dr T', 'dental')"
            " RETURNING id",
            clinic,
        )
        svc = await c.fetchval(
            "INSERT INTO services (clinic_id, name, duration_minutes) VALUES ($1, 'Checkup', 30)"
            " RETURNING id",
            clinic,
        )
        await c.execute("INSERT INTO practitioner_services VALUES ($1, $2)", prac, svc)
    return {"schema": schema, "prac": prac, "svc": svc}


async def _teardown(schema: str) -> None:
    conn = await connect()
    try:
        await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    finally:
        await conn.close()


@pytest.fixture(scope="module")
def db():
    load_dotenv()
    url = os.environ.get("DATABASE_URL", "")
    if not url or "user:password@host" in url:
        pytest.skip("DATABASE_URL not configured")
    schema = f"test_{uuid.uuid4().hex[:10]}"
    info = asyncio.run(_setup(schema))
    yield info
    asyncio.run(_teardown(schema))


def slot(day: int, minute: int = 0, length: int = 30) -> tuple[datetime, datetime]:
    """Each test uses its own day so tests never collide on the shared schema."""
    start = datetime(2031, 1, day, 9, 0, tzinfo=UTC) + timedelta(minutes=minute)
    return start, start + timedelta(minutes=length)


async def try_book(db: dict, start: datetime, end: datetime) -> bool:
    try:
        async with tx(db["schema"]) as c:
            await c.execute(INSERT_APPT, db["prac"], db["svc"], start, end)
        return True
    except asyncpg.ExclusionViolationError:
        return False


def test_20_concurrent_bookings_exactly_one_wins(db):
    start, end = slot(day=1)

    async def race() -> list[bool]:
        return await asyncio.gather(*(try_book(db, start, end) for _ in range(20)))

    results = asyncio.run(race())
    assert results.count(True) == 1 and results.count(False) == 19


def test_overlap_rejected_but_back_to_back_allowed(db):
    async def scenario() -> list[bool]:
        a = await try_book(db, *slot(2, 0))  # 09:00-09:30
        b = await try_book(db, *slot(2, 15))  # 09:15-09:45 overlaps a
        c = await try_book(db, *slot(2, 30))  # 09:30-10:00 starts exactly when a ends
        return [a, b, c]

    assert asyncio.run(scenario()) == [True, False, True]


def test_cancel_frees_the_slot(db):
    async def scenario() -> list[bool]:
        first = await try_book(db, *slot(3))
        async with tx(db["schema"]) as c:
            await c.execute(
                "UPDATE appointments SET status = 'cancelled' WHERE start_time = $1", slot(3)[0]
            )
        return [first, await try_book(db, *slot(3))]

    assert asyncio.run(scenario()) == [True, True]


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"phone": "12345"}, asyncpg.CheckViolationError),  # not E.164
        ({"svc": 999_999}, asyncpg.ForeignKeyViolationError),  # service not offered by practitioner
    ],
)
def test_invalid_rows_rejected(db, overrides, error):
    async def attempt() -> None:
        async with tx(db["schema"]) as c:
            start, end = slot(4)
            await c.execute(
                INSERT_APPT.replace("'+919876543210'", "$5"),
                db["prac"], overrides.get("svc", db["svc"]), start, end,
                overrides.get("phone", "+919876543210"),
            )  # fmt: skip

    with pytest.raises(error):
        asyncio.run(attempt())


def test_duplicate_idempotency_key_rolls_back_whole_transaction(db):
    key = f"book:{uuid.uuid4().hex}"

    async def book_with_key(day: int) -> None:
        async with tx(db["schema"]) as c:
            start, end = slot(day)
            sql = INSERT_APPT + " RETURNING id"
            appt = await c.fetchval(sql, db["prac"], db["svc"], start, end)
            await c.execute(
                "INSERT INTO idempotency_keys (key, action, appointment_id)"
                " VALUES ($1, 'book', $2)",
                key,
                appt,
            )

    asyncio.run(book_with_key(5))  # first request succeeds
    with pytest.raises(asyncpg.UniqueViolationError):
        asyncio.run(book_with_key(6))  # retry with the same key must fail...

    async def count_on_day6() -> int:
        async with tx(db["schema"]) as c:
            sql = "SELECT count(*) FROM appointments WHERE start_time = $1"
            return await c.fetchval(sql, slot(6)[0])

    assert asyncio.run(count_on_day6()) == 0  # ...and leave no stray appointment behind
