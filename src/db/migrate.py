"""Apply schema.sql into a Postgres schema. Usage: uv run python src/db/migrate.py [schema]."""

import asyncio
import os
import re
import sys
from pathlib import Path

import asyncpg
from dotenv import load_dotenv

SCHEMA_SQL = Path(__file__).with_name("schema.sql")
SAFE_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def clean_url(url: str) -> str:
    """asyncpg rejects Neon's channel_binding param; the connection stays TLS-encrypted."""
    return re.sub(r"[&?]channel_binding=\w+", "", url)


async def connect(timeout: float = 15) -> asyncpg.Connection:
    load_dotenv()
    # statement_cache_size=0: Neon's pooler is PgBouncer in transaction mode, which breaks
    # asyncpg's server-side prepared statements.
    return await asyncpg.connect(
        clean_url(os.environ["DATABASE_URL"]), timeout=timeout, statement_cache_size=0
    )


async def migrate(conn: asyncpg.Connection, schema: str = "public") -> None:
    if not SAFE_NAME.match(schema):  # schema names can't be bound parameters, so validate
        raise ValueError(f"unsafe schema name: {schema!r}")
    async with conn.transaction():  # all-or-nothing: a failure leaves no half-built schema
        await conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
        # SET LOCAL lives only inside this transaction, so it is safe behind a pooler.
        await conn.execute(f'SET LOCAL search_path TO "{schema}", public')
        await conn.execute(SCHEMA_SQL.read_text(encoding="utf-8"))


async def main(schema: str) -> None:
    conn = await connect()
    try:
        await migrate(conn, schema)
        print(f"schema '{schema}' migrated")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "public"))
