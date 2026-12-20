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

### Call 3, 2026-12-06 01:51, 17 turns: book in the morning, then cancel. Code: D-038, D-039, D-040 live

| stage | P50 | P95 | max |
|---|---|---|---|
| transcription_delay | 0.61 | 1.37 | 1.77 |
| end_of_turn_delay | 0.70 | 1.37 | 1.77 |
| llm_node_ttft | 0.58 | 0.90 | 1.67 |
| tts_node_ttfb | 0.41 | 0.91 | 0.94 |
| e2e_latency (9 of 17 turns) | 2.56 | 4.69 | 4.69 |

- Result in the database: correct (booked MRC-8634, then status `cancelled`).
- No turn waited 2 s for end of turn (D-038 holds), but end_of_turn now equals transcription_delay: the speech-to-text
  final is the wait, not the turn detector. STT final was slow on digit turns (1.37, 1.77 s).
- **Groq ran out mid-call.** 26K tokens in the first 114 s (about 13.7K per minute against the 8K limit): the switch to
  Gemma happened at 114 s, and that turn paid for the failed Groq attempt (llm ttft 1.67 s, e2e 2.85 s).
  Groq cannot hold a call longer than about 2 minutes at this prompt size (no cache, D-036).
- 2 turns on gpt-oss ended at exactly 300 output tokens for 27 to 37 spoken characters: hidden reasoning hit the cap.
- 8 of 17 turns have no e2e (every tool turn): we cannot see what the caller waited for in the turns that matter most.
- Tool turns use 2 LLM requests (LLM, tool, LLM): 3.0 to 5.2K input tokens each. The cancel flow chains
  find_my_appointments, then prepare_cancel, so it pays the LLM first token twice.

### Call 4, 2026-12-06 02:15, 18 turns: book, change the day before confirming. Code: D-038 to D-042 live

| stage | n | P50 | P95 | max |
|---|---|---|---|---|
| transcription_delay | 13 | 0.53 | 0.70 | 0.74 |
| end_of_turn_delay | 13 | 0.68 | 1.20 | 1.20 |
| llm_node_ttft | 11 | 0.46 | 1.51 | 1.51 |
| tts_node_ttfb | 18 | 0.36 | 0.87 | 2.33 |
| e2e_latency (9 of 18) | 9 | 2.23 | 6.54 | 6.54 |
| heard_after (new, D-041) | 17 | 2.45 | 4.89 | 6.55 |

- Caller report: smooth, best call so far. No turn waited 2 s for end of turn (0 of 13).
- First `heard_after` baseline. Turns with no tool call: 1.4 to 2.4 s (about 1.9 s median). Tool turns: first sound
  (the filler) 2.2 to 3.1 s after the caller stopped; one filler took 4.9 s (TTS first byte 2.3 s).
- **Groq ran out again at about 80 s** (about 25K tokens in 74 s); Gemma took over from turn 8 and cached
  4.5 to 5.3K of 5.6K input tokens. Gemma turns: no tool 1.9 s, tool 2.2 to 2.7 s.
- Two gpt-oss turns spent 300 and 323 output tokens on 22 and 150 characters: hidden reasoning.

### Call 6, 2026-12-06 02:53, 45 turns, 8.5 min, all on Gemma. Code: D-038 to D-044 live

| stage | n | P50 | P95 | max |
|---|---|---|---|---|
| transcription_delay | 37 | 0.48 | 1.73 | 1.86 |
| end_of_turn_delay | 37 | 0.66 | 1.73 | 1.86 |
| llm_node_ttft | 33 | 0.68 | 1.28 | 1.90 |
| tts_node_ttfb | 45 | 0.36 | 0.62 | 1.00 |
| e2e_latency (32 of 45) | 32 | 2.41 | 4.02 | 5.62 |
| heard_after | 43 | 2.41 | 5.62 | 22.73 |

- Database: correct (one `cancelled`, one `rescheduled` into a new `booked` row, one earlier booking untouched).
- No model switch, no stall: the longest first token was 1.9 s (D-043 and D-044 hold). The 8.5 min call used 168K input tokens, 97% cached.
- heard_after 22.7 s and 20.0 s are not latency: they are the silence prompt (20 characters, no model request) measured from
  the caller's last words. They must be excluded from heard_after statistics (open item).
