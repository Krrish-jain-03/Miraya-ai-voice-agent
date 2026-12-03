"""Shared helpers for real-DB tests: a throwaway, seeded schema per test module."""

import asyncio
import json
import os
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from dotenv import load_dotenv

from db.migrate import connect, migrate
from db.seed import load_seed

FIXTURE_SEED = Path(__file__).with_name("fixtures") / "sunrise_seed.json"  # not the live clinic


@asynccontextmanager
async def tx(schema: str):
    """Fresh connection + transaction pinned to `schema` (SET LOCAL is pooler-safe)."""
    conn = await connect()
    try:
        async with conn.transaction():
            await conn.execute(f'SET LOCAL search_path TO "{schema}", public')
            yield conn
    finally:
        await conn.close()


async def _create(schema: str, seed: Path) -> dict:
    conn = await connect()
    try:
        await migrate(conn, schema)
    finally:
        await conn.close()
    async with tx(schema) as c:
        await load_seed(c, json.loads(seed.read_text(encoding="utf-8")))
        rows = await c.fetch("SELECT id, name FROM practitioners")
        svcs = await c.fetch("SELECT id, name FROM services")
    return {
        "schema": schema,
        "prac": {r["name"]: r["id"] for r in rows},
        "svc": {r["name"]: r["id"] for r in svcs},
    }


def seeded_schema(seed: Path = FIXTURE_SEED):
    """Generator for use inside a module-scoped fixture: yields ids, drops the schema after."""
    load_dotenv()
    url = os.environ.get("DATABASE_URL", "")
    if not url or "user:password@host" in url:
        pytest.skip("DATABASE_URL not configured")
    schema = f"test_{uuid.uuid4().hex[:10]}"
    info = asyncio.run(_create(schema, seed))
    yield info

    async def drop():
        conn = await connect()
        try:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        finally:
            await conn.close()

    asyncio.run(drop())


class FakePool:
    """Quacks like asyncpg.Pool for what our code uses, pinned to one throwaway schema.

    Keeps ONE connection open (connecting costs about 2 s to Singapore). Each acquire() is its
    own short transaction with SET LOCAL, like tx(). fail_first=N makes the first N acquire()
    calls fail like a dropped connection; fail_always never connects. Call close() when done.
    """

    def __init__(self, schema: str, fail_first: int = 0, fail_always: bool = False):
        self.schema, self.fail_first, self.fail_always = schema, fail_first, fail_always
        self._conn = None

    @asynccontextmanager
    async def _session(self):
        if self._conn is None:
            self._conn = await connect()
        async with self._conn.transaction():
            await self._conn.execute(f'SET LOCAL search_path TO "{self.schema}", public')
            yield self._conn

    @asynccontextmanager
    async def acquire(self, timeout=None):
        if self.fail_always or self.fail_first > 0:
            self.fail_first -= 1
            raise OSError("connection lost")
        async with self._session() as conn:
            yield conn

    async def _one(self, method, *args, **kwargs):
        async with self._session() as conn:
            return await getattr(conn, method)(*args, **kwargs)

    async def fetch(self, *args, **kwargs):
        return await self._one("fetch", *args, **kwargs)

    async def fetchrow(self, *args, **kwargs):
        return await self._one("fetchrow", *args, **kwargs)

    async def fetchval(self, *args, **kwargs):
        return await self._one("fetchval", *args, **kwargs)

    async def close(self):
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
