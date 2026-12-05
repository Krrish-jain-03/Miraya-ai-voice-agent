# Latency log: before and after tuning

Source: `logs/metrics.jsonl` (gitignored; no transcripts, no phone numbers). Produce each table with
`uv run python scripts/latency_report.py [--call N]`. All times in seconds.
Target (CLAUDE.md): E2E median under 0.8 s, P95 under 1.5 s. E2E = end of the caller's speech to the
first audible byte. Rule: one change at a time, one live call (same script of flows) before and after.

## Baseline (before tuning)

Settings: Silero VAD, `inference.TurnDetector("v1-mini")`, endpointing delays at SDK defaults,
preemptive generation off, Deepgram nova-3 + aura-2-asteria, Groq gpt-oss-120b (reasoning low).

### B1: 2026-12-06 00:43, 25 turns, Groq only (no fallback to Gemma)

| stage | n | P50 | P95 | max |
|---|---|---|---|---|
| transcription_delay | 21 | 0.49 | 0.88 | 1.01 |
| end_of_turn_delay | 21 | 0.89 | 2.50 | 2.51 |
| llm_node_ttft | 21 | 0.46 | 0.93 | 0.97 |
| tts_node_ttfb | 25 | 0.39 | 0.84 | 0.89 |
| e2e_latency | 20 | 2.23 | 4.26 | 5.17 |

- Turns with end_of_turn_delay >= 2.0 s: 6 of 21 (every one of them 2.49-2.51 s: a ceiling, not noise).
- Turns with no e2e value: 5 (the tool-call turns; the filler is spoken separately).
- Interrupted replies: 1. LLM tokens in/out: 54,552 / 4,669 (27 requests, 6 tool calls).

**Reading it:** E2E P50 is 2.8x the target. The biggest single piece is end-of-turn (P50 0.89 s, and a
2.5 s ceiling on 6 of 21 turns), then STT finalisation (0.49), LLM first token (0.46), TTS first byte
(0.39). The 2.5 s turns match the owner's flaw "I say something and the receptionist does not hear
me the first time, so I repeat": the turn detector held the turn open because the caller's speech
looked unfinished (likely phone digits spoken in pieces, or trailing pauses), so the agent stayed
silent for 2.5 s. Not yet confirmed which turns they were (needs the call's turn order; the log has
no words by design).

**Candidate levers (to be tried one at a time, each measured on a new call):**
1. Lower the endpointing max delay (the 2.5 s ceiling) and/or min delay.
2. A digit-aware wait: only the phone-number turns need patience; other turns do not.
3. LLM latency: shorter replies, or a faster model for simple turns.
4. Preemptive generation back on (costs Groq tokens; see D-036).

## After tuning

### After change 1 (D-038): endpointing max_delay 2.5 -> 1.2 s. Call 2026-12-06 01:14, 24 turns, Groq only

| stage | B1 P50 | B1 P95 | now P50 | now P95 | now max |
|---|---|---|---|---|---|
| transcription_delay | 0.49 | 0.88 | 0.45 | 0.67 | 2.54 |
| end_of_turn_delay | 0.89 | 2.50 | 0.72 | **1.20** | 2.55 |
| llm_node_ttft | 0.46 | 0.93 | 0.45 | 0.66 | 0.66 |
| tts_node_ttfb | 0.39 | 0.84 | 0.36 | 0.87 | 1.01 |
| e2e_latency | 2.23 | 4.26 | **1.86** | **3.61** | 4.09 |

- Turns with end_of_turn_delay >= 2.0 s: 6 of 21 -> 1 of 19. The one left is a slow speech-to-text final
  (transcription_delay 2.54 s), not the turn detector.
- No caller cut off during phone digits in this call (caller report: the only flaw was the 1 PM bug, D-039).
- Delta: E2E P50 -0.37 s, P95 -0.65 s. Still 2.3x the 0.8 s target at the median.

**Where the remaining 1.86 s goes (a normal reply turn):** end-of-turn 0.72 (of which STT final 0.45) +
LLM first token 0.45 + TTS first byte 0.36 (0.3 to 1.0, the most variable) + about 0.3 s of plumbing.
The two slowest turns (3.6 s, 4.1 s) are tool turns: the read-back is spoken by code after a database
step. One Neon query costs 0.21 s from this laptop (`SELECT 1`), and `check_availability` costs
0.65 s (three queries in a row). Part of that is the laptop-to-Neon distance and would shrink when the
agent runs next to the database.

**Next candidates, by expected gain:**
1. Run the independent queries of one tool call together (`asyncio.gather` over the pool): 0.65 -> about 0.25 s per tool call.
2. Preemptive generation back on: hides most of the 0.45 s LLM first token, but spends Groq tokens.
3. `min_delay` 0.3 -> 0.2: about 0.1 s, small risk of cutting the caller off.
4. TTS first-byte variance (0.3 to 1.0 s): check the Deepgram TTS connection reuse.