- Slow stretch: turns 26-33 had speech-to-text finals of 1.4 to 1.9 s (five in a row), adding about 1 s to those turns.
- LLM first token rose from 0.4-0.6 s (early) to 0.9-1.9 s on some later turns; the worst two had `cached` 0 (cache miss).
- Tool turns 2.1 to 3.5 s; the read-back arrives 2 to 2.5 s after the filler.
- Floor of a plain turn: end-of-turn 0.6 + first token 0.5-0.7 + TTS 0.35-0.5 + about 0.3 = about 1.8 s.
  Only overlapping stages (preemptive generation) can get below that.

### Call 8, 2026-12-06 16:5x, 34 turns: second booking refused, cancel of one of two. Code: D-046 to D-048

| stage | n | P50 | P95 | max |
|---|---|---|---|---|
| transcription_delay | 24 | 0.65 | 2.65 | 3.74 |
| end_of_turn_delay | 24 | 0.77 | 2.66 | 3.74 |
| llm_node_ttft | 17 | 0.69 | 1.15 | 1.75 |
| tts_node_ttfb | 34 | 0.39 | 0.98 | 1.51 |
| heard_after | 30 | 2.90 | 6.43 | 7.62 |

- Slow end of call: 4 turns waited 2.6 to 3.7 s for the final transcript; Deepgram TTS first byte rose at the same time (0.8 to 1.5 s). LLM unaffected (96-97% cached).
- D-045 preemptive generation: `llm_cancelled` 0 in every turn, lead time 0.03 to 0.5 s. Little to overlap.

### A/B (D-049), 2026-12-06 17:53 and 17:56, same 12-turn script, back to back

| stage | plugin (direct Deepgram) P50 / P95 | inference (LiveKit Inference) P50 / P95 | change in P50 |
|---|---|---|---|
| transcription_delay | 0.49 / 1.32 (n=10) | **0.30** / 1.37 (n=9) | **-0.19 s** |
| end_of_turn_delay | 0.69 / 1.33 | 0.61 / 1.38 | -0.08 s |
| llm_node_ttft | 0.48 / 1.07 | 0.48 / 0.62 | 0 |
| tts_node_ttfb | 0.30 / 0.49 | 0.32 / 0.52 | 0 |
| heard_after | 2.14 / 4.24 (n=13) | **1.93** / 5.03 (n=11) | **-0.21 s** |

- Separation, not noise: inference finals were 0.20 to 0.31 s on 6 of 9 turns; the plugin's were 0.38 to 0.49 s on 8 of 10. Each call had one outlier (1.32 s and 1.37 s).
- Neither call reproduced call 8's 2.6 to 3.7 s stalls, so those were most likely transient network trouble.
- With inference, the turn now waits about 0.3 s after the transcript (end of turn 0.61 against transcript 0.30): that is `min_delay`.
- Read-back turns stay the slowest (heard 3.9 to 5.0 s in both calls).
- Small sample (one call each, about 10 turns).

### Call 10, 2026-12-06 19:22, 8 rows, 1.5 min. Code: D-051 to D-054 live (Inference STT, min_delay 0.2, stage timing)

| stage | n | P50 | P95 | max |
|---|---|---|---|---|
| transcription_delay | 7 | 0.29 | 1.90 | 1.90 |
| end_of_turn_delay | 7 | 0.69 | 1.90 | 1.90 |
| llm_node_ttft | 7 | 0.46 | 0.78 | 0.78 |
| tts_node_ttfb | 8 | 0.42 | 0.60 | 0.60 |
| heard_after (= heard_after_first: one stretch of speech per turn) | 7 | 2.13 | 3.14 | 3.14 |

