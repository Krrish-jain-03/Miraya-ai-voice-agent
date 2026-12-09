"""The eval pool must survive Neon dropping its single connection (D-072): a closed connection
used to crash a whole 80-scenario run with `connection is closed`."""

import asyncio
from contextlib import asynccontextmanager

from evals import pool as pool_module
from evals.pool import SchemaPool


class FakeConn:
    def __init__(self, name):
        self.name, self.closed, self.queries = name, False, []

    def is_closed(self):
        return self.closed

    @asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, sql, *args):
        self.queries.append(sql)

    async def fetchval(self, sql, *args):
        self.queries.append(sql)
        return self.name

    async def close(self):
        self.closed = True


def test_a_dropped_connection_is_replaced_not_reused(monkeypatch):
    made = []

    async def fake_connect():
        made.append(FakeConn(f"conn{len(made) + 1}"))
        return made[-1]

    monkeypatch.setattr(pool_module, "connect", fake_connect)

    async def go():
        pool = SchemaPool("eval_x")
        first = await pool.fetchval("select 1")
        made[0].closed = True  # Neon closes the idle connection
        second = await pool.fetchval("select 1")
        third = await pool.fetchval("select 1")  # healthy again: no needless reconnect
        return first, second, third

    assert asyncio.run(go()) == ("conn1", "conn2", "conn2")
    assert len(made) == 2
    assert any('SET LOCAL search_path TO "eval_x"' in q for q in made[1].queries)  # still pinned


def test_a_healthy_connection_is_reused(monkeypatch):
    made = []

    async def fake_connect():
        made.append(FakeConn("only"))
        return made[-1]

    monkeypatch.setattr(pool_module, "connect", fake_connect)

    async def go():
        pool = SchemaPool("eval_x")
        for _ in range(3):
            await pool.fetchval("select 1")

    asyncio.run(go())
    assert len(made) == 1
