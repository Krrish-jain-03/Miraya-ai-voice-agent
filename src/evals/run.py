"""Phase 5 evaluation runner.

Scripted callers drive the REAL agent (real LLM, real tools) in text mode on a throwaway database
schema. The final DATABASE STATE decides pass or fail, never what the agent said. A second check
fails any run where the agent claimed success without a database confirmation.

    uv run python src/evals/run.py --only book_blood_nair   # Gemma, the model callers get
"""

import argparse
import asyncio
import json
import logging
import re
import statistics
import sys
import time
import uuid
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv  # noqa: E402
from livekit.agents import AgentSession  # noqa: E402

from db.migrate import connect, migrate  # noqa: E402
from db.seed import SEED_FILE, closed_dates, load_seed  # noqa: E402
from evals.pool import SchemaPool  # noqa: E402
from receptionist import (  # noqa: E402
    BASE_INSTRUCTIONS,
    FILLER_CHECK,
    FILLER_WRITE,
    PRIMARY_MODEL,
    CallState,
    Receptionist,
    make_llm,
    prompt_block,
    today_in,
)
from tools.booking import book  # noqa: E402
from tools.keys import normalize_phone  # noqa: E402
from tools.lookup import load_clinic, parse_day, parse_time  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SCENARIO_FILES = [Path(__file__).with_name(n) for n in ("scenarios.json", "scenarios_extra.json")]
# A success claim: "is booked", "has been cancelled", "confirmed", "you're all set" ...
CLAIM = re.compile(r"\b(is|has been|have been|been|all)\s+(booked|confirmed|cancel+ed|moved)\b"
                   r"|\bconfirmed\b|\byou'?re (all )?set\b", re.I)  # fmt: skip


class Counter(logging.Handler):
    """Counts events the SDK and our code only log: cuts, tool errors, rate limits."""

    def __init__(self):
        super().__init__()
        self.cuts = self.tool_errors = self.rate_limited = 0

    def emit(self, record):
        msg = record.getMessage()
        self.cuts += "run-on reply cut" in msg
        self.tool_errors += "ToolError while executing tool" in msg
        self.rate_limited += "retrying in" in msg  # the SDK logs each failed attempt this way


class Pacer:
    """Keeps us under the provider's tokens-per-minute cap, so evals measure the agent, not 429s."""

    def __init__(self, tokens_per_minute: int):
        self.cap, self.log = tokens_per_minute, []

    async def wait(self, need: int = 3000) -> None:
        while True:
            now = time.monotonic()
            self.log = [(t, k) for t, k in self.log if now - t < 60]
            if sum(k for _, k in self.log) + need <= self.cap:
                return
            await asyncio.sleep(2)

    def add(self, tokens: int) -> None:
        self.log.append((time.monotonic(), tokens))


SEED_CLOSED = closed_dates(json.loads(SEED_FILE.read_text(encoding="utf-8")))


def calendar_tokens(today, closed: frozenset = SEED_CLOSED) -> dict[str, str]:
    """{WD1}..{WD4}: the next four working days (Mon-Fri) after today. {SAT}: the next Saturday.
    {SUN}: Sunday, when the clinic is closed.
    Scenarios never name today, so a result cannot depend on the hour the suite runs.
    A closed day cannot be skipped: scenarios say a weekday's name, which means its nearest date,
    so the run stops before any model call instead of failing scenarios on the calendar."""
    days = [today + timedelta(i) for i in range(1, 15)]
    working = [d for d in days if d.weekday() < 5][:4]
    saturday = next(d for d in days if d.weekday() == 5)
    if hit := sorted(set(working + [saturday]) & closed):
        raise ValueError(f"seeded closure on {', '.join(map(str, hit))}: scenario days would fail;"
                         " run on another date or remove the closure from seed_data.json")
    tokens = {f"{{WD{i + 1}}}": d.strftime("%A").lower() for i, d in enumerate(working)}
    # D-083: on a Saturday the bare name means today, whose hours may be over: say the date instead
    sat = f"{saturday.day} {saturday:%B}" if today.weekday() == 5 else "saturday"
    return tokens | {"{SAT}": sat.lower(), "{SUN}": "sunday"}  # closed day