- No turn waited the full `max_delay` (0 of 7; 4 of 6 in the previous call, all one-word answers).
- Plain turns (1.6 to 2.1 s): turn committed at about 0.65 s, reply text finished at 0.9 to 1.4 s, then TTS first byte 0.4 to 0.6 s and about 0.3 s to playout. After the LLM, 0.7 s is TTS and transport.
- Tool turns now 2.4 to 2.5 s (4 to 5 s before): tool call written at 0.84 s, tool done 1.13 s (under the 0.4 s filler threshold, so no filler), reply written 1.81 s, heard 2.53 s.
- Preemptive drafts finished before the caller stopped in 2 turns (llm_done -0.47 s and -0.57 s); each was redone after the final transcript.

### Calls 11 and 12, 2026-12-06 19:34 and 19:36 (meant as the D-055 TTS A/B; TTS was plugin in both, STT differed)

| stage | call 11: STT plugin P50 / P95 / max | call 12: STT inference P50 / P95 / max |
|---|---|---|
| transcription_delay | 0.55 / 2.39 / 2.39 (1 of 9 over 1.4 s) | **1.08 / 5.19 / 5.19 (4 of 11 over 1.4 s)** |
| end_of_turn_delay | 0.71 / 2.40 | 1.20 / 5.20 |
| llm_node_ttft | 0.49 / 0.69 | 0.57 / 1.76 |
| tts_node_ttfb (plugin in both) | 0.32 / 0.96 | 0.35 / 1.25 / **11.37** |
| heard_after | 2.00 / 3.60 | 2.73 / 12.52 |

- This reverses the D-049 A/B (inference 0.30 against plugin 0.49 at 17:5x). One call per path cannot separate the path from the moment: stalls of 2 to 5 s hit whichever path ran at the time, and the direct Deepgram TTS stalled once for 11.4 s (the last reply, heard 12.5 s after the caller stopped).
- Stalls on both providers' paths within minutes point at the shared part: the local network between this PC and every service.
- After the LLM finishes the text, the caller hears it 0.55 to 0.75 s later (P50 0.69 s), in both calls: TTS first byte about 0.35 s plus about 0.3 s to playout.

### Cloud calls 1 and 2, 2026-12-07 14:19 and 14:54 (agent on LiveKit Cloud, ap-south; TTS plugin, STT inference)

| stage | cloud call 1: P50 / P95 / max | cloud call 2: P50 / P95 / max |
|---|---|---|
| transcription_delay | 0.18 / 0.51 / 1.71 | 0.25 / 1.37 / 1.72 |
| end_of_turn_delay | 0.58 / 0.58 / 1.72 | 0.58 / 1.37 / 1.73 |
| llm_node_ttft | 0.80 / 1.68 / 1.73 | 0.56 / 0.92 / 1.17 |
| tts_node_ttfb | 0.34 / 0.55 / 0.57 | 0.31 / 0.79 / 1.04 |
| heard_after, plain turns | 1.48 / 1.55 / 2.81 | **1.11** / 1.11 / 1.47 |
| heard_after, tool turns (first sound) | 1.78 / 2.59 / 2.72 | 2.50 / 2.88 / 3.69 |

- The PC's 2 to 12 s stalls are gone: worst plain turn 2.8 s (PC: 9.0 s). Plain-turn P50 against the last 60 PC turns: 1.11 to 1.48 s against 2.00 s.
- Call 2, stage by stage, every lookup or write: model done -> filler starts about 0.7 s later -> tool done 0.25 to 0.65 s after the filler started -> answer heard only after the filler ends. Read-backs heard at 3.5 and 3.6 s, with the lookup done at 1.2 and 1.3 s; successes at 5.7 and 4.0 s, with the write done at 4.3 and 2.7 s. The filler cost about 2 s per lookup and 1 s per write (D-059).
- Writes (`confirm_pending`): about 1.35 s from the model's call to the result, both times. Lookups: about 0.5 s.
- `tool_s` (D-058) was not live: the deploy predates it.

### Cloud call 3, 2026-12-07 15:19 (D-058 `tool_s` and D-059 filler change live)

