"""Load seed_data.json (pure data) into Postgres. Usage: uv run python src/db/seed.py [schema]."""

import asyncio
import json
import sys
from datetime import time
from pathlib import Path

import asyncpg

sys.path.insert(0, str(Path(__file__).parents[1]))  # makes `db` importable when run as a script
from db.migrate import SAFE_NAME, connect, migrate  # noqa: E402

SEED_FILE = Path(__file__).with_name("seed_data.json")


async def load_seed(conn: asyncpg.Connection, data: dict) -> int:
    """Insert clinics from `data`; skip any clinic whose name already exists. Returns count added.

    Call inside a transaction with search_path set. A typo in a service name raises KeyError,
    which aborts the whole transaction: seed data fails loudly, never half-loads.
    """
    added = 0
    for clinic in data["clinics"]:
        if await conn.fetchval("SELECT 1 FROM clinics WHERE name = $1", clinic["name"]):
            continue
        cid = await conn.fetchval(
            "INSERT INTO clinics (name, timezone, slot_step_minutes, policy_note)"
            " VALUES ($1, $2, $3, $4) RETURNING id",
            clinic["name"], clinic["timezone"], clinic.get("slot_step_minutes", 15),
            clinic.get("policy_note"),
        )  # fmt: skip
        service_ids = {}
        for s in clinic["services"]:
            service_ids[s["name"]] = await conn.fetchval(
                "INSERT INTO services (clinic_id, name, duration_minutes, fee_inr, conditions)"
                " VALUES ($1, $2, $3, $4, $5) RETURNING id",
                cid, s["name"], s["duration_minutes"], s.get("fee_inr"), s.get("conditions", []),
            )  # fmt: skip
        for p in clinic["practitioners"]:
            pid = await conn.fetchval(
                "INSERT INTO practitioners (clinic_id, name, specialty, qualifications, pronouns)"
                " VALUES ($1, $2, $3, $4, $5) RETURNING id",
                cid, p["name"], p["specialty"], p.get("qualifications"), p.get("pronouns"),
            )  # fmt: skip
            for name in p["services"]:
                await conn.execute(
                    "INSERT INTO practitioner_services VALUES ($1, $2)", pid, service_ids[name]
                )
            for h in p["hours"]:
                for weekday in h["weekdays"]:
                    await conn.execute(
                        "INSERT INTO doctor_schedules VALUES ($1, $2, $3, $4)",
                        pid, weekday, time.fromisoformat(h["start"]), time.fromisoformat(h["end"]),
                    )  # fmt: skip
        added += 1
    return added


async def main(schema: str) -> None:
    if not SAFE_NAME.match(schema):
        raise ValueError(f"unsafe schema name: {schema!r}")
    conn = await connect()
    try:
        if await conn.fetchval("SELECT to_regclass($1)", f'"{schema}".clinics') is None:
            await migrate(conn, schema)
        async with conn.transaction():
            await conn.execute(f'SET LOCAL search_path TO "{schema}", public')
            added = await load_seed(conn, json.loads(SEED_FILE.read_text(encoding="utf-8")))
        print(f"seeded {added} clinic(s) into '{schema}'")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "public"))