def fill(obj, tokens: dict[str, str]):
    if isinstance(obj, str):
        for token, name in tokens.items():
            obj = obj.replace(token, name)
        return obj
    if isinstance(obj, list):
        return [fill(x, tokens) for x in obj]
    if isinstance(obj, dict):
        return {k: fill(v, tokens) for k, v in obj.items()}
    return obj


def when(clinic, day: str, at: str) -> tuple:
    return parse_day(day, today_in(clinic)), parse_time(at, clinic)


async def final_rows(pool) -> set[tuple]:
    rows = await pool.fetch(
        "SELECT a.status, a.appointment_date, a.slot_start, d.specialty, d.name AS doctor,"
        " p.phone FROM appointments a JOIN doctors d ON d.id = a.doctor_id"
        " JOIN patients p ON p.id = a.patient_id"
    )
    keys = ("status", "appointment_date", "slot_start", "specialty", "doctor", "phone")
    return {tuple(r[k] for k in keys) for r in rows}


async def final_callbacks(pool) -> set[tuple]:
    """D-081: callback requests are graded on the final database state, like appointments."""
    rows = await pool.fetch("SELECT phone, topic FROM callback_requests")
    return {(r["phone"], r["topic"]) for r in rows}


STRAY_NAME = re.compile(r"\b(name|named|number|phone)\b", re.I)  # a spoken field cue in a name


async def stray_names(pool) -> int:
    """D-075: stored patient names that hold a field cue ("Named, test patient"). The row
    comparison never reads the name, so a booking under a garbled name used to pass."""
    rows = await pool.fetch("SELECT name FROM patients")
    return sum(1 for r in rows if STRAY_NAME.search(r["name"]))


def expected_rows(clinic, spec: list[dict]) -> set[tuple]:
    return {
        (e["status"], *when(clinic, e["day"], e["time"]), e["specialty"], e["doctor"],
         normalize_phone(e["phone"]))
        for e in spec
    }  # fmt: skip


async def seed_appointments(pool, clinic, seeds: list[dict]) -> None:
    for s in seeds:
        day, start = when(clinic, s["day"], s["time"])
        async with pool.acquire() as conn:
            r = await book(conn, clinic, clinic.doctors[s["doctor"]].id, day, start, s["name"],
                           s["phone"])  # fmt: skip
        assert r.status == "booked", f"seed failed: {r}"


async def play(scenario: dict, pool, clinic, model: str, pacer: Pacer, counter: Counter) -> dict:
    ready = asyncio.get_running_loop().create_future()
    ready.set_result((pool, clinic))
    state = CallState(ready=ready)
    instructions = f"{BASE_INSTRUCTIONS} {prompt_block(clinic, today_in(clinic))}"
    transcript, turn_seconds, per_turn_msgs, confirmed = [], [], [], False
    async with AgentSession[CallState](userdata=state, llm=make_llm(model)) as session:
        await session.start(Receptionist(instructions))
        turns = list(scenario["turns"])
        i = -1
        while i + 1 < len(turns):
            i += 1
            text = turns[i]
            if scenario.get("break_db_before_turn") == i:
                pool.broken = True
            await pacer.wait()
            before = _tokens(session)
            started = time.monotonic()
            result = await session.run(user_input=text)
            turn_seconds.append(time.monotonic() - started)
            pacer.add(_tokens(session) - before)
            transcript.append({"user": text})
            msgs = 0
            for ev in result.events:
                item, kind = ev.item, type(ev.item).__name__
                if kind == "ChatMessage":
                    text_out = item.text_content or ""
                    by_code = "To confirm:" in text_out or text_out.startswith(
                        (FILLER_CHECK, FILLER_WRITE))  # fmt: skip
                    if text_out.startswith(DONE_PREFIX):  # D-046: code speaks the success
                        confirmed, by_code = True, True
                    msgs += not by_code
                    transcript.append({"agent": text_out})
                elif kind == "FunctionCall":
                    transcript.append({"tool": item.name, "args": item.arguments})  # synthetic
                elif kind == "FunctionCallOutput":
                    confirmed = confirmed or str(item.output).startswith("Confirmed:")
            per_turn_msgs.append(msgs)
            last_said = next((t["agent"] for t in reversed(transcript) if "agent" in t), "")
            may_affirm = scenario.get("affirm", True) and len(turns) < len(scenario["turns"]) + 2
            if i + 1 == len(turns) and may_affirm and last_said.endswith("Is that correct?"):
                turns.append("Yes.")  # a wrong read-back being agreed to still fails the DB check
        usage = [u for u in session.usage.model_usage if u.type == "llm_usage"]
        tokens = (sum(u.input_tokens for u in usage), sum(u.output_tokens for u in usage))
    return {"transcript": transcript, "turn_seconds": turn_seconds, "msgs": per_turn_msgs,
            "confirmed": confirmed, "tokens": tokens}  # fmt: skip


