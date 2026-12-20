# Miraya-ai-voice-agent

[![CI](https://github.com/Krrish-jain-03/Miraya-ai-voice-agent/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Krrish-jain-03/Miraya-ai-voice-agent/actions/workflows/ci.yml)

Miraya is an AI receptionist for a clinic. You talk to it the way you would talk to someone at the front
desk, and it books, moves or cancels your dental, skin or hair appointment. It reads the details back to
you first, and only says "booked" once your appointment is really saved.

Built on LiveKit Agents (Python), Deepgram speech-to-text and text-to-speech, Gemma 4 31B on LiveKit
Inference (Groq gpt-oss-120b as fallback) and Neon PostgreSQL. Everything ran on free tiers.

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

**If the main model is slow, a backup takes over.** Gemma 4 31B writes Miraya's replies, and its first words
usually arrive in well under a second. If nothing has arrived after 2.5 seconds, or Gemma fails before answering,
Miraya stops waiting and sends the same conversation to the backup model, Groq gpt-oss-120b. The caller does
not have to repeat anything: the backup sees everything said so far and uses the same tools and the same
safety checks. It then stays for the rest of that call, so the caller never hears two models taking turns,
and the next call starts on Gemma again. Speech to text has a backup too: the same Deepgram model, reached
directly instead of through LiveKit.

**Callers who need a person (D-081)** get a stored call-back request instead of a repeated refusal: name,
phone number and a topic category (never the caller's question). The front desk lists them with
`scripts/callbacks.py`.

## Results

### Latency

How long a caller waits, from the moment they stop speaking until Miraya starts to answer. Measured by the
agent on 200 turns of live calls ([full log](LATENCY_LOG.md)).

| What we measured | P50 (typical) | P95 (slowest 5% start here) |
|---|---|---|
| **All replies** | **0.94 s** | **2.08 s** |
| Replies without a tool (simple talk) | 0.85 s | 1.74 s |
| Replies with a tool (check, book, move, cancel) | 1.32 s | 2.58 s |

| Inside one reply | P50 | P95 |
|---|---|---|
| Speech to text | 0.20 s | 0.42 s |
| Knowing the caller has finished | 0.37 s | 1.20 s |
| Language model, first word | 0.15 s | 0.61 s |
| Text to speech, first sound | 0.35 s | 0.59 s |

More than half of the replies start in under a second, and 8 out of 10 start within 1.5 seconds. Replies
that use a tool take about half a second longer, because Miraya checks the real clinic schedule first.

The steps inside a reply overlap, so they do not add up to the total. The longest wait is on purpose: if a
sentence sounds unfinished, Miraya waits up to about 1.2 seconds so it does not cut the caller off.

**What the caller hears.** These times are taken inside the agent, when its audio starts. We also called it
from outside as a real caller, and the first word arrived about 0.9 seconds after that point. About 0.3 seconds
of it was silence at the start of every voice clip, which Miraya now skips. The gap is down to about
0.55 seconds, and most of that is the sound travelling over the internet and back
([how we measured it](LATENCY_LOG.md#what-the-caller-hears-2026-12-20)).

**Tests:** every push runs `ruff check .` and the full pytest suite (823 tests) on GitHub Actions, against a throwaway
PostgreSQL 18. No API key is needed, and a skipped test fails the job [D-084]. Locally the same suite runs on Neon.

## Known gaps

- **The first call after a quiet period is slow to answer.** The free hosting plan puts the agent to sleep
  when nobody is calling, and waking it took about 20 s in our test. Once it is awake, a call is answered
  in about 2.5 s. A paid plan keeps it awake.
- **Spoken read-backs are long.** A full read-back takes about 10 to 17 s. Reading the phone number in
  groups saves only about 0.5 s (measured, D-082), so digits stay separate. The caller can interrupt.
- **A truncated caller turn** (speech-to-text cut it to "doctor") produced an invented doctor name once in
  audio. The same sentence in full text is handled correctly.
- **Neon free tier** is slow at times (connects of 1 to 13 s, once 106 s). When that happens the agent
  takes its honest failure path and evaluations fail on the database check, not on behaviour.
- **No live transfer.** A caller who wants a person gets a call-back request, not a connected call.
- English only. Hindi/Hinglish and SIP telephony (Telnyx) were not built.

## Where things are

| Path | What it holds |
|---|---|
| `src/agent.py` | Session wiring: VAD, turn detection, STT, TTS, LLM fallback, metrics |
| `src/tts_pool.py` | Voice output: spare connections (D-082), and replies that start at the first word (D-089) |
| `src/receptionist.py` | Prompt, tools, call state, model factory (`_GroqLLM` strips Gemma's extras from history, D-071) |
| `src/tools/` | Availability, booking, cancel, reschedule, doctor lookup: plain async functions over asyncpg |
| `src/db/` | Schema, migration, seed data (clinics are rows, not code) |
| `src/evals/` | Scenario files, text-mode runner, throwaway schema pool, simulation YAML builder |
| `src/sim_wiring.py` | Seeds a scenario's database and grades the final state under `lk agent simulate` |
| `scripts/` | Latency report, latency as heard by a caller, cloud metrics download, the front desk's call-back list, schema cleanup |
| `tests/` | The pytest suite (real database, throwaway schemas) |
| `.github/workflows/ci.yml` | Lint and the full test suite on every push |
| `DECISIONS.md` | Every trade-off: decision, alternatives rejected, why, measured impact |
