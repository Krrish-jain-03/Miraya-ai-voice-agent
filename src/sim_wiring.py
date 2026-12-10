"""Simulation-only wiring (D-070). Used ONLY when `lk agent simulate` runs the agent.

Under a simulation each scenario gets its own throwaway schema on the same Neon database, seeded
from the scenario's `userdata`, so no synthetic booking ever reaches the real clinic tables. When
the conversation ends, the final rows are compared with the scenario's expected rows and the run
is failed on any difference: the database state decides, not the judge's reading of the chat.
Heavy imports are inside the functions so a production call never loads this code.
"""

import json
import uuid

_RUNS: dict[str, tuple] = {}  # job id -> (pool, clinic, schema)


async def open_simulated_call(sim):
    from db.migrate import connect, migrate
    from db.seed import SEED_FILE, load_seed
    from evals.pool import SchemaPool
    from evals.run import seed_appointments
    from tools.lookup import load_clinic

    schema = f"sim_{uuid.uuid4().hex[:10]}"
    conn = await connect()
    await migrate(conn, schema)
    await conn.close()
    pool = SchemaPool(schema)
    async with pool.acquire() as c:
        await load_seed(c, json.loads(SEED_FILE.read_text(encoding="utf-8")))
    clinic = await load_clinic(pool)
    await seed_appointments(pool, clinic, sim.userdata().get("seed", []))
    _RUNS[sim.simulation_job_id] = (pool, clinic, schema)
    return pool, clinic


async def grade(sim) -> None:
    from db.migrate import connect
    from evals.run import expected_rows, final_rows, stray_names

    pool, clinic, schema = _RUNS.pop(sim.simulation_job_id)
    try:
        spec = sim.userdata().get("expected_rows")
        if spec is not None:  # no expected state: the judge's verdict stands alone
            got, want = await final_rows(pool), expected_rows(clinic, spec)
            if got != want:
                sim.fail(f"database state differs: {len(want - got)} missing, "
                         f"{len(got - want)} unexpected")  # fmt: skip
            elif await stray_names(pool):  # D-075: the rows match but a name holds a field cue
                sim.fail("a patient name holds a field cue (misheard or not cleaned)")
    except Exception as exc:  # a grader that crashed must not pass the run silently
        sim.fail(f"grading crashed: {type(exc).__name__}")
    finally:
        await pool.close()
        conn = await connect()
        await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await conn.close()
