"""The front desk's view of callback requests (D-081). Phones are masked unless --full is given
to the person who will actually make the call; caller words are never stored, only a topic.

    uv run python scripts/callbacks.py              # open requests, oldest first
    uv run python scripts/callbacks.py --done 12    # mark request 12 as called back
"""

import argparse
import asyncio
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from db.migrate import connect  # noqa: E402
from tools.keys import mask_phone  # noqa: E402

OPEN_SQL = (
    "SELECT id, created_at, caller_name, phone, topic FROM callback_requests"
    " WHERE status = 'open' ORDER BY created_at"
)
DONE_SQL = (
    "UPDATE callback_requests SET status = 'done' WHERE id = $1 AND status = 'open' RETURNING id"
)


def line(row, full: bool) -> str:
    phone = row["phone"] if full else mask_phone(row["phone"])
    when = row["created_at"].astimezone().strftime("%Y-%m-%d %H:%M")
    return f"#{row['id']:<5} {when}  {row['topic']:<17} {row['caller_name']:<20} {phone}"


async def main(done: int | None, full: bool) -> None:
    conn = await connect()
    try:
        if done is not None:
            ok = await conn.fetchval(DONE_SQL, done)
            print(f"request #{done} marked done" if ok else f"no open request #{done}")
            return
        rows = await conn.fetch(OPEN_SQL)
        print(f"{len(rows)} open callback request(s)")
        for r in rows:
            print(line(r, full))
    finally:
        await conn.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--done", type=int, help="mark this request as called back")
    ap.add_argument("--full", action="store_true", help="show full phone numbers")
    a = ap.parse_args()
    asyncio.run(main(a.done, a.full))
