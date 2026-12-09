"""A pool-shaped wrapper pinned to one throwaway schema, for evaluation runs."""

from contextlib import asynccontextmanager

from db.migrate import connect


class SchemaPool:
    """Quacks like asyncpg.Pool for what our code uses. One open connection; every acquire() is
    a short transaction with SET LOCAL search_path, which is pooler-safe on Neon.

    `broken = True` makes acquire() fail like a dropped connection (fault injection).
    """

    def __init__(self, schema: str):
        self.schema, self.broken, self._conn = schema, False, None

    @asynccontextmanager
    async def _session(self):
        if self._conn is None or self._conn.is_closed():  # Neon drops idle connections (D-072)
            self._conn = await connect()
        async with self._conn.transaction():
            await self._conn.execute(f'SET LOCAL search_path TO "{self.schema}", public')
            yield self._conn

    @asynccontextmanager
    async def acquire(self, timeout=None):
        if self.broken:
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

    async def execute(self, *args, **kwargs):
        return await self._one("execute", *args, **kwargs)

    async def close(self):
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