- Plain turns: heard_after 0.92 to 2.35 s (P50 about 1.5 s).
- Read-back (prepare_booking, `tool_s` 0.46): heard 2.75 s with no filler (call 2: 3.5 s with the filler).
- Write (confirm_pending): `tool_s` **1.30 s**, just over the 1.0 s threshold, so "Just a moment." played and the success line was heard at 4.16 s.
- Non-database tools: `tool_s` 0.003 to 0.004 s. Lookups 0.24 to 0.46 s.
- Why the write is slow (measured from the PC against the same Neon pooler): one round trip about 68 ms, but every query with parameters cost 2 (134 ms) because the statement cache was off, a transaction adds BEGIN and COMMIT (269 ms for one query), and returning a connection to the pool costs 1 more. A booking is about 17 round trips: about 1.3 s, as measured (D-060).

### Cloud measurement, 2026-12-18 16:49-17:23 (D-075 and D-077 live; 114 rows, 98 caller turns)

`heard_after` = end of the caller's voice to the reply's first audible audio (the project's E2E definition).
Command: `uv run python scripts/latency_report.py --file metrics_cloud.jsonl --all --since "2026-12-18 02:37"`

| turns | n | P50 | P95 | max |
|---|---|---|---|---|
| all caller turns | 98 | **0.94** | **1.99** | 2.45 |
| plain (no tool) | 71 | 0.90 | 1.73 | 2.45 |
| tool | 27 | 1.27 | 2.33 | 2.37 |
| plain, preemptive draft kept (1 request) | 46 | 0.80 | 1.08 | 1.83 |
| plain, draft redone (2+ requests) | 22 | 1.06 | 1.92 | 1.99 |
| before: all cloud turns up to 2026-12-17 | 140 | 1.56 | 3.90 | 13.48 |

- Targets (CLAUDE.md): P50 < 0.8 s missed by 0.14 s; P95 < 1.5 s missed by 0.49 s.
- The raw pooled report shows P95 2.12 / max 5.49 because 2 rows are not caller waits: the model spoke a
  sentence, then called a tool in the same reply; the second utterance's start was measured from the
  caller's end of speech, so it includes the first utterance's own playout (about 3 s). Logger bug, to fix.
- D-077 never fired: 113 of 113 model turns on Gemma, 0 fallbacks, slowest first token 1.25 s. The gain over
  the earlier baseline is not from D-077 (likely D-075's later write filler and a healthier gateway; the
  baseline also mixes older deploys), so it is not attributed to any single change.
- Tail causes: 7 of 98 turns waited the full 1.2 s `max_delay` (heard 1.5-2.45 s; without them P95 1.73 s);
  22 of 68 plain turns had their preemptive draft discarded and redone (`max_retries` is 1, D-045).
- `tts_node_ttfb` is bimodal (about 0.30 s and about 0.55-0.61 s); the slow mode goes with longer replies.

### Cloud measurement, 2026-12-19 15:28-15:49 (D-078 to D-081 live; 5 calls, 76 rows, 70 caller turns)

These calls deliberately included more read-backs and interruptions than the 12-18 run, so "all turns" is not like for like; compare by turn type. Missing `heard_after` values are filled from the SDK's `e2e_latency` (equal to within 1 ms at the median, 121 turns), in both columns. 7 interrupted tool turns have neither value and are missing.

| turns | 12-18: n, P50 / P95 / max | 12-19: n, P50 / P95 / max |
|---|---|---|
| all caller turns | 103, 0.94 / 1.99 / 2.45 | 63, **1.10** / **2.08** / 2.66 |
| plain (no tool) | 75, 0.89 / 1.83 / 2.45 | 38, 0.75 / 1.68 / 2.37 |
| tool | 28, 1.27 / 2.33 / 2.37 | 25, 1.37 / 2.60 / 2.66 |

- Targets (P50 < 0.8 s, P95 < 1.5 s): both still missed over all turns. Plain turns alone meet the P50.
- **D-079 side effect:** 5 of 28 plain turns waited 0.9-1.3 s between the model finishing and the first audio (normal: 0.3 s), every one with 2+ model requests. Cause reproduced on the PC, see D-082.
- D-079's gain shows only on turns that waited the full 1.2 s cap: 3 of them were heard 0.01 s after the turn ended. On other turns the draft finishes at about the same time as the turn, so the 0.3 s first-byte time stays.
- D-075 prediction (success line about 2.0 s after "yes"): met. 4 writes heard at 1.10, 1.37, 1.48 and 2.05 s, no filler.
- Logger faults found (D-082): replies the caller talked over had no timing, and the reply after an interruption was filed as a follow-up (4 rows, counted above as the caller waits they are).
- 0 fallbacks: every model turn on Gemma.

### Cloud measurement, 2026-12-19 18:11-18:18 (D-082 and D-083 live; 34 caller turns)

| turns | n | P50 | P95 | max |
|---|---|---|---|---|
| all caller turns | 34 | **0.89** | **2.22** | 3.46 |
| plain (no tool) | 18 | 0.72 | 1.38 | 1.50 |
| tool | 16 | 1.44 | 2.58 | 3.46 |

- **D-082 works on live calls:** no plain turn had a gap of about 1 s between the model finishing and the first audio (0 of 18; 5 of 28 before). Largest gap 0.56 s. 4 of the 18 had a discarded or second draft, so the sample is small.
- The logger fix works: all 34 turns have a timing, including 6 interrupted replies.
- All 7 turns of 1.5 s or more were tool turns. The 3 slowest waited 1.2 to 2.0 s for the end of the turn; two went past the 1.2 s cap, and the log shows 2 late transcripts in this run (not matched to turns).

### Final latency statement (last 3 cloud runs, 2026-12-18 to 19, 200 timed turns)

P50 **0.94 s** (target 0.8 s: missed). P95 **2.08 s** (target 1.5 s: missed). 35% of turns were under 0.8 s and 80% under 1.5 s. Plain turns 0.85 / 1.74 s (n 131), tool turns 1.32 / 2.58 s (n 69). The runs used three versions; 8 interrupted tool turns have no timing. Of the 39 turns of 1.5 s or more, 24 were tool turns.

Stages over the same 200 turns, P50 / P95 (they overlap, so they do not add up): speech to text 0.20 / 0.42 s, end of turn 0.37 / 1.20 s, model first token 0.15 / 0.61 s (n 165), text to speech first byte 0.35 / 0.59 s. 56% of turns were under 1 s. (2026-12-20, same rows recomputed.)

## What the caller hears (2026-12-20)

`scripts/caller_latency.py` joins a LiveKit room as a caller, plays five recorded questions and times the gap
from its last sound to the first word back. The agent's own `heard_after` for the same turns comes from
`logs/metrics.jsonl`. Both ran on one PC in India through LiveKit Cloud, so they share a clock. The order was
alternated (A, B, A, B), two calls each time.

| | A: voice as received | B: silence before the first word cut (D-089) |
|---|---|---|
| Calls / turns | 4 / 20 | 4 / 20 |
| Gap, caller minus agent: median (range) | 0.88 (0.77-1.19) | 0.55 (0.45-0.60) |
| Agent's own figure, median | 1.25 | 1.53 |
| Caller's wait, no tool, median | 2.11 | 1.96 |
| Caller's wait, with a tool, median | 2.14 | 2.20 |
| Greeting after joining, median | 2.41 | 2.49 |

- **Where the 0.55 s goes:** one trip through LiveKit Cloud took 0.17 s (8 tones, two clients on this PC). A reply
  needs two trips, so about 0.34 s. Another 0.06 s is the margin kept before the first word, and the agent marks the
  end of speech 0.03-0.07 s late. The remaining 0.1 s or so is not explained.
- **Real gain for the caller:** about 0.15 s on simple replies, none visible on tool replies. Most of the smaller gap is
  the agent's figure becoming honest: it used to start at the silence, now it starts at the word.
- **So the older tables in this file are about 0.3 s better than what was audible.**
- **Do not compare these waits with the 200-turn table.** The LiveKit credit was used up, so every reply came from the
  fallbacks (Groq, Deepgram direct), and the agent ran on a PC, not in the cloud. Only A against B is a fair comparison.
- **Asleep:** the first call to the deployed agent (old code) was answered after 19.5 s.
- **Not measured yet:** the deployed agent with this code on Gemma. Run `scripts/caller_latency.py` after the credit resets.