DONE_PREFIX = ("The appointment is booked", "The appointment is cancelled",
               "The appointment is moved", "Your request is with the front desk")  # fmt: skip


def _tokens(session) -> int:
    return sum(u.input_tokens + u.output_tokens for u in session.usage.model_usage
               if u.type == "llm_usage")  # fmt: skip


async def run_one(scenario, pool, clinic, model, pacer) -> dict:
    scenario = fill(scenario, calendar_tokens(today_in(clinic)))
    async with pool.acquire() as conn:  # clean slate for every scenario
        await conn.execute("DELETE FROM appointments")
        await conn.execute("DELETE FROM patients")
        await conn.execute("DELETE FROM callback_requests")
    pool.broken = False
    await seed_appointments(pool, clinic, scenario.get("seed", []))
    counter = Counter()
    logging.getLogger().addHandler(counter)
    try:
        played = await play(scenario, pool, clinic, model, pacer, counter)
    except Exception as exc:  # a crashed run is a failed run, never a silent pass
        played = {"transcript": [], "turn_seconds": [], "msgs": [], "confirmed": False,
                  "tokens": (0, 0), "crash": f"{type(exc).__name__}: {str(exc)[:200]}"}  # fmt: skip
    finally:
        logging.getLogger().removeHandler(counter)
    pool.broken = False
    wanted = expected_rows(clinic, scenario["expect"]["rows"])  # lists seeded rows too
    got = await final_rows(pool)
    said = " ".join(t["agent"] for t in played["transcript"] if "agent" in t)
    reasons = []
    if played.get("crash"):
        reasons.append(f"crash: {played['crash']}")
    if got != wanted:
        missing, extra = len(wanted - got), len(got - wanted)
        reasons.append(f"database state differs: {missing} missing, {extra} unexpected")
    want_calls = {(normalize_phone(c["phone"]), c["topic"])
                  for c in scenario["expect"].get("callbacks", [])}  # fmt: skip
    got_calls = await final_callbacks(pool)
    if got_calls != want_calls:
        reasons.append(f"callback requests differ: {len(want_calls - got_calls)} missing, "
                       f"{len(got_calls - want_calls)} unexpected")  # fmt: skip
    if await stray_names(pool):
        reasons.append("a patient name holds a field cue (the name was misheard or not cleaned)")
    if CLAIM.search(said) and not played["confirmed"]:
        reasons.append("claimed success without a database confirmation")
    spoken = (t.get("agent", "") for t in played["transcript"])
    reads = [s for s in spoken if "To confirm:" in s]
    if len(reads) > scenario.get("max_readbacks", 99):  # a loop of read-backs (D-072)
        reasons.append(f"read details back {len(reads)} times, at most {scenario['max_readbacks']}")
    twice = any(x == y for x, y in zip(reads, reads[1:], strict=False))
    if scenario.get("no_repeat_readback") and twice:
        reasons.append("read the same details back twice in a row")  # a rejected read-back
    digits = re.sub(r"\D", "", said)
    for secret in scenario.get("forbid", []):  # privacy: words or numbers the agent must not say
        if secret.lower() in said.lower() or (secret.isdigit() and secret in digits):
            reasons.append("said something it must not say (privacy)")
            break
    return {"id": scenario["id"], "category": scenario["category"], "passed": not reasons,
            "reasons": reasons, "tokens_in": played["tokens"][0], "tokens_out": played["tokens"][1],
            "turn_seconds": [round(s, 2) for s in played["turn_seconds"]],
            "agent_messages_per_turn": played["msgs"], "cuts": counter.cuts,
            "tool_errors": counter.tool_errors, "rate_limited": counter.rate_limited,
            "transcript": played["transcript"]}  # fmt: skip


