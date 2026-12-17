"""Load seed_data.json (pure data) into Postgres. Usage: uv run python src/db/seed.py [schema].

Idempotent: every row is keyed by its natural key (clinic name, doctor name, schedule window)
and upserted, so running it twice changes nothing, and editing the JSON then re-running updates
fees, conditions and hours in place without touching appointments.
"""

import asyncio
import json
import sys
from datetime import date, time
from pathlib import Path

import asyncpg

sys.path.insert(0, str(Path(__file__).parents[1]))  # makes `db` importable when run as a script
from db.migrate import SAFE_NAME, connect, migrate  # noqa: E402

SEED_FILE = Path(__file__).with_name("seed_data.json")


def closed_dates(data: dict) -> frozenset[date]:
    """Every date with a closure or a doctor's leave in `data`. Test and evaluation day pickers
    avoid these, so a holiday in the seed cannot fail a run that depends on the calendar."""
    return frozenset(
        date.fromisoformat(e["date"]) for c in data["clinics"] for e in c.get("exceptions", [])
    )


async def load_seed(conn: asyncpg.Connection, data: dict) -> int:
    """Upsert the clinics in `data`. Returns how many clinics were NEW.

    Call inside a transaction with search_path set. A malformed row raises, which aborts the
    whole transaction: seed data fails loudly, never half-loads.
    """
    added = 0
    for clinic in data["clinics"]:
        row = await conn.fetchrow("SELECT id FROM clinics WHERE name = $1", clinic["name"])
        if row is None:
            added += 1
            cid = await conn.fetchval(
                "INSERT INTO clinics (name, timezone, policy_note, window_days, min_lead_minutes)"
                " VALUES ($1, $2, $3, $4, $5) RETURNING id",
                clinic["name"], clinic["timezone"], clinic.get("policy_note"),
                clinic.get("window_days", 30), clinic.get("min_lead_minutes", 15),
            )  # fmt: skip
        else:
            cid = row["id"]
            await conn.execute(
                "UPDATE clinics SET timezone = $2, policy_note = $3, window_days = $4,"
                " min_lead_minutes = $5 WHERE id = $1",
                cid, clinic["timezone"], clinic.get("policy_note"),
                clinic.get("window_days", 30), clinic.get("min_lead_minutes", 15),
            )  # fmt: skip
        ids = {}
        for d in clinic["doctors"]:
            ids[d["name"]] = await conn.fetchval(
                "INSERT INTO doctors (clinic_id, name, specialty, qualifications, pronouns,"
                " consultation_fee_inr, treated_conditions) VALUES ($1, $2, $3, $4, $5, $6, $7)"
                " ON CONFLICT (clinic_id, name) DO UPDATE SET specialty = EXCLUDED.specialty,"
                " qualifications = EXCLUDED.qualifications, pronouns = EXCLUDED.pronouns,"
                " consultation_fee_inr = EXCLUDED.consultation_fee_inr,"
                " treated_conditions = EXCLUDED.treated_conditions RETURNING id",
                cid, d["name"], d["specialty"], d.get("qualifications"), d.get("pronouns"),
                d["consultation_fee_inr"], d.get("treated_conditions", []),
            )  # fmt: skip
            # D-075: one batched call for all of the doctor's windows (30 rows were 30+ round trips
            # to Neon: about 6 s, which made a simulated call's greeting arrive after 10 s).
            await conn.executemany(
                "INSERT INTO doctor_schedules VALUES ($1, $2, $3, $4)"
                " ON CONFLICT (doctor_id, weekday, start_time)"
                " DO UPDATE SET end_time = EXCLUDED.end_time",
                [(ids[d["name"]], weekday, time.fromisoformat(h["start"]),
                  time.fromisoformat(h["end"]))
                 for h in d["hours"] for weekday in h["weekdays"]],
            )  # fmt: skip
        for e in clinic.get("exceptions", []):
            who = ids[e["doctor"]] if e.get("doctor") else None
            start = time.fromisoformat(e["start"]) if e.get("start") else None
            end = time.fromisoformat(e["end"]) if e.get("end") else None
            when = date.fromisoformat(e["date"])
            await conn.execute(
                "INSERT INTO schedule_exceptions (clinic_id, doctor_id, exception_date,"
                " start_time, end_time, reason) SELECT $1, $2, $3, $4, $5, $6 WHERE NOT EXISTS ("
                " SELECT 1 FROM schedule_exceptions WHERE clinic_id = $1"
                " AND doctor_id IS NOT DISTINCT FROM $2 AND exception_date = $3"
                " AND start_time IS NOT DISTINCT FROM $4)",
                cid, who, when, start, end, e["reason"],
            )  # fmt: skip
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
        print(f"seeded {added} new clinic(s) into '{schema}'")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "public"))
