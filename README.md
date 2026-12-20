# Miraya-ai-voice-agent

[![CI](https://github.com/Krrish-jain-03/Miraya-ai-voice-agent/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Krrish-jain-03/Miraya-ai-voice-agent/actions/workflows/ci.yml)

Miraya is an AI receptionist for a clinic. You talk to it the way you would talk to someone at the front
desk, and it books, moves or cancels your dental, skin or hair appointment. It reads the details back to
you first, and only says "booked" once your appointment is really saved.

Built on LiveKit Agents (Python), Deepgram speech-to-text and text-to-speech, Gemma 4 31B on LiveKit
Inference (Groq gpt-oss-120b as fallback) and Neon PostgreSQL. Everything ran on free tiers.

> **Read this first: the latency target is not met.** The goals were a median of 0.8 s and a P95 of
> 1.5 s from the end of the caller's speech to the first audible byte. Over the last 200 measured live
> turns the median is **0.94 s** and the P95 **2.08 s**. Turns that need no tool meet the median goal on
> v1.0 (0.72 s, 18 turns). See [Results](#results) and [Known gaps](#known-gaps).

## Architecture

<img src="docs/architecture.svg" width="100%" alt="Miraya architecture in three stages: Listen, Think and Speak. The caller talks through LiveKit Cloud, the language model uses tools to work with the database, and the reply is spoken back.">

A booking, cancellation, move or call-back request is always two steps, so the model cannot write by accident:

1. `prepare_booking` / `prepare_cancel` / `prepare_reschedule` / `prepare_callback` check the database and store a pending
   action. The agent reads the date, time, doctor and phone number back.
2. Only after the caller says yes does `confirm_pending` run the write. **The success sentence is
   spoken by code from the database result (D-046), not written by the model.** On a timeout, a
   database error or a slot taken in the meantime, the caller hears that plainly and is offered
   alternatives.

**Nothing is booked until you have heard it.** Miraya reads your details back before saving anything. If
something is wrong, just interrupt: it stops, fixes the detail and reads the new version. If the read-back
was cut off, a "yes" does not count and Miraya reads it again, so you never agree to something you did not
hear. In live test calls this stopped all 5 confirmations that came after a cut-off read-back.

**Callers who need a person (D-081)** get a stored call-back request instead of a repeated refusal: name,
phone number and a topic category (never the caller's question). The front desk lists them with
`scripts/callbacks.py`.

## Results

Every number below comes from a run recorded in [DECISIONS.md](DECISIONS.md) (decision id in brackets).

**Latency** (live calls on LiveKit Cloud, agent in India; definition: end of the caller's speech to the
first audible byte, measured on the agent):

| | Turns | Median | P95 |
|---|---|---|---|
| **All turns, last 3 runs (2026-12-18 and 19)** | 200 | **0.94 s** | **2.08 s** |
| No tool call | 131 | 0.85 s | 1.74 s |
| Tool turns | 69 | 1.32 s | 2.58 s |
| v1.0 only, all turns [D-083] | 34 | 0.89 s | 2.22 s |
| v1.0, no tool call | 18 | 0.72 s | 1.38 s |
| v1.0, tool turns | 16 | 1.44 s | 2.58 s |
| Before this tuning (35 turns) [D-065] | 35 | 1.28 s | 3.27 s |

The three runs used three versions of the agent, and 8 interrupted tool turns have no timing. A P95 over
34 turns rests on 2 turns, so the 200-turn row is the one to quote.

**Where the slow turns go** (39 of 200 took 1.5 s or more): 24 are tool turns, which wait for a database call
and often a second model pass. 16 turns waited at least 1.15 s for the caller to continue: the agent
waits up to about 1.2 s when a sentence sounds unfinished, so it does not cut off someone reading a phone
number in groups. Those turns had a median of 2.02 s. The two groups overlap.

The full before/after history of every tuning step is in [LATENCY_LOG.md](LATENCY_LOG.md).

**Tests:** every push runs `ruff check .` and the full pytest suite (806 tests) on GitHub Actions, against a throwaway
PostgreSQL 18. No API key is needed, and a skipped test fails the job [D-084]. Locally the same suite runs on Neon.

## Known gaps

- **Latency target missed.** Median 0.94 s against 0.8 s, P95 2.08 s against 1.5 s, over 200 live turns.
  Lookups need two model passes: their answers are phrased by the model, because the next question
  depends on what the caller has already said. Shortening the 1.2 s wait for unfinished sentences would
  help the P95, but it cuts callers off in the middle of a phone number, so it was rejected (D-079).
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
- **Spoken read-backs are long.** A full read-back takes about 10 to 17 s. Reading the phone number in
  groups saves only about 0.5 s (measured, D-082), so digits stay separate. The caller can interrupt.
- **A truncated caller turn** (speech-to-text cut it to "doctor") produced an invented doctor name once in
  audio. The same sentence in full text is handled correctly.
- **Neon free tier** is slow at times (connects of 1 to 13 s, once 106 s). When that happens the agent
  takes its honest failure path and evaluations fail on the database check, not on behaviour.
- **No live transfer.** A caller who wants a person gets a call-back request, not a connected call.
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
LiveKit Cloud at runtime, not baked into the image. `lk agent deploy` builds and ships it. The image has
been built and run by LiveKit Cloud; it has not been built with a local Docker.

## Where things are

| Path | What it holds |
|---|---|
| `src/agent.py` | Session wiring: VAD, turn detection, STT, TTS, LLM fallback, metrics |
| `src/tts_pool.py` | Spare text-to-speech connections, so a discarded draft does not delay the reply (D-082) |
| `src/receptionist.py` | Prompt, tools, call state, model factory (`_GroqLLM` strips Gemma's extras from history, D-071) |
| `src/tools/` | Availability, booking, cancel, reschedule, doctor lookup: plain async functions over asyncpg |
| `src/db/` | Schema, migration, seed data (clinics are rows, not code) |
| `src/evals/` | Scenario files, text-mode runner, throwaway schema pool, simulation YAML builder |
| `src/sim_wiring.py` | Seeds a scenario's database and grades the final state under `lk agent simulate` |
| `scripts/` | Latency report, cloud metrics download, the front desk's call-back list, schema cleanup |
| `tests/` | The pytest suite (real database, throwaway schemas) |
| `.github/workflows/ci.yml` | Lint and the full test suite on every push |
| `DECISIONS.md` | Every trade-off: decision, alternatives rejected, why, measured impact |