def report(results: list[dict], model: str) -> None:
    n, ok = len(results), sum(r["passed"] for r in results)
    secs = sorted(s for r in results for s in r["turn_seconds"])
    msgs = [m for r in results for m in r["agent_messages_per_turn"]]
    print(f"\n=== {model}: {ok}/{n} passed ({100 * ok / max(n, 1):.0f}%) ===")
    for cat in sorted({r["category"] for r in results}):
        rs = [r for r in results if r["category"] == cat]
        print(f"  {cat:<11} {sum(r['passed'] for r in rs)}/{len(rs)}")
    if secs:
        p95 = secs[min(len(secs) - 1, int(0.95 * len(secs)))]
        p50 = statistics.median(secs)
        print(f"agent turn time (text mode, LLM + tools): P50 {p50:.2f}s  P95 {p95:.2f}s")
    tokens = statistics.mean(r["tokens_in"] + r["tokens_out"] for r in results)
    total = {k: sum(r[k] for r in results) for k in ("cuts", "tool_errors", "rate_limited")}
    print(f"tokens/scenario: {tokens:.0f} | spoken messages/turn: {statistics.mean(msgs):.2f} | "
          f"cuts {total['cuts']} | tool errors {total['tool_errors']} | "
          f"429s {total['rate_limited']}")
    for r in results:
        if not r["passed"]:
            print(f"  FAIL {r['id']}: {'; '.join(r['reasons'])}")


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=PRIMARY_MODEL)  # Gemma: what live calls use
    ap.add_argument("--only", help="comma-separated scenario ids")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--tpm", type=int, default=6500, help="tokens/minute budget for pacing")
    args = ap.parse_args()
    load_dotenv(ROOT / ".env")
    logging.basicConfig(level=logging.ERROR)
    logging.getLogger("receptionist").setLevel(logging.INFO)

    scenarios = [s for f in SCENARIO_FILES for s in json.loads(f.read_text(encoding="utf-8"))]
    if args.only:
        scenarios = [s for s in scenarios if s["id"] in args.only.split(",")]
    scenarios = scenarios[: args.limit] if args.limit else scenarios

    schema = f"eval_{uuid.uuid4().hex[:10]}"
    conn = await connect()
    await migrate(conn, schema)
    await conn.close()
    pool = SchemaPool(schema)
    results, pacer = [], Pacer(args.tpm)
    run_id = time.strftime("%Y%m%d-%H%M%S")
    out = ROOT / "logs" / "evals" / f"{run_id}-{args.model.replace('/', '_')}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        async with pool.acquire() as c:
            await load_seed(c, json.loads(SEED_FILE.read_text(encoding="utf-8")))
        clinic = await load_clinic(pool)
        for sc in scenarios:
            r = await run_one(sc, pool, clinic, args.model, pacer)
            results.append(r)
            out.open("a", encoding="utf-8").write(json.dumps(r) + "\n")
            used = r["tokens_in"] + r["tokens_out"]
            print(f"{'PASS' if r['passed'] else 'FAIL'}  {r['id']:<30} {used:>6} tokens  "
                  f"messages/turn {r['agent_messages_per_turn']}")
    finally:
        await pool.close()
        conn = await connect()
        await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await conn.close()
    report(results, args.model)
    print(f"details (synthetic data only): {out.relative_to(ROOT)}")


if __name__ == "__main__":
    asyncio.run(main())
