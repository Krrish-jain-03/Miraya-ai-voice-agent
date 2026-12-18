"""Wipe the clinic tables in a schema and load the seed again. DESTROYS ALL DATA in them.

Usage: uv run python src/db/reset.py --yes [schema]. Development only: it deletes every
appointment. The flag exists so it can never run by accident.
"""

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))  # makes `db` importable when run as a script
from db.migrate import SAFE_NAME, connect, migrate  # noqa: E402
from db.seed import SEED_FILE, load_seed  # noqa: E402

TABLES = (  # the old (Sunrise/Miraya v1) names too, so any earlier layout is cleared
    "callback_requests", "idempotency_keys", "appointments", "patients", "schedule_exceptions",
    "doctor_schedules",
    "practitioner_hours", "practitioner_services", "services", "practitioners", "doctors",
    "clinics",
)  # fmt: skip


async def main(schema: str) -> None:
    if not SAFE_NAME.match(schema):
        raise ValueError(f"unsafe schema name: {schema!r}")
    conn = await connect()
    try:
        async with conn.transaction():
            for table in TABLES:  # CASCADE also drops the old constraints that point at them
                await conn.execute(f'DROP TABLE IF EXISTS "{schema}"."{table}" CASCADE')
            await conn.execute(f'DROP FUNCTION IF EXISTS "{schema}".appointments_inside_shift()')
        await migrate(conn, schema)
        async with conn.transaction():
            await conn.execute(f'SET LOCAL search_path TO "{schema}", public')
            added = await load_seed(conn, json.loads(SEED_FILE.read_text(encoding="utf-8")))
        print(f"reset '{schema}': dropped all clinic data, seeded {added} clinic(s)")
    finally:
        await conn.close()


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--yes"]
    if "--yes" not in sys.argv:
        sys.exit("refusing: this deletes every appointment. Re-run with --yes.")
    asyncio.run(main(args[0] if args else "public"))
