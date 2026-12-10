"""List (default) or drop (--drop) throwaway eval_*/sim_* schemas left behind by crashed runs.

Run it only when no evaluation or simulation is running: an active run's schema looks the same.
    uv run python scripts/sweep_schemas.py          # dry run, prints what would go
    uv run python scripts/sweep_schemas.py --drop
"""

import asyncio
import re
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from db.migrate import connect  # noqa: E402

THROWAWAY = re.compile(r"^(eval|sim)_[0-9a-f]+$")


def throwaway_only(names: list[str]) -> list[str]:
    """Only names this project's runners create; never `public` or anything else."""
    return sorted(n for n in names if THROWAWAY.fullmatch(n))


async def main(drop: bool) -> None:
    conn = await connect()
    try:
        rows = await conn.fetch("SELECT schema_name FROM information_schema.schemata")
        stale = throwaway_only([r["schema_name"] for r in rows])
        for name in stale:
            if drop:
                await conn.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')
            print(("dropped " if drop else "would drop ") + name)
        print(f"{len(stale)} throwaway schema(s)")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main("--drop" in sys.argv))
