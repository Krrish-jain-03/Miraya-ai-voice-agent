# Miraya Clinic voice agent

A real-time voice agent that books, moves and cancels appointments for a multi-specialty clinic
(dental, skin, hair). A caller phones in over WebRTC; the agent talks, checks a PostgreSQL schedule,
reads the details back, and only says "booked" once the database has confirmed the write.

Built on LiveKit Agents (Python), Deepgram speech-to-text and text-to-speech, Gemma 4 31B on LiveKit
Inference (Groq gpt-oss-120b as fallback) and Neon PostgreSQL. Everything ran on free tiers.

> **Read this first: the latency target is not met.** The goal was a median of 0.8 s from the end of
> the caller's speech to the first audible byte. The measured median on live cloud calls is **1.28 s**
> (turns with no tool call: 0.73 s). See [Results](#results) and [Known gaps](#known-gaps).

## Architecture

```mermaid
flowchart LR
    caller([Caller]) <-- WebRTC audio --> lk[LiveKit Cloud]
    lk <--> agent
    subgraph agent [Agent worker: src/agent.py]
        vad[Silero VAD + turn detector] --> stt[Deepgram nova-3 STT]
        stt --> llm[LLM: Gemma 4 31B<br/>fallback Groq gpt-oss-120b]
        llm <--> tools[Tools: src/receptionist.py]
        llm --> tts[Deepgram aura-2 TTS]
    end
    tools --> db[(Neon PostgreSQL)]
    agent --> metrics[logs/metrics.jsonl<br/>numbers only]
```

A booking, cancellation or move is always two steps, so the model cannot write by accident:

1. `prepare_booking` / `prepare_cancel` / `prepare_reschedule` check the database and store a pending
   action. The agent reads the date, time, doctor and phone number back.
2. Only after the caller says yes does `confirm_pending` run the write. **The success sentence is
   spoken by code from the database result (D-046), not written by the model.** On a timeout, a
   database error or a slot taken in the meantime, the caller hears that plainly and is offered
   alternatives.

## What keeps the data correct

| Risk | Guard |
|---|---|
| Two callers take one slot | Partial unique index `uq_appointments_doctor_slot` (doctor, date, start) where status is `booked`; a booking is one SQL statement (D-066) |
| Same patient double-booked | `uq_appointments_patient_slot`, plus a clash check that tells the caller at once (D-047) |
| A retry books twice | Unique `idempotency_key` derived from the request; the same request always yields the same key |
| Booking outside a doctor's shift | Trigger in `src/db/schema.sql` (a CHECK cannot read another table) |
| Model invents a clinic fact | Doctors, specialties, hours and slot lengths are database rows; the static prompt holds no clinic data and a test caps its size |
| Noisy line | Background-noise suppression (ai-coustics, included with LiveKit Cloud) on the caller's audio; `NOISE_CANCELLATION=off` to compare |
| Misheard name ("Named, test patient") | A leading spoken field cue is stripped; the graders fail a stored name that still holds one |
| Patient data in logs | `logs/metrics.jsonl` holds timings and token counts only: no transcripts, no phone numbers |

## Results

Every number below comes from a run recorded in [DECISIONS.md](DECISIONS.md) (decision id in brackets).

**Task completion, by final database state** (an "I booked it" in the transcript does not count):

| Check | Result |
|---|---|
| Full evaluation on Gemma, 56 scenarios (booking, correction, conflict, cancel, reschedule, safety, info, failure), 4 independent runs | **224 of 224** scenario runs passed [D-068, D-069] |
| 30 extra scenarios added later for gaps (double "yes", two patients on one phone, closing time, prompt injection, database down at confirm, ...) | First run 22/25 of the first 25; the 3 misses were scenario wording, not the agent, and passed after the scripts were fixed. Scripts changed after seeing results, so treat 22/25 as the unseen figure [D-069] |
| LiveKit's own simulator (`lk agent simulate text`), 18-scenario subset, database state as verdict | 18/18 [D-070] |
| LiveKit audio simulation (full speech pipeline), 4 clean scenarios | 4/4 passed; caller speech heard with 0.8% word error [D-072] |

Caveats: we wrote the scenarios and tuned the prompt against many of them, so this is a regression suite,
not an unseen test set. Gemma is not deterministic, which is why the full suite was run four times.
One noisy-microphone audio scenario failed once; see [Known gaps](#known-gaps).

**Latency** (live calls on LiveKit Cloud, agent in India; definition: end of the caller's speech to the
first audible byte, measured on the agent):

| | Median | P95 |
|---|---|---|
| All turns (35 turns, 3 calls) [D-065] | **1.28 s** | 3.27 s |
| Turns with no tool call | 0.73 s | n/a |
| Lookups | 1.47 s | n/a |
| Writes (database commit), before D-075 | 3.2 to 3.9 s | n/a |

D-075 moved the write filler's threshold from 1.0 s to 1.8 s, because "Just a moment." started just
before a 1 s write finished and the success sentence waited behind it. The expected result is about
2.0 s for a write; **this has not been measured on a live call yet**, so the table above is unchanged.

Stage costs: end-of-turn wait 0.34 s, model first token about 0.5 s, speech synthesis first byte about
0.4 s. The full before/after history of every tuning step is in [LATENCY_LOG.md](LATENCY_LOG.md).

**Tests:** the pytest suite runs against a real Neon database in throwaway schemas, and `ruff check .` is clean (counts in DECISIONS.md).

## Known gaps

- **Latency target missed.** Median 1.28 s against 0.8 s, P95 3.27 s against 1.5 s. The floor on this
  stack is about 0.9 s (D-065). Write turns were the worst (fixed in D-075, not yet re-measured live).
  Lookups still need two model passes: their answers are phrased by the model, because the next
  question depends on what the caller has already said, so they were not moved into code.
- **The simulator hears more latency than the agent reports.** On audio simulations the caller heard a
  median of 2.5 to 3.2 s on every turn, while the agent's own figure on the same runs was about 1.3 s
  and its stage timings summed to about 1.2 s. The gap is a steady 1.2 to 1.5 s on every turn, not only
  on tool turns, so it does not come from our pipeline stages. We have not found its source (simulator
  caller-side timing, audio transport, or both), so we quote only the agent-side figure above.
- **Audio simulation startup race (simulation only).** About a third of audio simulation runs ended
  with "agent went silent for 30 s" and no conversation, on clean and noisy audio alike. The likely
  cause is that each simulated call built its database for about 9 s before greeting, while the
  simulator speaks first after about 10 s of silence. Startup is now about 4.6 s and a 3-run probe passed
  3/3 (2/3 before), which is suggestive and not proof. Real calls do not build a database, so
  production is not exposed.
- **Spoken read-backs are long.** Digits are read one at a time; a full read-back takes about 17 s.
- **A truncated caller turn** (speech-to-text cut it to "doctor") produced an invented doctor name once in
  audio. The same sentence in full text is handled correctly.
- **Neon free tier** is slow at times (connects of 1 to 13 s, once 106 s). When that happens the agent
  takes its honest failure path and evaluations fail on the database check, not on behaviour.
- English only. Hindi/Hinglish and SIP telephony (Telnyx) were not built.

## Run it

Requirements: Python 3.12, [uv](https://docs.astral.sh/uv/), the LiveKit CLI (`lk`), a Neon database,
and LiveKit Cloud and Deepgram keys. Copy `.env.example` to `.env` and fill it in (never commit it).

```bash
uv sync
uv run python src/db/migrate.py            # create the schema
uv run python src/db/seed.py               # load clinic data from seed_data.json
uv run python src/agent.py console         # talk to it in the terminal
uv run pytest && uv run ruff check .       # tests and lint
```

Evaluation:

```bash
uv run python src/evals/run.py --help                         # text-mode suite, final-state grading
uv run python src/evals/make_sim_yaml.py logs/sim/all.yaml    # YAML for lk agent simulate
lk agent simulate text --scenarios logs/sim/all.yaml --concurrency 2 src/agent.py
lk agent simulate audio --scenarios logs/sim/all.yaml --concurrency 2 src/agent.py
uv run python scripts/sweep_schemas.py [--drop]               # remove leftovers of crashed runs
uv run python scripts/latency_report.py                       # latency tables from logs/metrics.jsonl
```

Use `--concurrency 2` for simulations: higher values hit the gateway's low-priority limit.

Deploy: the [Dockerfile](Dockerfile) follows LiveKit's uv template (D-056); secrets are injected by
LiveKit Cloud at runtime, not baked into the image. `lk agent deploy` ships it.

## Where things are

| Path | What it holds |
|---|---|
| `src/agent.py` | Session wiring: VAD, turn detection, STT, TTS, LLM fallback, metrics |
| `src/receptionist.py` | Prompt, tools, call state, model factory (`_GroqLLM` strips Gemma's extras from history, D-071) |
| `src/tools/` | Availability, booking, cancel, reschedule, doctor lookup: plain async functions over asyncpg |
| `src/db/` | Schema, migration, seed data (clinics are rows, not code) |
| `src/evals/` | Scenario files, text-mode runner, throwaway schema pool, simulation YAML builder |
| `src/sim_wiring.py` | Seeds a scenario's database and grades the final state under `lk agent simulate` |
| `tests/` | The pytest suite (real database, throwaway schemas) |
| `DECISIONS.md` | Every trade-off: decision, alternatives rejected, why, measured impact |
