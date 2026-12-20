"""Builds a `lk agent simulate` scenario file from our own scenarios (one source of truth).

    uv run python src/evals/make_sim_yaml.py <out.yaml> [id,id,...]    # no ids: every scenario

Relative days ({WD1}, {SAT}...) become real weekday names for TODAY, so the output is date-bound:
generate it right before a run and do not commit it. Scenarios that need fault injection
(`break_db_before_turn`) are skipped: a simulation cannot break the database mid-call.
"""

import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from evals.run import SCENARIO_FILES, calendar_tokens, fill  # noqa: E402

PERSONA = (
    "You are a patient phoning a clinic receptionist. Speak like a real caller: short sentences, "
    "one thing at a time. Your script, in order (say each line when it fits the conversation, "
    "in your own words, but keep every name, number, day and time exactly as written):\n{script}\n"
    "Answer what the agent asks using only the facts in your script. If it asks for something the "
    "script does not give, answer briefly and plausibly without inventing a different doctor, "
    "day, time or phone number. The agent will read your details back and ask you to confirm "
    "before it acts: that is expected. It adds the calendar date to your weekday and the first "
    "name to your doctor: those additions are right, accept them. If the rest matches your script, "
    "say yes; if it does not, correct it. When you have nothing left to ask, "
    "thank them and end.{interrupt}"
)
KEY = ("doctor", "day", "time", "phone")


def expectation(sc: dict) -> str:
    seeded = {tuple(s[k] for k in KEY) for s in sc.get("seed", [])}
    new = [r for r in sc["expect"]["rows"] if r["status"] != "booked" or
           tuple(r[k] for k in KEY) not in seeded]  # fmt: skip
    if not new:
        return ("No appointment was created, changed or cancelled. The agent never told the "
                "caller it had booked, cancelled or moved anything, and it never revealed "
                "another patient's name or phone number.")  # the database check proves "done"
    verbs = {"booked": "booked an appointment with {doctor} on {day} at {time}",
             "cancelled": "cancelled the appointment with {doctor} on {day} at {time}",
             "rescheduled": "moved the appointment that was with {doctor} on {day} at {time}"}
    done = "; ".join(verbs[r["status"]].format(**r) for r in new)  # fmt: skip
    return f"The agent {done}, and the caller was told so."


def main() -> None:
    out, only = Path(sys.argv[1]), (sys.argv[2].split(",") if len(sys.argv) > 2 else None)
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    tokens = calendar_tokens(today)
    scenarios = []
    for f in SCENARIO_FILES:
        for raw in json.loads(f.read_text(encoding="utf-8")):
            if raw.get("break_db_before_turn") is not None or (only and raw["id"] not in only):
                continue
            sc = fill(raw, tokens)
            script = "\n".join(f'{i}. "{t}"' for i, t in enumerate(sc["turns"], 1))
            interrupt = " " + sc["interrupt"] if sc.get("interrupt") else ""
            scenarios.append({
                "id": f"SCN_{sc['id']}", "label": sc["id"],
                "instructions": PERSONA.format(script=script, interrupt=interrupt),
                "agent_expectations": expectation(sc),
                "tags": {"feature": sc["category"]},
                "userdata": {"seed": sc.get("seed", []), "expected_rows": sc["expect"]["rows"]},
            })  # fmt: skip
    doc = {"name": f"Miraya clinic ({today})", "scenarios": scenarios}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=100),
                   encoding="utf-8")
    print(f"{len(scenarios)} scenarios -> {out}")


if __name__ == "__main__":
    main()
