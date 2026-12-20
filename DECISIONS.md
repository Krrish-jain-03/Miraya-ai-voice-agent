# Decision Log

Each entry records a trade-off: what we chose, what we rejected, why, and the measurable impact.

Template:

```
## D-XXX: <short title>
- **Date:**
- **Phase:**
- **Decision:**
- **Alternatives rejected:**
- **Why:**
- **Measurable impact:** (leave "pending" until measured)
```

---

## D-001: Python 3.12 via uv instead of the system Python 3.14

- **Date:** 2026-11-26
- **Phase:** 0
- **Decision:** Pin the project to Python 3.12 with `uv` (`.python-version`, `requires-python >=3.12`).
- **Alternatives rejected:** Use the system Python 3.14; use the global `pip` install.
- **Why:** Voice-AI SDKs and plugins usually lag the newest Python release, so 3.12 is the safer choice. `uv` makes the version reproducible and keeps the virtualenv inside the project.
- **Measurable impact:** Pending. Will confirm that `livekit-agents` and its plugins install cleanly on 3.12 in Phase 1.

## D-002: Ruff for lint, pytest for tests, no formatter config yet

- **Date:** 2026-11-26
- **Phase:** 0
- **Decision:** Use `ruff check` as the single linter and `pytest` as the test runner. Enable the `E`, `F`, `I`, `B`, and `UP` rule sets.
- **Alternatives rejected:** flake8 + isort + black (three tools to configure and keep in sync).
- **Why:** One fast tool covers linting and import sorting, and it matches the verification rule in `CLAUDE.md`.
- **Measurable impact:** Pending. Will be measured by the lint and test run times in CI-style checks.

## D-003: Own-key provider plugins (Deepgram, Groq) instead of LiveKit Inference

- **Date:** 2026-11-26
- **Phase:** 1
- **Decision:** STT `deepgram.STT(nova-3)`, LLM `groq.LLM(llama-3.3-70b-versatile)`, TTS `deepgram.TTS(aura-2-asteria-en)`, using our own API keys.
- **Alternatives rejected:** LiveKit Inference (billed against LiveKit credits, quota-limited on the Build plan); Deepgram Flux STT (built-in turn detection would couple STT and turn logic before we have a baseline).
- **Why:** Keeps spend at ₹0 and each provider's usage visible. Plugins are installed at livekit-agents 1.9.0.
- **Measurable impact:** Pending. Baseline P50/P95 E2E to be measured from `logs/metrics.jsonl`. Risk: Groq free-tier rate limits and one-time Deepgram credit.

## D-004: Local `v1-mini` turn detector + Silero VAD, VAD-mode interruptions

- **Date:** 2026-11-26
- **Phase:** 1
- **Decision:** `inference.TurnDetector(version="v1-mini")` for end-of-turn, Silero VAD, and `interruption.mode="vad"`.
- **Alternatives rejected:** VAD-only endpointing (interrupts users who pause mid-sentence); full `v1` model (cloud, quota-limited on Build plan, falls back to v1-mini at the limit anyway); `adaptive` interruption mode (default in dev, relies on LiveKit Inference quota).
- **Why:** Runs on local CPU for free and keeps results reproducible across eval runs. Trade-off: `v1-mini` uses audio only, and VAD mode may treat a cough or "uh-huh" as a barge-in.
- **Measurable impact:** Pending. Compare end_of_turn_delay and false-interruption count against `v1`/adaptive in Phase 4.

## D-005: Log the SDK's own per-turn metrics, whitelisted, one JSONL line per turn

- **Date:** 2026-11-26
- **Phase:** 1
- **Decision:** Subscribe to `conversation_item_added` and log `transcription_delay`, `end_of_turn_delay`, `llm_node_ttft`, `tts_node_ttfb`, `e2e_latency` via a field whitelist, merged into one line per turn.
- **Alternatives rejected:** Computing E2E ourselves by summing component timings (an estimate that can drift from reality); the deprecated session-level `metrics_collected` event; logging whole metrics objects (could carry text or new fields).
- **Why:** The SDK measures E2E from end of user speech to start of agent response, matching our definition. A whitelist means a new SDK field can never leak PII (DPDP). JSONL append survives crashes and loads straight into pandas.
- **Measurable impact:** Pending. Caveat: `e2e_latency` is "agent began responding", so it may omit client-side playback and network delay. Cross-check against a recorded session in Phase 5.

## D-006: Exclusion constraint for double-booking, not app-level checks or row locks

- **Date:** 2026-11-26
- **Phase:** 2
- **Decision:** `EXCLUDE USING gist (practitioner_id WITH =, tstzrange(start_time, end_time) WITH &&) WHERE (status = 'booked')` on `appointments` (needs `btree_gist`).
- **Alternatives rejected:** `SELECT` then `INSERT` in app code (race: two callers both see the slot free); `SELECT ... FOR UPDATE` (locks existing rows, cannot lock a slot that does not exist yet); advisory locks (correctness would depend on every code path remembering to take them).
- **Why:** The database is the only component that sees all concurrent writers, so it is the right arbiter. Half-open `[start, end)` ranges allow back-to-back slots; the `WHERE status = 'booked'` filter lets cancellation free a slot.
- **Measurable impact:** Verified on real Neon: 20 concurrent inserts for one slot gave exactly 1 success and 19 `ExclusionViolationError`.

## D-007: asyncpg + plain SQL schema file instead of an ORM or Alembic

- **Date:** 2026-11-26
- **Phase:** 2
- **Decision:** `asyncpg` with hand-written SQL, `schema.sql` applied by a small `migrate.py` in one transaction. `statement_cache_size=0` and `SET LOCAL search_path` for Neon's PgBouncer pooler.
- **Alternatives rejected:** SQLAlchemy/ORM (extra layer to explain, hides the constraint behavior we need to show); Alembic (migration-history overhead for one schema and one developer); psycopg3 (fine, but asyncpg is the more common async choice and faster).
- **Why:** Fewer moving parts, and every query is visible in an interview. Transaction-pooled connections drop session state, so per-transaction `SET LOCAL` and no prepared-statement cache keep behavior correct.
- **Measurable impact:** Pending. Revisit migrations (Alembic) if the schema starts changing after Phase 3. Known limit: re-running `migrate` on an existing schema fails and rolls back.

## D-008: Tests run on real Neon in a throwaway schema

- **Date:** 2026-11-26
- **Phase:** 2
- **Decision:** Each DB test module creates `test_<random>` schema, migrates into it, and drops it afterwards.
- **Alternatives rejected:** Mocked DB (cannot prove the exclusion constraint or concurrency); a separate Neon branch for tests (cleaner isolation but more manual setup); a local Docker Postgres (extra install, differs from production Neon).
- **Why:** The guarantees we claim live inside Postgres, so only a real Postgres can prove them. A throwaway schema keeps seed data untouched.
- **Measurable impact:** DB suite takes about 25-50 s because of remote round trips. If Phase 5 needs faster runs, consider a local Postgres for unit tests only.

## D-009: Generic code, one diagnostic clinic as seed data

- **Date:** 2026-11-26
- **Phase:** 2
- **Decision:** The demo is "Sunrise Diagnostic Centre" with 3 doctors on morning (08-11), afternoon (12-15), evening (16-19) shifts and 4 services, all in `seed_data.json`. Code stays clinic-agnostic.
- **Alternatives rejected:** A diagnostic-only agent with hard-coded behavior (breaks rule #9 and the "swap the JSON, get a dental clinic" claim); a multi-specialty demo with many clinics (less realistic, harder to explain on a call).
- **Why:** One concrete clinic makes demos and evals feel real, while data-driven code keeps the project reusable. Non-overlapping shifts mean Phase 5 evals must create deliberate collisions (same doctor, same slot) to exercise the constraint.
- **Measurable impact:** Pending. Seed loader is idempotent (second run adds 0 clinics).

## D-010: 5-minute slot grid computed in SQL

- **Date:** 2026-11-27
- **Phase:** 3
- **Decision:** Free slots are every 5-minute start inside a working window where the service fits, minus overlaps with booked appointments, computed by one SQL query (`generate_series`). `book` validates against the same query.
- **Alternatives rejected:** A fixed grid per service length (15/20/30 min services would not share slots); storing pre-generated slot rows (goes stale, needs a job to refill, duplicates the constraint's job); computing slots in Python (two sources of truth for "is this a real slot").
- **Why:** One grid fits every duration the clinics use, and a single query powers both `check_availability` and booking validation, so they cannot disagree. Back-to-back slots stay allowed because ranges are half-open.
- **Measurable impact:** Verified: 33 slots for a 20-min service in a 3-hour shift, no slot spills past shift end. Cost: a long day returns many slots, so the tool layer must offer only a few (Turn 5).

## D-011: An idempotency key only counts while its appointment is still 'booked'

- **Date:** 2026-11-27
- **Phase:** 3
- **Decision:** The "already done" lookup joins the key to its appointment and requires `status = 'booked'`. When a patient re-books a slot they earlier cancelled, the stale key is re-pointed at the new appointment (`ON CONFLICT DO UPDATE`).
- **Alternatives rejected:** Trusting any existing key (found in review: it confirms a booking that was cancelled, which breaks "never confirm uncommitted writes"); deleting the key on cancel (loses the audit trail and races with retries); adding a time-to-live to keys (a patient could be wrongly refused or wrongly confirmed near the boundary).
- **Why:** The key answers "did this exact request succeed and still hold?". If the appointment is gone, the honest answer is no.
- **Measurable impact:** Verified: book, cancel, book again gives a new appointment ID with one key row. 20 identical concurrent requests produce exactly 1 booking and 19 replays.

## D-012: Cancel is naturally idempotent and every lookup is scoped by phone

- **Date:** 2026-11-27
- **Phase:** 4a
- **Decision:** `cancel` is one `UPDATE ... WHERE id AND patient_phone AND status = 'booked' RETURNING id`, with no key-table row. `find_appointments` and `cancel` both include the phone in the SQL. A wrong ID and someone else's appointment both return `not_found`; an unknown phone returns an empty list.
- **Alternatives rejected:** A key row for cancel (the key table points at an appointment, and a repeat cancel changes nothing anyway); reading the row, then updating (two cancels could both pass the check); letting callers search by name or list by date (leaks other patients' data, DPDP).
- **Why:** The status condition makes a repeat cancel a no-op that reports `already_cancelled`. Putting the phone in the query means the database enforces ownership, so a prompt mistake cannot expose other patients.
- **Measurable impact:** Verified: wrong phone changes nothing, double cancel is safe, a cancelled slot is free again.

## D-013: Reschedule is one transaction that cancels first, then inserts

- **Date:** 2026-11-27
- **Phase:** 4b
- **Decision:** `reschedule` runs cancel old, insert new, write key in one transaction. The retry check (live key) runs before the old-status check, and the old appointment is read whatever its status.
- **Alternatives rejected:** Two separate calls (a crash between them leaves no appointment); insert first, then cancel (a move to an overlapping time on the same doctor is rejected by the exclusion constraint because the old row still holds the range); checking status first (a retry after success would see the old row cancelled and report "not found" for a move that worked).
- **Why:** The transaction makes the move all-or-nothing, and cancel-first lets the constraint judge only other patients. If the insert fails, the rollback restores the old booking with no cleanup code.
- **Measurable impact:** Verified: 10 patients moving into one slot gave 1 winner and 9 `slot_taken`, and every loser kept their original booking. **Known limit:** many identical requests for one appointment are released one at a time (about 0.3 s each at 161 ms per round trip), so 20 at once exceeded our 3 s query cap. Kept the cap; the test uses 5. Revisit in Phase 4 if one-statement queries cut the round trips.

## D-014: Neon database moved from us-east-1 to ap-southeast-1 (Singapore)

- **Date:** 2026-11-27
- **Phase:** 3
- **Decision:** Recreated the Neon project in ap-southeast-1, the closest region for users in India.
- **Alternatives rejected:** Staying in us-east-1 (about 500 ms per query round trip, which would consume most of the 800 ms latency budget on any tool call); a region in Europe (closer than the US but still farther than Singapore).
- **Why:** Every booking tool call costs several database round trips, so distance multiplies. Region should have been chosen in Phase 2.
- **Measurable impact:** Median round trip 500 ms to 161 ms; full test suite 300 s to about 170-270 s. `book()` still makes about 6 round trips (about 1 s), so a filler phrase is still needed and Phase 4 should reduce round trips.

## D-015: Phase 1 latency baseline (no tuning), the "before" for Phase 4

- **Date:** 2026-11-27
- **Phase:** 1 (measured), 4 (to improve)
- **Decision:** Freeze the first untuned measurement as the baseline: `lk agent console`, Deepgram nova-3 STT, Groq `openai/gpt-oss-120b`, Deepgram aura-2 TTS, Silero VAD, turn detector v1-mini, 29 user turns, no tools. Raw lines kept in `logs/baseline_phase1_console.jsonl` (numbers only, gitignored).
- **Alternatives rejected:** Tuning before measuring (no way to prove any change helped); using single best turns (hides the tail).
- **Why:** Phase 4 claims must be before/after on the same metric definition (end of user speech to first audible agent byte).
- **Measurable impact:** E2E median 1.81 s, P95 3.82 s (targets 0.8 s and 1.5 s). Medians: end_of_turn_delay 0.77 s, transcription_delay 0.51 s, LLM TTFT 0.48 s, TTS TTFB 0.39 s. 7 of 29 turns had end_of_turn_delay near 2.5 s (a suspiciously tight cluster, likely a turn-detector cap; unverified). Caveats: console mode has no WebRTC network leg, and this run had no tool calls, so tool turns will be slower.

## D-016: Tools take names, code resolves them; clinic facts and a 7-day calendar go in the prompt

- **Date:** 2026-11-27
- **Phase:** 5a
- **Decision:** Tools accept `service` and `doctor` as spoken names; `resolve()` matches exact first, then a unique substring, and refuses to guess (the error lists the valid options). Dates are passed as `YYYY-MM-DD`, picked from a 7-day calendar written into the prompt at call start. Tools return one short sentence of at most 5 evenly spaced times.
- **Alternatives rejected:** Letting the model pass numeric ids (it would invent or misremember them and silently book the wrong thing); letting the model compute dates (calendar errors); returning every free slot (about 33 per doctor per day, unusable by voice and costly in Groq tokens).
- **Why:** Names are what the caller says, and ids are an internal detail. A wrong name fails loudly with options; a wrong id fails silently. Clinic names and services come from database rows, so a different clinic needs no code change (rule 9).
- **Measurable impact:** Two tool schemas total about 800 characters (about 200 tokens), guarded by a test (under 1,200) because they are re-sent every turn against an 8K tokens/minute cap. Unverified until the live run: how `gpt-oss-120b` behaves with strict schemas.

## D-017: One database pool per call, opened in the background; honest degraded mode

- **Date:** 2026-11-27
- **Phase:** 5a
- **Decision:** The pool is created inside the job's entrypoint as a background task while the voice models load. If it fails, the agent still answers, with a prompt that says the scheduling system is unavailable, and tools return a plain failure message.
- **Alternatives rejected:** A pool at worker start (an asyncpg pool is bound to the event loop that creates it, and prewarm runs outside the job's loop; each call also runs in its own process, so it could not be shared anyway); a connection per tool call (about 2 s connect time each); crashing the call on startup failure (the caller hears silence).
- **Why:** Opening in the background overlaps the roughly 2 s connect with model loading, and degrading honestly follows rule 3: never imply a booking can happen when it cannot.
- **Measurable impact:** Pool cost is paid once at call start, not per turn. A down database now gives a spoken apology instead of a dead line (tested with a failed startup future).

## D-018: Writes are two steps: prepare stores one pending action, confirm takes no arguments

- **Date:** 2026-11-28
- **Phase:** 5b
- **Decision:** `prepare_booking`, `prepare_cancel`, `prepare_reschedule` validate and store ONE `PendingAction` in per-call state and return the read-back sentence. `confirm_pending()` has no parameters and executes exactly the stored action. Every prepare clears the previous pending action first (even if it then fails), pending actions expire after 90 s, and `discard_pending` clears on "never mind". An unknown outcome (timeout, dropped connection) keeps the action pending for an identical retry (same idempotency key), capped at 3 attempts.
- **Alternatives rejected:** One `book_appointment(..., confirmed=True)` tool (the model can set the flag without asking, and can change a detail between read-back and write); merging cancel and reschedule into one tool where a missing time means cancel (a forgotten argument would destroy a booking); letting the model write the success sentence (a hallucinated "booked" is the failure we exist to prevent).
- **Why:** What is read back is, by construction, what is written, and "Confirmed" text is produced by code only when the database returned an id. Clearing on every prepare closes the hole where an old request is confirmed by a later, unrelated "yes".
- **Measurable impact:** Tested without an LLM: nothing is written by prepare, the row equals the read-back, a lost reply plus retry gives one row, a taken slot is reported not overwritten, and a dead database never produces "Confirmed". **Known limit:** the code cannot hear "yes"; the prompt must make the model call confirm only after a clear yes. Phase 5 evals must test this (including a caller who says "no" or "wait").

## D-019: Full phone number read back; fillers via the SDK; seven tools cost about 700 tokens

- **Date:** 2026-11-28
- **Phase:** 5b
- **Decision:** The read-back speaks the whole phone number digit by digit. Slow database steps use the SDK's `ctx.with_filler(text, delay=0.4)` with fixed phrases, and `confirm_pending` calls `ctx.disallow_interruptions()`. The `livekit-agents` requirement is now `>=1.9,<2` because `with_filler` is used.
- **Alternatives rejected:** Last-4-digits read-back (cannot catch a misheard digit earlier in the number; the privacy gain only matters on speakerphone); a hand-written filler timer (the SDK version only speaks after the session has been idle for the delay, so it cannot talk over the caller); LLM-written fillers (a second LLM call costs tokens and latency); leaving writes interruptible (a barge-in could abort a write mid-way).
- **Why:** Speech-to-text errors in phone numbers are the most damaging mistake, and they are only catchable if the caller hears every digit. Digits are spoken to the caller and never written to logs.
- **Measurable impact:** The seven tool schemas total 2,753 characters (about 700 tokens), re-sent on every request against Groq's 8K tokens/minute cap, so a test caps them at 3,000 characters. Unverified until the live run: that the filler fires at the right time and that `gpt-oss-120b` uses the tools correctly.

## D-020: Code resolves days and times; the model passes what the caller said

- **Date:** 2026-11-29
- **Phase:** 5
- **Decision:** `parse_day` and `parse_time` accept natural speech (monday, tomorrow, the 15th, 5 december, 10 am, 2:30 pm, ISO) and resolve it against today's date in the clinic's time zone. The prompt carries only today's date, not a calendar, and tells the model never to ask for a format.
- **Alternatives rejected:** Telling the model to emit `YYYY-MM-DD` from a 7-day list (in the first live call the list was missing, so the model asked the caller for a date format, the worst experience reported); letting the model do date arithmetic (calendar errors); a keyword gate on intent (the model interprets meaning, code only validates structure).
- **Why:** Format demands tire callers, and a date list costs tokens on every request. The read-back always speaks the fully resolved date and AM/PM, so a misread day or time is audible to the caller.
- **Measurable impact:** 20 phrasings resolved and 6 unclear ones asked "which day?" in tests. Live behavior with real voice still to be confirmed.

## D-021: The read-back is spoken by code, with a delivery receipt, and the model stays silent after it

- **Date:** 2026-11-30
- **Phase:** 5
- **Decision:** `prepare_*` tools speak the exact stored read-back through `session.say(..., allow_interruptions=False)` and raise `StopResponse`, so the model adds nothing. `confirm_pending` refuses unless that speech finished and was not interrupted (a delivery receipt on the pending action). A correction must go through a new prepare call, which replaces the stored action.
- **Alternatives rejected:** Letting the model paraphrase the read-back (reproduced: after a corrected phone number it spoke a new read-back from memory without storing it, so spoken and stored values diverged); a model-supplied "confirmed" flag (not evidence); making the read-back interruptible (a cut-off disclosure cannot count as heard).
- **Why:** What the caller hears must be exactly what would be written (CLAUDE.md rule 4, and LiveKit's guidance that required output is owned by code while the model owns understanding). It also removes one LLM request per prepare step.
- **Measurable impact:** Replay with a wrong phone then a correction: the second read-back spoke the corrected number and the stored action matched it (tested, including the written row). Token cost of the same 7-turn booking fell from about 47K (first live call) to about 11K. A caller's "yes" during the roughly 8 s read-back waits until it ends, which is accepted for safety.

## D-022: gpt-oss-120b on Groq produces run-on replies; mitigations and a draft cutter

- **Date:** 2026-11-30
- **Phase:** 5
- **Decision:** Keep `openai/gpt-oss-120b`, but set `parallel_tool_calls=False`, `temperature=0.3`, `max_completion_tokens=300`, forbid words beside a tool call in the prompt, and add `DraftCutter` in `llm_node`, which cuts a reply at the first sentence end glued to more text ("?May", ".Reference") or a run of dots, while keeping "p.m." and "Dr." intact.
- **Alternatives rejected:** `reasoning_effort="medium"` (measured 1 clean reply in 5, versus 0 in 5 at low, so no real gain for more tokens); `gpt-oss-20b` and `qwen/qwen3.8-27b` (blocked at the Groq organization level, so untested); trusting prompt wording alone (the glitch was reproduced by calling Groq directly with no LiveKit involved, and its own reasoning said "we should stop" while the reply continued).
- **Why:** The repeated questions and "User didn't respond yet." text come from the model's output, not from our pipeline. The cutter makes the failure inaudible; it is hygiene on output, not intent classification. Each cut is logged without any text.
- **Measurable impact:** Raw API trials of the exact conversation: 0 of 5 clean replies at low effort and 1 of 5 at medium. With the changes, a 7-turn replay gave exactly 7 spoken messages. **Open:** enable another model in Groq settings to compare; the cutter is a safety net, not a substitute for a reliable model.

## D-023: Deepgram numerals on, and text sanitised before the voice

- **Date:** 2026-11-30
- **Phase:** 5
- **Decision:** `deepgram.STT(..., numerals=True)` so spoken digits arrive as digits (the default was off). Before text-to-speech, runs of dots and non-breaking or thin spaces are replaced.
- **Alternatives rejected:** Leaving numbers as words for the model to convert (a likely source of the misheard phone number); `smart_format` (also reformats phone numbers and times in ways our parsers do not expect).
- **Why:** Phone digits are the most damaging transcription error, and the model was seen emitting dot runs and special spaces that a voice should not be asked to pronounce.
- **Measurable impact:** Unverified with real voice. The sharp noise reported in the first 10 seconds is **not confirmed fixed**: the dot-run theory is only a hypothesis and the greeting audio itself has not yet been inspected.

## D-024: Phase 5 runner: scripted callers, the database decides, clock-independent scenarios

- **Date:** 2026-11-30
- **Phase:** 5
- **Decision:** `src/evals/run.py` drives the real agent (real LLM, real tools) in text mode on a throwaway schema with scripted callers. A scenario passes only if the final set of appointment rows equals the expected set exactly (status, start, service, doctor, phone). A second check fails any run that claims success ("booked", "confirmed") without a `Confirmed:` tool output. Scenarios use placeholders ({WD1}..{WD4}, {SAT}) for upcoming working days, so results do not depend on the hour or weekday the suite runs. A pacer holds usage under 6,500 tokens per minute. After the script ends, the caller says "Yes." (at most twice) if the agent just asked "Is that correct?".
- **Alternatives rejected:** Judging by what the agent says (CLAUDE.md: "the agent saying booked is not enough"); an LLM-simulated caller (doubles token cost and adds a second source of variance; kept as a later option); fixed weekday names (the first run failed because "Monday at 5 pm" meant a time that had already passed today).
- **Why:** The database is the only honest witness. Auto-affirming a read-back cannot hide an error, because a wrong read-back that gets agreed to produces a wrong row, which fails the exact-state comparison.
- **Measurable impact:** About 4.2K to 5.2K tokens per scenario, no 429s, zero cutter hits in most scenarios. First full run on gpt-oss-120b: 9/13. The four failures were one scenario typo, two harness turn-budget limits, and real agent friction (below).

## D-025: Availability answers for a named time; doctor chosen when unambiguous; no double confirmation

- **Date:** 2026-11-30
- **Phase:** 5
- **Decision:** `check_availability` takes `at_time` and answers yes or no for that exact time, with the 3 nearest free times if not. `prepare_booking` takes an optional doctor: if exactly one doctor offers the service (from `practitioner_services`), that doctor is used, otherwise the tool asks which of the named doctors. The prompt now says: never ask the caller to confirm yourself (the prepare tool does), look up cancellations by phone and day first, and use a service the caller already named.
- **Alternatives rejected:** Returning more sample times (any sample list can look like the full list); letting the model guess the doctor (silent wrong booking); keeping both a model-asked and a system-asked confirmation (the cancel flow asked twice).
- **Why:** In a replay, a model concluded "5:30 isn't free" only because 5:30 was not among five sample times. Code can answer the exact question; the model cannot infer it.
- **Measurable impact:** The four first-run failures went to 6/6 passing after the fixes (including two controls). The tool schemas stay under the 3,000-character budget (2,991).

## D-026: Model choice stays openai/gpt-oss-120b (qwen3.8-27b and gpt-oss-20b rejected)

- **Date:** 2026-11-30
- **Phase:** 5
- **Decision:** Keep `openai/gpt-oss-120b` with reasoning_effort low, temperature 0.3 and the DraftCutter.
- **Alternatives rejected:** `qwen/qwen3.8-27b`: full run 2/13. In the first 5 scenarios it told callers "Dr. Nair is a cardiologist and doesn't do blood tests" (a wrong claim about the doctor, which the tools never said) and then asked "which doctor?" again after the caller had named one. 7 more scenarios crashed on Groq 429s, so only the first 6 results count as model evidence. Prompt tokens were also 52% higher than gpt-oss. `gpt-oss-20b`: 429s and repeated tool errors in a 7-turn replay.
- **Why:** The database decides pass or fail. Qwen was fast (P50 0.96 s) and wrote short replies (avg 11 output tokens), but it invented facts about doctors, and that is a correctness failure speed cannot offset.
- **Measurable impact:** gpt-oss-120b: 9/13 on its first run, then 6/6 on the failed and control scenarios after the fixes in D-025. Still to run: all 13, then 40-50 scenarios.

## D-027: DraftCutter releases only complete sentences

- **Date:** 2026-11-30
- **Phase:** 5
- **Decision:** `DraftCutter` holds back the sentence being written and releases it when a real sentence break arrives. When it cuts a second draft, it drops the interrupted unfinished sentence. A flush at the end of the stream releases the final sentence. A lone fragment is kept only if nothing else was said, because silence is worse.
- **Alternatives rejected:** Cutting character by character (it left "Have any" at the end of a booking confirmation in the 20-scenario run); asking the model to stop (the same defect appeared even with low randomness and reasoning effort).
- **Why:** In streaming, a cut mid-sentence can't be taken back, so only complete sentences should go out.
- **Measurable impact:** In the run that showed the fragment, correct_twice now ends cleanly. The first sentence reaches TTS about one sentence-length later than before, which I still need to measure in voice mode. Tests: 39 in test_receptionist.py, including a "Have any" case.

## D-028: Tool values must come from what the caller said; a question ends the model's turn

- **Date:** 2026-12-01
- **Phase:** 5 (found in the first live call after Phase 4 prep)
- **Decision:** (1) In `llm_node`, if the model's reply contains a question and a tool call, the tool call is dropped, so the caller's answer comes first. (2) `prepare_booking` and `prepare_reschedule` ignore a doctor whose name the caller never said, and code then asks or auto-picks the only option. (3) Every tool that takes a phone number refuses one whose last 10 digits are not in the caller's own words (spelled-out digits count).
- **Alternatives rejected:** More prompt wording (the model already had "never call a tool until you have every value" and still guessed); checking only the final read-back (it comes after the wrong choice has been made for the caller).
- **Why:** In the live call, the agent asked "Dr. Sharma or Dr. Nair?" and about half a second later called `prepare_booking` with Sharma, answering its own question. Code can check that a value appears in the transcript. The model can't be forced to.
- **Measurable impact:** 3 new unit tests (42 in test_receptionist.py). The scenario check on 7 affected scenarios could not run because the Groq daily limit on gpt-oss-120b is used up.

## D-029: One question per reply; interruption needs 2 words; digit pieces; richer call log

- **Date:** 2026-12-03
- **Phase:** 5 (second live call)
- **Decision:** (1) `DraftCutter` stops a reply after its first complete question. The prompt says one question per turn. (2) The prompt tells the model that a phone number may arrive in pieces: with fewer than 10 digits it says only "Go ahead." (3) `digits_said` understands "double five" and "triple nine". (4) Interruption now needs 0.7 s of sound and at least 2 transcribed words (was 0.5 s, no word minimum). (5) `logs/metrics.jsonl` rows gain `reply_chars` and `interrupted` (numbers only).
- **Alternatives rejected:** A longer endpointing delay for everything (it adds latency to every turn to help one phase); `StopResponse` in the turn hook to hold partial digits (the held message may not enter the chat history, which the new doctor and phone checks rely on).
- **Why:** The second live call gave two questions in one reply (heard as a question, a pause, then another), a phone number needing repeats, and short replies heard only in part. For the cut-off replies the cause isn't proven: false barge-in is the likely candidate, and the new `interrupted` field settles it on the next call.
- **Measurable impact:** 6 new unit cases (48 pass in the two touched test files). Last call's E2E: 10 turns, median about 1.47 s, range 1.01 to 3.80 s. Not yet re-measured after these changes.

## D-030: The agent hangs up by itself, guarded by code

- **Date:** 2026-12-03
- **Phase:** 5
- **Decision:** A custom `end_call` tool. Code refuses unless (a) no action is waiting for the caller's answer and (b) the caller's last message is a goodbye or "nothing else" (a short regex list, or a bare "no"). It then speaks a fixed goodbye with interruptions off, and closes the session only when that speech is done. On session close the room is deleted so the caller is disconnected. Silence: after the 15 s away timeout the agent asks "Are you still there?" once, and hangs up on the second silence.
- **Alternatives rejected:** The SDK's prebuilt `EndCallTool` (the model decides alone, and its goodbye is model-written, so it could be cut or skipped); hanging up on a timer only (cuts off a slow caller).
- **Why:** A wrong hang-up is worse than a missing one, so the caller's own words must justify it, as with the doctor and phone checks.
- **Measurable impact:** 11 new unit cases. Two new scenarios (50 total): "Goodbye" ends with the code-spoken goodbye, and "Okay, thanks." after a booking makes the model try `end_call`, the guard refuses, and it asks "anything else?". The tool schema grew to 3,239 chars (cap 3,300), about 60 more tokens per request.

## D-031: Third live call: question check on raw text, softer hang-up guard, clinic hours in the prompt

- **Date:** 2026-12-03
- **Phase:** 5
- **Evidence (logs/metrics.jsonl, 27 rows):** a 34-char question was followed 3 s later by a 42-char reply that had no caller turn and 1 tool call. The model asked and acted in one response, and the D-028 guard missed it because the D-027 cutter holds back the last sentence: the "?" had not been released when the tool-call chunk passed. At the end of the call, a reply with 2 refused `end_call` attempts was followed by an 8-char "Goodbye!" in the model's own words, then "Are you still there?" twice (20 chars, 16 s apart), and the call closed only on the next request.
- **Decision:** (1) The question check reads the model's raw text, before the cutter. (2) `end_call` is no longer a ToolError the model can answer with "Goodbye!": a real farewell or a request to end ("cut the call", "hang up", "that'll be all", "I'm fine") hangs up; with a read-back waiting it is discarded and the goodbye starts "Nothing has been booked or changed."; a bare "no" with a read-back waiting is a correction (ToolError); anything else gets a code-spoken "Is there anything else I can help you with?". (3) Safety net: if the model says goodbye itself after a real farewell, the call closes once that speech ends. (4) The prompt's clinic block now lists each doctor's services and weekly hours (from `practitioner_hours`), and the prompt says to answer what it can and send fees, insurance, reports and medical advice to the front desk, never to claim a transfer. (5) The read-back is spoken after the filler context closes, so "One moment while I check" can no longer play after "Is that correct?". (6) The cutter cuts "number 1.Need to end?" (a digit, a dot, then a capital).
- **Alternatives rejected:** A fake "connecting you to staff" (there is no human or SIP line until Phase 6, so it would be a lie); inventing fees in the seed data (that's a business decision; it can be added as a `services.fee` column later).
- **Measurable impact:** 69 tests in test_receptionist.py plus 1 in test_lookup.py. With the real model: fees_not_known now gives both specialties and hours and says fees go to the front desk; info_doctor_timings answers from the hours; caller_asks_to_end_call and hang_up_after_goodbye end with the code goodbye. Prompt grew about 150 tokens (about 6K tokens per scenario, up from about 5K). Still model-dependent: after a check it sometimes asks "Would you like to book it?" without first saying the time is free.

## D-032: Fourth live call: the "anything else?" loop, silence that never hung up, closed days

- **Date:** 2026-12-03
- **Phase:** 5
- **Evidence (logs/metrics.jsonl, 28 rows):** 7 rows are exactly 43 chars with 1 tool call: the code-spoken "Is there anything else I can help you with?". Each one was the model calling `end_call` and the guard refusing, three times in a row twice. The caller's "No, nothing" matched no farewell phrase ("nothing else" did, "nothing" alone did not), and the model's own "anything else?" earlier didn't count. Silence: the SDK sets the user to "away" once and keeps them there until they speak (`_update_user_state` ignores away→away), so after "Are you still there?" a silent caller never produced the second "away" the hang-up waited for. Each reply ("no") reset the counter, so it looped.
- **Decision:** (1) A reply made only of declining words ("no", "no, nothing", "nope, I'm good", "not really") is a goodbye when no read-back is waiting; "no preference" or "no, Tuesday" is not, because a word outside the decline list means a request. (2) If the agent's last message before the caller's words asked "anything else", `end_call` hangs up instead of asking again, so it's asked at most once. (3) After "Are you still there?" the guard calls `session.reset_away_timer()` (documented SDK API) so the next silent window fires "away" again and ends the call. At most 2 checks per call, so noise can't loop it. (4) `availability_text` on a day with no free times (closed Sunday or full) searches up to 7 days ahead and returns the next free day with sample times, plus "do not ask for a time on that day". (5) The out-of-scope answer is one exact sentence ending "Would you like to book an appointment?", instead of a "never say transferring" rule the model broke ("Can I connect you with a staff member?"). (6) The prompt says: once the service and the day are known, call `check_availability` before asking anything else (the first scenario run showed the model asking "What time would you like on Sunday?" without checking). (7) When the asked doctor is off that day, the result also lists other doctors free that same day, so the caller keeps their day. (8) With no doctor named, `prepare_booking` picks from the doctors *free at that exact time*, not all who offer the service: it asked "Dr. Sharma or Dr. Nair?" for 9 AM although Dr. Nair works evenings only, and on "Yes." asked again.
- **Alternatives rejected:** Trusting `end_call` with no guard (D-030's wrong-hang-up risk returns); growing the farewell regex phrase by phrase (it failed on the next real phrasing); our own asyncio timer for the second silence (duplicates the SDK's away timer and its pause-during-tools logic); computing closed weekdays from `practitioner_hours` (doesn't cover fully booked days; searching for free slots covers both).
- **Measurable impact:** 12 new unit cases in test_receptionist.py, 2 in test_lookup.py, 2 in test_actions.py. Up to 8 extra short DB queries, only when the asked day has no free time; 1 extra query when no doctor is named. 3 new scenarios (55 total). Real-model run before fixes 6–8: 8/10 (no_nothing_hangs_up, fees_then_book, fees_not_known and the hang-up scenarios pass; book_on_closed_sunday and doctor_not_working_saturday failed and led to 6–8). Rerun after 6–8 blocked: Groq daily limit used up (199,277 of 200,000).

## D-033: Migration to Miraya Clinic (dental, skin, hair OPD); the database was reset

- **Date:** 2026-12-03
- **Phase:** 2/5 (data model change after live calls)
- **Decision:** (1) The live database was wiped and reseeded with Miraya Clinic: 3 services (Dental, Skin, Hair Consultation, 15 min each), 4 doctors, schedules as rows. `practitioner_hours` is now `doctor_schedules`; the 14:00-17:00 break and Sundays are simply days and times with no row. (2) New columns, all data: `services.fee_inr`, `services.conditions` (what a caller says that the service treats), `practitioners.qualifications` and `pronouns`, `clinics.slot_step_minutes` (15) and `clinics.policy_note` (the procedures and flat-fee rules, injected into the prompt). (3) The slot grid is the clinic's `slot_step_minutes`, no longer the constant 5 in code, so 10:05 is not a bookable time. (4) The prompt lists each service with its fee in rupees, its conditions, and its doctors with pronouns and hours; fees are now answered by the agent. Insurance, reports and medical advice still go to the front desk. Procedures (root canal, scaling, peels, PRP, laser) are never booked: the agent offers that department's consultation. (5) The fee is not in the read-back (owner's decision): it is only for callers who ask. (6) The old Sunrise clinic lives on as `tests/fixtures/sunrise_seed.json` (5-minute grid) so the ~150 database tests keep their meaning and prove the same code runs two different clinics. `tests/test_miraya.py` checks the live seed. (7) `src/db/reset.py --yes` is the guarded reset (it deletes every appointment).
- **Alternatives rejected:** A fee column per doctor (both dentists charge the same, so per service loses nothing); keeping the 5-minute grid and filtering in code (the grid is clinic data); rewriting every old test for Miraya (it breaks 150 working tests for no extra coverage); `ALTER TABLE` migrations (all data was synthetic test data, and a reset is simpler and safer than a one-off migration).
- **Measurable impact:** Dental has 16 slots per day for Dr. Joshi and 12 for Dr. Sharma, last slots 13:45 and 19:45, no slots 14:00-16:45. 7 new tests in test_miraya.py. 55 scenarios rewritten for the new clinic (the last real-model results were for the old clinic and no longer count). The prompt carries more facts, so tokens per scenario need re-measuring.

## D-034: Miraya database redesign: doctors, patients, hard slot rules in the database, structured availability

- **Date:** 2026-12-03
- **Phase:** 2/3 (rework after the Part 2 spec)
- **Decision:** (1) Tables are now `clinics`, `doctors` (specialty, qualifications, pronouns, `consultation_fee_inr`, `treated_conditions text[]`), `doctor_schedules`, `schedule_exceptions` (doctor NULL = clinic-wide holiday; both times NULL = the whole day), `patients` (phone `+91XXXXXXXXXX` CHECK; unique on phone + normalised name, so a family can share a phone) and `appointments`. `services` and `practitioner_services` are gone: the specialty is a column on the doctor. (2) Rules live in the database, not in prompts: a CHECK for minutes in (0, 15, 30, 45) with seconds 0, a CHECK that `slot_end = slot_start + 15 min`, and a trigger (`appointments_inside_shift`) that rejects a slot unless `slot_start + 15 min <= shift_end` (so 14:00 and 20:00 can never be booked) and rejects doctor leave or a clinic holiday. A CHECK cannot read other tables, hence a trigger. (3) Partial unique indexes on (doctor, date, slot_start) and (patient, date, slot_start), both `WHERE status = 'booked'`, so a cancelled slot can be reused. `idempotency_key` is UNIQUE. (4) Idempotency key = sha256(action, clinic, doctor, date, HH:MM, normalised phone), with generations (`key`, `key:1`, ...) so booking again after a cancel works; a lost race first replays an identical request by key, only then reports a clash. (5) `booking_code` is `MRC-dddd`, random with retry on collision, spoken digit by digit; cancel and reschedule need the code plus the phone. (6) "Now" is always computed in Asia/Kolkata: past slots, slots starting within 15 minutes and slots beyond 30 days are rejected with their own codes. (7) `check_availability` returns a structured result: `closed_sunday`, `clinic_holiday_or_doctor_leave`, `lunch_break_14_to_17` (derived from the gap in the schedule, not hardcoded), `outside_clinic_hours`, `service_unavailable_in_shift`, `doctor_not_in_shift`, `slot_already_booked`, plus a detail sentence and the nearest valid alternatives; never a bare empty list. (8) Routing from a spoken condition to a specialty is deterministic code over `treated_conditions` (longest matching tag wins; a tie means the agent asks). (9) Reschedule is one transaction: insert the new row (`rescheduled_from_id` FK), then mark the old row `rescheduled`; if the new slot is taken the old booking stays booked. (10) `quoted_fee_inr` is copied from the doctor at booking time, so later fee changes never rewrite history. The fee stays out of the read-back. (11) The seed is idempotent: upserts on natural keys, re-running adds nothing.
- **Alternatives rejected:** timestamptz columns (clinic-local `date` + `time` match how the clinic thinks and avoid DST and timezone bugs in India-only data); an exclusion constraint on time ranges (a fixed 15-minute grid makes a plain unique index simpler and faster); letting the LLM pick the specialty from the prompt (non-deterministic); session-level `SET search_path` in tests.
- **Why:** The pooler lesson: Neon's pooler is PgBouncer in transaction mode, so a session-level `SET search_path` is not reliable; a test leaked one row into the live `public.appointments`. All code and tests now use `SET LOCAL` inside a transaction (`run_db`, `FakePool`).
- **Measurable impact:** Sunrise fixtures and 8 old test files removed; new test files for schema (30), booking (23, including 5 identical concurrent requests and 6 racing patients, repeated 3 times), availability (22, every reason code), lookup (63), seed. Live database reset again to clear the leaked row. The Groq scenario run is still pending (41 of 55, see memory).

## D-035: Part 3 test design and what it changed (named indexes, flat fee, IST, exceptions)

- **Date:** 2026-12-03
- **Phase:** 2/3 (verification)
- **Decision:** (1) **Named partial unique indexes** `uq_appointments_doctor_slot` and `uq_appointments_patient_slot`, both `WHERE status = 'booked'`. The name is what `asyncpg` reports in `constraint_name`, so code and tests tell "slot taken" from "patient double-booked" by name and not by parsing messages. Partial, so a cancelled or rescheduled row frees its slot instead of needing a delete. (2) **Flat fee per doctor** (`consultation_fee_inr`, copied to `quoted_fee_inr` at booking): the clinic charges per visit, not per minute or per procedure, so there is no price table to get wrong, and an old booking never changes when a fee does. (3) **IST enforced in code on a clock that is passed in**: "now" is converted to Asia/Kolkata before any past, 15-minute-lead or 30-day check, and every tool takes `now`, so tests pin the clock (including a UTC time that is already tomorrow in India). Alternatives: reading `datetime.now()` inside tools (untestable), timestamptz columns (see D-034). (4) **`schedule_exceptions`** is data: one row is a clinic holiday (doctor NULL) or a doctor's leave, whole day or a time range; the trigger refuses bookings on it and `diagnose` reports `clinic_holiday_or_doctor_leave`. Alternatives: deleting schedule rows for a holiday (loses the weekly pattern and the reason). (5) **Real PostgreSQL only**: a throwaway schema per test module with the production `schema.sql` and seed, `SET LOCAL search_path` per transaction (Neon pooler). SQLite would silently skip `TEXT[]`, `INTERVAL`, the trigger and partial indexes.
- **Found by the tests:** at 3 PM (inside the break) the nearest-three offered only 1:15, 1:30 and 1:45 PM, all before the break, and never 5 PM. `_nearest` now returns up to two slots after the wanted time and one before.
- **Measurable impact:** `tests/test_miraya_scheduling.py`, 29 cases, one per line of the Part 3 spec; every Part 2 and 3 rule is also asserted with raw SQL that bypasses the tools. The live database was reset to apply the index rename.

## D-036: Groq token budget: preemptive generation off, reasoning locked low, one LLM retry, leaner prompt, token telemetry

- **Date:** 2026-12-05
- **Phase:** 4 (latency and cost tuning)
- **Evidence (logs/metrics.jsonl, live call of 2026-12-03, 28 turns):** 15K-17K logged LLM tokens per minute against Groq's 8K TPM, about 66K per call against 200K TPD, so about 3 calls a day. 4 turns show about twice the input with no tool call: a preemptive request that finished and was thrown away. Output was 3,449 tokens for about 380 spoken tokens (hidden reasoning), and 4 replies hit the 300-token cap.
- **Cache probe (2026-12-05):** the real prompt plus 9 tool schemas sent to Groq 7 times, byte-identical. Every response: `prompt_tokens` 1,478, cached 0, and the raw non-streaming usage has `prompt_tokens_details: null`. Groq rejects `prompt_cache_key` (HTTP 400). So on our key Groq does not cache this prompt, and every input token counts against TPM and TPD.
- **Decision:** (1) `preemptive_generation={"enabled": False}` (owner's decision, after a bounded variant of 1 attempt and 5 s of speech was tried). (2) `reasoning_effort` locked to `"low"` on Groq (`GROQ_REASONING_EFFORT`), the lowest gpt-oss accepts, guarded by a test. (3) `SessionConnectOptions(llm_conn_options=APIConnectOptions(max_retry=1))` instead of 3. (4) Condition lists removed from the prompt (find_doctor_for routes in code), hardcoded clinic names removed from the instructions and the check_availability docstring (rule 9). (5) The prompt stays static: the date is its only changing part and comes last, guarded by a test. (6) metrics.jsonl gains `llm_cached_tokens`, `llm_reasoning_tokens`, `llm_requests`, `llm_cancelled`.
- **Alternatives rejected:** Bounded preemptive generation (keeps most of the latency win, but on an uncached prompt each discarded attempt costs the full ~1.5K tokens); a sliding chat_ctx window (changes the prompt prefix every turn; worthless now, harmful if caching ever works); `reasoning_effort="none"` (gpt-oss on Groq rejects it); a code-spoken `discard_pending` (saves one rare request, but "never mind, cancel my other one instead" would lose the second half).
- **Why:** With no cache, the only levers are fewer requests and fewer tokens per request. Preemptive requests and retries multiply requests; the prompt is re-sent in full on every one.
- **Measurable impact:** Static prefix 1,908 -> 1,753 tokens by o200k count (Groq counts the full request at 1,478). Requests per turn expected about 1.7 -> 1.4. Cost: about 0.2-0.5 s more LLM latency per turn without preemptive generation; measure on the next live call. Even after these fixes, about 6 turns a minute at ~1.5-2K uncached tokens per request exceeds 8K TPM, so a fallback provider is required (D-037).

## D-037: LLM fallback: Groq gpt-oss-120b, then Gemma 4 31B on LiveKit Inference; procedure names route by data

- **Date:** 2026-12-05
- **Phase:** 4 (resilience, after Groq limits were hit repeatedly)
- **Decision:** (1) `llm.FallbackAdapter([groq gpt-oss-120b, inference google/gemma-4-31b-it], sticky=True)`, built per call by `make_session_llm()`, so every call starts on Groq. Gemma gets the same caps (temperature 0.3, no parallel tool calls, 300 completion tokens) and no `reasoning_effort`: any value at all switches Gemma's reasoning on. (2) `logs/metrics.jsonl` gains `llm_models` per turn; the agent logs each availability change (a model name only). (3) `src/evals/run.py --model` accepts LiveKit Inference models (`INFERENCE_MODELS`); the default stays Groq, so eval runs never spend LiveKit credit by accident. (4) Procedure names added to condition tags in `seed_data.json` ("root canal" to Dental; "peel", "peels", "chemical peel", "laser" to Skin; "PRP" to Hair), upserted into the live database. "I need PRP" now routes to Hair (it routed to nothing before: the tag was only "PRP consult").
- **Evidence (9 core scenarios, text mode, final database state decides, 2026-12-05):** Gemma 4 31B 8/9, P50/P95 turn 2.73/4.27 s, 0 run-on cuts, 0 dropped tool calls, about 9.6K tokens and $0.004 per scenario. GPT-6 Luna (reasoning "none") 7/9, 2.92/5.33 s, 1 cut, 3 dropped tool calls, about 7.8K tokens and $0.0008. Both failed `no_nothing_hangs_up` the same way (after the availability check they did not go on to the read-back, so the scripted "Yes." came early); nothing was booked without a yes. Luna also looped "dental, skin or hair?" on a root canal request. Groq gpt-oss on the same 9 (2026-12-03, older prompt): 9/9, 2.11/5.06 s. A forced Groq failure (invalid key, HTTP 401) switched to Gemma, which answered in 0.63 s to first token.
- **Alternatives rejected:** LiveKit Inference `openai/gpt-oss-120b` (deprecated on both of its providers, retires 2026-12-18, no replacement listed); GPT-6 Luna (above); Cerebras gpt-oss-120b (free trial is 5 RPM and expires after 30 days); Gemini free API tier (free-tier data may be used by Google: patient data, DPDP); Groq `llama-3.3-70b-versatile` (shut down 2026-08-16); a non-sticky adapter (the caller could hear the two models alternate within one call).
- **Why:** Groq does not cache our prompt (D-036), so a normal day of calls can exhaust 8K TPM or 200K TPD; without a fallback the call goes silent. LiveKit Inference is zero data retention, billed to the free Build credit ($2.50/month, a hard cap), and Gemma is hosted by LiveKit itself, so no third-party route can be retired under it.
- **Measurable impact:** Groq outage or quota exhaustion no longer ends a call. Cost about $0.014 per 10-turn call on Gemma, so the credit covers roughly 170 fallback calls a month. Recovery probes: while Groq is marked down, each request also sends one background probe to Groq; a probe rejected with 429 costs no tokens. Open: the voice latency of Gemma, and the `no_nothing_hangs_up` behaviour gap, are measured on the next live calls.

## D-038: Endpointing max_delay 2.5 s -> 1.2 s (fixed mode)

- **Date:** 2026-12-06
- **Phase:** 4 (latency tuning, change 1)
- **Evidence:** LATENCY_LOG.md B1 (live call 00:43, 25 turns): `end_of_turn_delay` P50 0.89 s, P95 2.50 s; 6 of 21 turns sat at exactly 2.49-2.51 s, the turn detector's default `max_delay` (0.3/2.5 with the turn detector). The caller reported having to repeat what they said.
- **Decision:** `endpointing={"mode": "fixed", "min_delay": 0.3, "max_delay": 1.2}`.
- **Alternatives rejected:** Turning the turn detector off (loses its protection against cutting the caller off mid-thought); dynamic endpointing (adapts during the call, so before/after calls would not compare cleanly; try as a later separate change); `max_delay` 0.8 s (risks splitting phone numbers read in groups).
- **Why:** The detector holds a turn it doubts open until `max_delay`. Capping that wait removes the worst silences and keeps the detector's judgement for the normal case.
- **Measurable impact:** Expected: the six 2.5 s turns drop to about 1.2 s; E2E P95 about 4.3 s -> about 3 s; P50 changes little. Measure on the next live call with the same flows (`scripts/latency_report.py`), then record it in LATENCY_LOG.md. Watch for the caller being cut off during phone digits.

## D-039: A bare hour ("1") means the reading inside clinic hours, not AM

- **Date:** 2026-12-06
- **Phase:** 3 bug found in a live call (affects Phase 5 results)
- **Evidence:** Live call: for Skin on Tuesday the agent said "no slot at 1 PM, only 12, 12:15, 12:30". Reproduced on the live database: `1 pm`, `13:00` -> "Dr. Singh at 1:00 PM" is free; a bare `1` or `1:00` -> 1:00 AM -> `outside_clinic_hours`, and the "nearest" slots are the earliest of the day. Dr. Singh works 12:00-14:00 on Tuesday, so 1 PM was open the whole time. The log holds no words by design, so the exact string the model sent is inferred from this.
- **Decision:** `Clinic` gains `opens` and `closes` (earliest shift start and latest shift end, from the schedule rows `load_clinic` already fetches). `parse_time(text, clinic)`: a bare 1-12 becomes whichever of AM or PM falls inside those hours; if both do (a clinic open 12 hours or more) it raises "AM or PM?"; if neither does, it stays AM and the availability check says the clinic is closed then. An explicit AM/PM or a 24-hour time is never changed.
- **Alternatives rejected:** Always asking "AM or PM?" for a bare hour (an extra turn on every such call, and about ten existing tests and scenarios use 24-hour-looking strings like "11:00"); guessing PM for 1-6 (a hardcoded business assumption, rule 9); a prompt line "always pass AM or PM" (the model is not reliable at that, and the code is the safer layer).
- **Why:** The first reading that the code used silently changed the question, and the agent then told the caller something false ("no slot") with full confidence. Clinic hours are data, so the rule moves with the data.
- **Measurable impact:** Live database check: `1`, `1:00` and `1 pm` now all return 1:00 PM free. New tests in `tests/test_lookup.py`: bare hours resolve correctly for a 10:00-20:00 clinic, and a clinic open all day asks AM or PM.

## D-040: Run a tool's independent database queries together

- **Date:** 2026-12-06
- **Phase:** 4 (latency tuning, change 2)
- **Evidence:** LATENCY_LOG.md, call 01:14: the two slowest turns (3.6 s, 4.1 s) were tool turns. One Neon query costs 0.21 s from the dev laptop (`SELECT 1`), and `check_availability` ran three in a row (shifts, leave exceptions, free slots): 0.65 s.
- **Decision:** `diagnose` fetches shifts, exceptions and the scoped free slots with `asyncio.gather` when it is given a `Pool` (`_together`), then reuses those free slots in every branch that used to query them again. Given a single `Connection` (the booking transaction), it still runs them in order. The pool opens 3 connections up front (`min_size=3`), during model loading, so the first parallel call does not pay to open them.
- **Alternatives rejected:** One combined SQL statement (a large rewrite of tested SQL for the same saving); gathering inside the booking transaction (asyncpg allows one query at a time per connection, and the booking checks must stay in that transaction); leaving the pool at `min_size=1` (the first call measured 1.0 s while it opened 2 more connections).
- **Why:** The three queries do not depend on each other, so the cost is one round trip, not three. The write path (booking, cancel, move) is untouched: it still runs in one transaction under the database constraints.
- **Measurable impact:** `check_availability` against Neon from the laptop: 0.65 s -> 0.26 s (first call 1.0 -> 0.26 s with the warm pool). Costs 2 more connections per call (4 max). Part of the 0.21 s round trip is laptop-to-Neon distance; a deployed agent next to the database gains less. Measure the real effect on tool turns in the next live call.

## D-041: Measure what the caller waited for on every utterance (`heard_after`)

- **Date:** 2026-12-06
- **Phase:** 4 (instrumentation)
- **Evidence:** In the 01:51 call 8 of 17 records had no `e2e_latency`: the SDK leaves it out for every tool turn, so the turns the caller found slowest were invisible.
- **Decision:** `metrics_logger` listens to `user_state_changed` (end of the caller's voice, using the SDK's backdated `speech_timestamp`) and `agent_state_changed` to `speaking` (first audible audio), and logs `heard_after` = the difference, per utterance. A filler and the answer after it each get their own record, so the filler's wait and the answer's wait are both visible. The key is absent when there was no user turn (the greeting). Numbers only, no text.
- **Alternatives rejected:** Patching the SDK's `e2e_latency`; deriving it from per-stage sums (they omit tool time); timing tool calls only (misses the model hops).
- **Why:** CLAUDE.md defines E2E as end of the caller's speech to the first audible byte. This is that definition, for every turn. From now on LATENCY_LOG.md quotes `heard_after` next to the SDK's figure.
- **Measurable impact:** `scripts/latency_report.py` gains a `heard_after` row. Calls 1-3 have none, so the first call after this change is the new baseline for tool turns. 2 tests.

## D-042: Cancel and move find the appointment themselves (one fewer model request)

- **Date:** 2026-12-06
- **Phase:** 4 (latency tuning, change 3)
- **Evidence:** Call 3 (book, then cancel): tool turns made 2 LLM requests of 3-5K input tokens each, and the cancel flow chained `find_my_appointments` then `prepare_cancel`: two model first tokens (about 0.5-0.9 s each) plus two database steps before the read-back.
- **Decision:** `prepare_cancel(phone, day | booking_code)` and `prepare_reschedule(phone, day, at_time, current_day | booking_code)` look the appointment up in code. No match: one message that also fits a wrong phone (no probing for other people's bookings). Two matches: both are listed and the model must ask which; it never picks. Neither a day nor a code: it asks for one. The prompt now says to call the prepare tool directly; `find_my_appointments` stays for "what have I booked?".
- **Alternatives rejected:** Keeping the lookup and trimming tokens (the second model request remains); picking the first of several matches (could cancel the wrong visit); making the model pass a code it has not been given.
- **Why:** The lookup is deterministic, so code can do it inside the tool; the model hop only copied a value. The safety gate is unchanged: the read-back is spoken and `confirm_pending` still needs a clear yes, and ownership is still checked by phone.
- **Measurable impact:** Expected: one fewer LLM request (about 0.5-1.5 s and 2-4K tokens) on every cancel or move. New tests: found by phone+day for both tools, another phone sees nothing, two matches are listed, no identifier is refused. Verify with `heard_after` on the next cancel in a live call.

## D-043: Gemma 4 31B is the primary model, Groq gpt-oss-120b the fallback

- **Date:** 2026-12-06
- **Phase:** 4 (latency tuning, change 4)
- **Evidence:** Calls 3 and 4: Groq ran out of its 8K tokens-per-minute within 80-115 s both times (no prompt cache on our key, 13-20K tokens per minute), so every call changed model mid-call and one turn paid for the failed attempt (llm ttft 1.5-1.7 s). On Gemma, 4.5-5.3K of 5.6K input tokens were cached; its tool turns took 2.2-2.7 s against 3.1-4.9 s on Groq. gpt-oss spent its whole 300-token cap on hidden reasoning in 3 turns.
- **Decision:** `make_session_llm` orders the adapter `[Gemma, Groq]`, still sticky. Gemma is served by LiveKit Inference; Groq remains as the fallback when Gemma fails before any reply.
- **Alternatives rejected:** Keeping Groq first (the limit is hit in every call over 2 minutes); paying for Groq Dev tier (breaks the free-tier rule); dropping Groq entirely (no safety net).
- **Why:** A call should stay on one model from start to end. Gemma has no per-minute cliff here, caches the static prompt, and costs about $0.014 per call. It passed 8 of 9 core scenarios (D-037).
- **Measurable impact:** To verify on the next live call: no model switch (`llm_models` one entry), `llm_cached_tokens` high from turn 2, tool-turn `heard_after` at or below 2.7 s. Cost: LiveKit Inference credit instead of Groq quota; Groq quota is now free for scenario runs.

## D-044: A primary model with no first words in 4 s is replaced by the fallback

- **Date:** 2026-12-06
- **Phase:** 4 (latency tuning, change 5)
- **Evidence:** Call 5 (02:33): one Gemma turn had `llm_node_ttft` 12.7 s and a 14.3 s wait for the caller, with no error, no cancelled request and no switch to Groq. Gemma's normal first token is 0.4-1.5 s. The SDK's `FallbackAdapter(attempt_timeout=5)` is an httpx read timeout between bytes, so a provider that keeps the connection alive but sends no words never trips it.
- **Decision:** `_FirstTokenAdapter` / `_FirstTokenStream` wrap each attempt: if no text or tool call has arrived within `FIRST_TOKEN_LIMIT_S` (4.0 s), the attempt is cancelled and the adapter treats it as failed, so the next model (Groq) answers. After the first words there is no deadline.
- **Alternatives rejected:** Lowering `attempt_timeout` (does not fire on a live connection); a global turn timeout (also cuts a slow but healthy tool turn); retrying Gemma (a stall often repeats).
- **Why:** A 12 s silence on a phone call reads as a dead line; 4 s costs the caller one slow turn at most, and normal turns finish in under 1.5 s with a wide margin.
- **Measurable impact:** 1 test (stalled primary replaced, prompt primary untouched). Trade-off: sticky mode keeps the call on Groq after a switch, and Groq's 8K per minute limit then applies. Verify: `llm_node_ttft` max in the next calls stays under about 5 s.

## D-045: Preemptive generation back on (one attempt per turn)

- **Date:** 2026-12-06
- **Phase:** 4 (latency tuning, change 6)
- **Evidence:** Call 6 (45 turns, all on Gemma): a plain turn takes about 1.8 s: end-of-turn 0.6 + LLM first token 0.5-0.7 + TTS 0.4 + plumbing 0.3. The stages run one after another, so tuning each cannot reach the 0.8 s target. D-036 had turned preemptive generation off because every discarded attempt cost Groq tokens against an 8K per minute limit; Gemma has 600K per minute and cached 97% of its input in call 6.
- **Decision:** `preemptive_generation={"enabled": True, "max_retries": 1}`. The LLM starts on the early transcript while the end-of-turn wait still runs; if the words change, the draft is discarded and the real reply is generated as before. TTS is not preemptive (the SDK default). Verified in the SDK source: tool calls execute only after the speech is authorized, that is after the turn is confirmed, so a draft can never run `confirm_pending` or any database write.
- **Alternatives rejected:** `preemptive_tts` too (higher waste, a second change at once); the default 3 retries per turn (more discarded requests against the 100 requests per minute limit); leaving it off.
- **Why:** It is the only lever that removes time instead of trimming a stage: the first-token wait (about 0.6 s) overlaps the end-of-turn wait (about 0.6 s).
- **Measurable impact:** To measure on the next live call: `heard_after` and `e2e_latency` P50 against call 6 (2.41 s), and `llm_requests` and `llm_cancelled` per turn (cost of discarded drafts). Expected: -0.4 to -0.6 s.

## D-046: The success sentence is spoken by code, not by the model

- **Date:** 2026-12-06
- **Phase:** 3 (booking tools), found in live call 7
- **Evidence:** Call 7: `confirm_pending` returned "Confirmed ... M R C 6 4 2 4" and the row was written, but the model's next reply (one request, 13 output tokens) was "Take your time. Let me know when you are ready." The caller heard no confirmation and said "What?". The next turn read the same tool result correctly. The phrase is not in our code, so the model produced it.
- **Decision:** On success `confirm_pending` speaks "The appointment is booked. Your booking code is M R C ... Is there anything else I can help you with?" from code (`Outcome.say`, `session.say`) and raises `StopResponse`, the same pattern as the read-back in `stage()`. Failures and unknown outcomes still go to the model, because they carry alternatives and wording that depends on the case. The eval harness counts the code-spoken sentence as the confirmation.
- **Alternatives rejected:** a prompt rule ("always report the result"): a model that ignored a tool result once can do it again, and a longer prompt costs cache prefix. Retrying the LLM turn when its reply ignores the tool result: complexity, and a second wait.
- **Why:** The confirmation is the one sentence that must always be correct and always be spoken (rule 3). The model adds no value there, and removing its request saves about one LLM first token (0.5 to 1.9 s) per confirmed write.
- **Measurable impact:** 3 existing tests changed, all 109 receptionist and action tests pass. Verify in the next call: the confirm turn has `llm_requests` 1 (the confirm_pending call itself) and no second request, and the confirmation is heard right after "One moment while I do that."

## D-047: Tell a same-patient clash at once; let the caller choose between two appointments

- **Date:** 2026-12-06
- **Phase:** 3 (booking tools), found in live call 7b
- **Evidence:** (1) The caller asked for a second appointment at the same day and time as their first. The agent collected every detail, said "one moment while I check", and only then refused, because the clash was caught by the database constraint at confirm time. (2) Cancelling one of two appointments on the same day looped five times: `prepare_cancel(phone, day)` found two matches and had no argument for choosing, so each retry made the identical call and got the identical error.
- **Decision:** `check_availability` takes an optional `phone` (it must be a number the caller said) and, with a time, says at once that this patient already has an appointment then (`patient_clash`, one query). `prepare_booking` runs the same check with the patient name before the read-back. `prepare_cancel` and `prepare_reschedule` take `which` (a doctor, a specialty or a time) to pick among several matches; no match after filtering gives the normal "no appointment matches". One prompt sentence tells the model to ask for the phone first when the caller has or wants a second appointment.
- **Alternatives rejected:** refusing on phone alone (a family often shares one phone, and the database rule is per patient, so a different name is allowed); asking for the phone before anything else on every call (slower for every caller to protect a rare case); letting the model pick the match itself (it picks a guess; the read-back would then be the only guard).
- **Why:** The refusal must come when the caller has said the day and time, not after five more questions. A tool that reports an ambiguity must also accept the answer.
- **Measurable impact:** 2 new tests, ruff clean. The size budgets rise: tool schemas 4200 to 4500 characters, prompt 2900 to 3000 (about 70 tokens per request, cached). Cost: one more database query (about 50 to 150 ms) in `prepare_booking`. Verify: a second booking at the same time is refused in the turn after the time is said, and a cancel with two matches ends in one read-back.

## D-048: A phone number heard once in a call is reused for the clash check

- **Date:** 2026-12-06
- **Phase:** 3 (booking tools), follow-up to D-047 after live call 7b
- **Evidence:** The caller booked once (number given and read back), then asked for a second appointment at the same day and time. The agent asked for the phone number again before it would check. D-047's prompt line said "pass their phone (ask for it first)", and the model took it literally.
- **Decision:** `require_heard_phone` stores the number it has checked against the caller's words in `CallState.caller_phone`. `check_availability` uses it when the model passes none, so a clash with the caller's own appointment is told in the next turn with no question. The prompt asks for the number only if the caller has not said it in this call. Without a name, the clash text adds "if the booking is for a different person, carry on" (the database rule is per patient, and families share phones).
- **Alternatives rejected:** letting the model refuse from the chat history (it sees only this call: a booking from another call is invisible, and a failed or cancelled booking still looks real in the transcript; booking facts come from the database, rule 3); asking for the number at the start of every call (slower for every caller to serve a rare case).
- **Why:** Code already knows a verified number; making the caller repeat it is friction with no safety gain.
- **Measurable impact:** 1 new test (book, then a same-time check without a phone is refused). 163 receptionist and lookup tests pass. No extra query: the check was already in `check_availability`.

## D-049: A/B the speech-to-text network path (direct Deepgram vs LiveKit Inference)

- **Date:** 2026-12-06
- **Phase:** 4 (latency tuning, change 7)
- **Evidence:** Call 8 (34 turns): `transcription_delay` P50 0.65 s but P95 2.65 s, max 3.74 s; 4 turns near the end took 2.6 to 3.7 s for the final transcript, while the LLM stayed at 0.45 to 1.15 s first token (96-97% cached). Deepgram TTS first byte rose at the same moment (0.8 to 1.5 s against 0.37 s). D-045 gained little: `llm_cancelled` 0 in every turn and `preemptive_lead_time` 0.03 to 0.5 s, because the turn commits right after the late final transcript.
- **Decision:** `STT_PATH=plugin|inference` (default plugin) picks how the same Nova-3 model (English, numerals on) is reached: directly with our Deepgram key, or through LiveKit Inference. Every metrics row carries `stt_path`, so the comparison is one filter. A wrong value fails at start.
- **Alternatives rejected:** Deepgram Flux (`STTv2`) with its own end-of-turn model (changes the model and the turn detector at once; two variables, before the evaluation run); preemptive TTS (needs a lead time we do not have); `min_delay` 0.3 to 0.2 (at most 0.1 s per turn).
- **Why:** The variable cost is the transcript, not the LLM. One variable changes (the network path), the model stays, so a difference is attributable.
- **Measurable impact:** To measure: one call per path with the same script; `transcription_delay` P50, P95 and turns over 1.4 s, plus `heard_after` P50. Inference costs $0.0048 per minute from the $2.50 Build credit shared with Gemma. If Inference is not faster, the stalls are on the local network and the remedy is hosting the agent on LiveKit Cloud (Phase 6).

## D-050: Spoken times are turned into clock times by code

- **Date:** 2026-12-06
- **Phase:** 3 (booking tools), found in a live call
- **Evidence:** The caller said "eleven in the morning"; the agent replied "can you please say 11 AM". The prompt tells the model to pass times exactly as said, and `parse_time` accepted only digit forms (11, 11 am, 11:30), so the tool returned "could not understand" with the hint "e.g. 10 AM or 2:30 PM", which the model read out as a format demand.
- **Decision:** `spoken_time` normalises before the digit parser: number words (eleven, forty five), day parts (morning, afternoon, evening, night, noon), half past, quarter past and quarter to, o'clock and fillers (at, around). Digit forms pass through untouched. Any unknown word still means "not understood" (no guessing). The help text now says "ask again what time they would like", with no example format.
- **Alternatives rejected:** a prompt rule telling the model to convert times itself (the model would then change what the caller said, against "never change or round a time"; code is testable); a date/time NLP library (a dependency for about 40 lines, and it guesses on vague phrases such as "noon-ish" or "eleven or twelve", which must be asked again).
- **Why:** Callers say times in words; asking for a format is the worst kind of friction on a phone call.
- **Measurable impact:** 18 new cases (14 understood, 4 still asked again); 240 lookup, availability, action and receptionist tests pass. No latency change: pure string work.

## D-051: LiveKit Inference is the default speech-to-text path

- **Date:** 2026-12-06
- **Phase:** 4 (latency tuning, change 8)
- **Evidence:** D-049 A/B, same 12-turn script back to back (17:53 plugin, 17:56 inference): final transcript P50 0.49 s to 0.30 s (6 of 9 inference turns at 0.20 to 0.31 s; 8 of 10 plugin turns at 0.38 to 0.49 s); `heard_after` P50 2.14 s to 1.93 s. LLM and TTS unchanged. Small sample: one call each; P95 is a single turn per call and settles nothing.
- **Decision:** `STT_PATH` defaults to `inference` (Nova-3, English, numerals, through LiveKit Inference). `plugin` (direct Deepgram) stays as the fallback, one variable away.
- **Alternatives rejected:** keeping the plugin until a larger sample (the gap is consistent turn by turn, and switching back is one variable); Flux with its own turn detection (two changes at once, see D-049).
- **Why:** About 0.2 s off every turn for about $0.005 per minute, and the one-time Deepgram credit is no longer spent on speech-to-text.
- **Measurable impact:** Watch over the next calls: `transcription_delay` P50 near 0.3 s, turns above 1.4 s, and phone numbers read back correctly (accuracy is not in the metrics). Inference spend comes from the $2.50 Build credit shared with Gemma: check the dashboard before the Phase 5 evaluation run.

## D-052: Stage timing for tool turns, and min_delay 0.3 to 0.2

- **Date:** 2026-12-06
- **Phase:** 4 (latency tuning, change 9)
- **Evidence:** D-049 A/B: read-back turns are the slowest (heard 3.9 to 5.0 s on both paths), but the log could not say where that time goes. With Inference STT the final transcript arrives at 0.30 s (P50) and the turn ends at 0.61 s: the remaining gap is the endpointing `min_delay` of 0.3 s.
- **Decision:** (1) Each metrics row now has `llm_done_after` (seconds from the end of the caller's voice to each finished LLM request) and `tools_done_after` (to each finished tool batch). They are kept for the whole caller turn, so the read-back row shows the full chain: tool call written, tools done, `heard_after` (first audio). Negative values are preemptive requests that finished before the caller stopped. Numbers only: no tool names or arguments. (2) `min_delay` 0.3 to 0.2 s; `max_delay` stays 1.2 s, so a turn the detector thinks is unfinished (a phone number in pieces) still waits.
- **Alternatives rejected:** timing inside each tool (would only see the database, not the model writing the call or the speech after it); OpenTelemetry tracing (a new dependency and a backend to read it, for three numbers); dynamic endpointing (adapts within the call, so two calls stop being comparable, the reason D-038 chose fixed).
- **Why:** Measure the largest remaining delay before changing it; take the 0.1 s that is now visibly a fixed wait.
- **Measurable impact:** To verify on the next call: `end_of_turn_delay` P50 near 0.5 s (from 0.61), no cut-off phone numbers, and the stage split of every read-back. 1 new logger test.

## D-053: Conditions match by word stem; "not treated here" is said plainly

- **Date:** 2026-12-06
- **Phase:** 3 (booking tools), found in a live call
- **Evidence:** "I have itchiness, which service is it?" and "I have piles, which service?" both got "I don't have that information, the front desk can help". Two causes: `route_condition` matched exact phrases only ("itchiness" is none of "itchy skin", "scalp itching"), and its no-match reply ("ask what the visit is for") gave the model no way to say the clinic does not treat it, so it used the prompt's catch-all. A "which category" question may also have been read as an OTHER QUESTION, where the catch-all lives.
- **Decision:** Tags and the caller's words are compared by stem (one common ending removed: -iness, -ness, -ing, -ies, -s, -y), whole tags only. "itch" is a tag of both Skin and Hair on purpose: a tie makes the agent ask, unless the caller named one of the tied specialties ("itching on my skin"). No match now says: this clinic offers only these consultations, ask whether the problem fits one, never refer to the front desk. Prompt: find_doctor_for also answers "who treats X", and is a source for OTHER QUESTIONS (budget kept: one sentence shortened). Live database re-seeded (upsert, appointments untouched).
- **Alternatives rejected:** partial-tag matching ("pain" alone would route back pain to Dental); an embedding or LLM classifier (guesses, and the model must not choose the specialty: D-037); listing every word form in the data (endless, and still misses the next one).
- **Why:** A caller asking where a symptom belongs must get an answer from the clinic's own data, or a plain "we don't treat that here", never a referral away from a booking.
- **Measurable impact:** 7 new routing cases; 189 receptionist, lookup and seed tests pass (one database timeout, passed on re-run). The seed invariant now allows exactly one shared tag ("itch").

## D-054: The answer to "skin or scalp?" settles the specialty; waits are measured from the first stretch of speech

- **Date:** 2026-12-06
- **Phase:** 3 (booking tools) and 4 (measurement), found in a live call
- **Evidence:** The caller said "itchiness"; the agent asked "skin or scalp?"; the caller answered "skin" two or three times before it was accepted. `find_doctor_for` routed the latest words alone ("skin" is no tag), fell back to the condition, hit the Skin/Hair tie again and asked again (row 5: the same 44-character question, no tool). The tie-break of D-053 only knew specialty names, so "scalp" could never settle it. The caller also felt a 10 to 12 s wait on the first question, but `heard_after` said 2.46 s: that turn had 5 LLM requests and only 2 after the caller's last stretch of speech, so the clock started late.
- **Decision:** (1) `find_doctor_for` reads the latest words, then the condition together with them, then the condition, then the whole call; the first reading that settles one specialty wins, else the first tie. (2) A tie is settled by a word the caller said that only one tied specialty's own data uses (its name or its condition tags: "skin" for Skin, "scalp" for Hair). (3) The tie reply tells the model that the caller's answer is the specialty to book, without calling the tool again. (4) Metrics rows add `heard_after_first` (from the end of the caller's FIRST stretch of speech since the previous reply) and `user_segments`.
- **Alternatives rejected:** a hard-coded body-part map (code, not data: rule 9); letting the model pick after the question (the model must not choose the specialty: D-037); changing the interruption rule (2 words, 0.7 s) without evidence that the first "skin" fell inside agent speech.
- **Why:** A one-word answer to our own question must be enough. A wait the caller feels must be in the log.
- **Measurable impact:** 3 new routing cases (skin, scalp, still ambiguous), 1 logger test; 42 targeted tests pass. Open, to read in the next call: whether a single-word reply spoken over the agent is lost, and why 4 of 6 turns in this call waited the full 1.2 s `max_delay` (short answers like "skin" score low on the turn detector).

## D-055: A/B the text-to-speech network path

- **Date:** 2026-12-06
- **Phase:** 4 (latency tuning, change 10)
- **Evidence:** Call 10 stage split: on plain turns the reply text is finished at 0.9 to 1.4 s after the caller stops, but heard only at 1.6 to 2.1 s; TTS first byte was 0.42 to 0.60 s (0.30 to 0.39 s in earlier calls) plus about 0.3 s to playout. TTS still goes directly to Deepgram over the local network, the path that cost speech-to-text 0.19 s (D-049, D-051).
- **Decision:** `TTS_PATH=plugin|inference` (default plugin until measured) reaches the same Aura-2 Asteria voice directly or through LiveKit Inference (`deepgram/aura-2`, voice `asteria`, English). Rows carry `tts_path`. One shared `_path` check for both flags: a typo stops the agent at start.
- **Alternatives rejected:** preemptive TTS in the same step (two changes in one call: the A/B could not say which helped; it comes next); a different voice or model (changes what callers hear, and the variable).
- **Why:** The same one-variable test that moved speech-to-text, on the stage that is now the largest after the LLM.
- **Measurable impact:** To measure: one call per path, same script; `tts_node_ttfb` P50 and `heard_after` P50. Cost through Inference: $30 per million characters (about 0.02 US cents per call).

## D-056: Ship as a container for LiveKit Cloud; prewarm the VAD; metrics to stdout

- **Date:** 2026-12-06
- **Phase:** 4 (latency: remove the local network from the measurement) and 6 (packaging), pulled forward
- **Evidence:** Calls 11 and 12: speech-to-text stalled 2 to 5 s on BOTH paths within minutes, and the direct TTS once took 11.4 s for its first byte. The shared part is the network between this PC and every service, which code cannot fix. One call per path from this PC also gave opposite A/B results an hour apart (D-049 against calls 11-12).
- **Decision:** A Dockerfile from LiveKit's uv template, adapted: Python 3.12, `uv sync --locked --no-dev`, model files downloaded at build time into `/app` (`HF_HOME`), unprivileged user, `start` command. `.dockerignore` keeps `.env*`, `logs/`, `tests/`, docs and git out of the build context. The Silero VAD moves to `AgentServer(setup_fnc=prewarm)`, loaded once per worker process instead of at the start of every call (console runs the same hook). With `METRICS_STDOUT=1` (set in the image) each metrics row is also logged, so `lk agent logs` can read it; numbers only, as in the file.
- **Alternatives rejected:** keep measuring from the PC (stalls dominate the tail and every A/B); a self-hosted VM (a second platform to run, and LiveKit Cloud is free on the Build plan for 1,000 session minutes); shipping metrics to a database table (more code, and the session data would then live in two places).
- **Why:** The agent next to LiveKit, Inference and Deepgram keeps only the caller's own audio on the home network, over WebRTC, which is built for it. Every later A/B becomes repeatable, and the README benchmarks credible.
- **Measurable impact:** 3 new tests (stdout metrics carry no caller words; none unless asked; VAD prewarmed). `download-files` verified locally. Not yet built (no Docker on this PC; LiveKit Cloud builds it). Upload waits for the owner: it sends the code and the API keys to LiveKit Cloud.

## D-057: Parse the caller's choice and "noon" leniently

- **Date:** 2026-12-07
- **Phase:** 3 (booking tools), from the first cloud call
- **Evidence:** Cloud call 1. (a) Three bookings on one day; `prepare_cancel` listed them, the model sent a whole listed line back as `which` ("Skin with Dr. Ananya Singh at 1:30 PM"), and because it held a digit the whole string went to the time parser: "I could not understand that time" three times in a row. (b) "1 30 in the noon" parsed as 12:00: "noon" replaced the numbers said before it, a wrong time with no error.
- **Decision:** (a) `which` is searched for a time (`WHICH_TIME`) and that narrows the list; if more than one still match, the remaining words (minus filler such as "with", "at", "Dr") narrow by doctor or specialty. (b) "noon"/"midday" mean 12:00 only when no number came before them; after a number they mean PM, like "afternoon".
- **Alternatives rejected:** a prompt rule "send only the time" (the model can ignore it every time, and the prompt is at 2997 of 3000 characters); list the options with numbers and take "1"/"2" (a second format for the model to learn, and it breaks the read-back wording).
- **Why:** A tool should accept its own output as input. And a parser that guesses wrong silently is worse than one that asks.
- **Measurable impact:** 4 new time cases and one copied-line cancel test. Cloud call 1 lost 4 tool calls (about 40 s) to (a).

## D-058: Log each tool's own run time (`tool_s`)

- **Date:** 2026-12-07
- **Phase:** 4 (latency), from the first cloud call
- **Evidence:** Cloud call 1: the success line after a cancel came about 6 s after the model's sentence ended (`tools_done_after` 12.9 s). That field cannot tell a slow database apart from a tool that finished early but whose reply waited behind speech. The "One moment" filler played on the booking (a 27-character row) but not on the cancel, where the model spoke first.
- **Decision:** For every tool, `tool_s` = result made - call written, from the SDK's own timestamps on `FunctionCall` and `FunctionCallOutput` (paired by index). Numbers only: never the tool's name, arguments or output.
- **Alternatives rejected:** a timer inside `guarded()` (DB tools only, and the logger would have to reach into call state); logging tool names too (names plus timing reveal what the caller did; the order of rows is enough to tell steps apart).
- **Why:** Measure before fixing: a connection-pool fix and a filler fix are different changes.
- **Measurable impact:** 1 new test (value, reset per caller turn, no name, argument or output leaks). Read on the next cloud call: `tool_s` above about 1 s means the database; low `tool_s` with high `tools_done_after` means queueing behind speech.

## D-059: Fillers only after 1.0 s, and short

- **Date:** 2026-12-07
- **Phase:** 4 (latency)
- **Evidence:** Cloud call 2 (`LATENCY_LOG.md`). With `delay=0.4` the filler started about 0.7 s after the model's call (0.4 s idle plus TTS). Lookups finished about 0.5 s after the call, so 0.25 s into "One moment while I check." The read-back then waited about 2 s for the filler to end: heard at 3.5 s instead of about 1.5 s. Writes take about 1.35 s and lost about 1 s the same way.
- **Decision:** `FILLER_DELAY_S` 0.4 -> 1.0. Phrases shortened to "One moment." (lookups) and "Just a moment." (writes), constants `FILLER_CHECK` / `FILLER_WRITE`; the eval harness recognises them by the same constants. A test keeps both under 15 characters and the delay at 1.0 s or more.
- **Alternatives rejected:** keep 0.4 and interrupt the filler when the result arrives (cuts "One mom-" mid-word); no filler at all (CLAUDE.md rule 4, and a 2 s silence after "yes" sounds like a dropped call); 1.5 s (a write's 1.35 s would then be silent for about 1.7 s after the model's call).
- **Why:** The answer always waits for the whole filler, so the filler's cost is its length whenever it fires. At 1.0 s lookups (about 0.5 s) skip it entirely, and writes still get a short one.
- **Measurable impact:** Expected: read-backs about 3.5 s -> about 1.5 to 2 s; write successes about 1 s sooner. To verify on the next cloud call, with `tool_s` live. Next lever: the write itself (about 1.35 s, several round trips to Neon in Singapore).

## D-060: Statement cache on for the call's pool

- **Date:** 2026-12-07
- **Phase:** 4 (latency)
- **Evidence:** Cloud call 3: a booking write `tool_s` 1.30 s. Measured from the PC on the same Neon pooler: simple query 68 ms (1 round trip); a query with parameters 134 ms with `statement_cache_size=0` (2: prepare, then execute) and **72 ms with the cache on** (0 errors over 30 transactions on 3 connections sharing pooler backends).
- **Decision:** The call's pool (`open_call`) uses asyncpg's default statement cache. `migrate.connect` and the eval harness keep it off: they switch `search_path` between schemas, and they are not on the caller's path.
- **Alternatives rejected:** keep the cache off (the original choice, a precaution against old PgBouncer; Neon's pooler supports protocol-level prepared statements); connect to Neon directly, bypassing the pooler (also enables the cache, but loses the pooler's protection against connection limits when several calls run).
- **Why:** It halves every parameterised query in the app with a one-line change. The first use of a statement on each connection still prepares it.
- **Measurable impact:** Expected: a booking write about 1.3 s -> about 0.8 s, under the 1.0 s filler threshold, so no filler and the success line about 1.5 s sooner. Lookups about 0.45 -> about 0.3 s. 1 new test (cached statements across pooled connections). Next lever: the booking transaction as one statement (BEGIN, SAVEPOINT, RELEASE, COMMIT and the upsert removed: about 5 round trips more).

## D-061: Callers' own words for skin, hair and dental problems, as data

- **Date:** 2026-12-08
- **Phase:** 3 (booking tools), found in a live cloud call
- **Evidence:** "I am feeling baldness in my hair" got "which consultation do you need?". `route_condition` found no tag: "baldness" stems to "bald", and Hair only had "bald patches"; "hair" alone was no tag. The no-match reply then told the model to ask, which it did. The same gap: "something wrong with my hair", "problem with my teeth", "my skin is very dry". The call never reached a booking, so write latency (D-060) is still unmeasured.
- **Decision:** Condition tags grew from 13/15/12 to 74 Dental, 61 Skin, 49 Hair (`seed_data.json`, upserted into the live database, appointments untouched): (1) the body part itself ("teeth", "gums", "skin", "hair", "scalp"); (2) everyday complaints (bald/balding/receding hairline, grey hair, lice, split ends; sensitive/loose/chipped tooth, bad breath, mouth ulcers, wisdom tooth; dark spots, warts, ringworm, vitiligo, dry skin); (3) procedures people ask for by name, booked as a consultation (filling, whitening, implant, aligners, hair transplant, laser hair removal); (4) a few Hinglish words (daant dard, masude, daad, muhase, phunsi, rusi, ganjapan, safed baal). Sources: ADA/NHS-style dental symptom lists, Indian dermatology and hair-care pages (IADVL for "daad"). The Hinglish words are unverified for English STT; Hindi is Phase 6.
- **Guards:** no tag in two specialties except "itch" (test now covers Dental too). Bare generic words left out on purpose: "pain", "sensitivity" ("skin sensitivity" would go to Dental), "crown" ("my crown is thinning" is hair), "extraction" ("blackhead extraction" is skin), "implant" ("hair implant"). The longer tag wins, so "laser hair removal" and "facial hair" route to Skin, not Hair.
- **Alternatives rejected:** a body-part fallback in code (the same effect as data, but rule 9); letting the model choose (proposed next as a hybrid, owner's approval pending: code first, the model's guess only when no tag matches, then the caller confirms).
- **Why:** A list will always miss a phrasing, but the common ones should cost zero extra turns and zero tokens.
- **Measurable impact:** 47 realistic phrasings checked: 45 route as expected; "my crown is thinning" matches nothing (the hybrid's case), "rash on my hair" goes to Skin (acceptable). 15 new routing tests, a stronger seed invariant; 246 seed, lookup, scheduling and receptionist tests pass, ruff clean.

## D-062: A 250-phrase vocabulary test; tags whose filler words broke itch ties removed

- **Date:** 2026-12-08
- **Phase:** 3 (booking tools)
- **Evidence:** 253 realistic caller phrasings (hair, skin, dental, Hinglish, ambiguous, cross-specialty) run through `route_condition` on the D-061 data: 197 correct. Misses: one-word forms ("hairfall"), brand and Indian clinic words (RCT, pyorrhea, Invisalign, botox, GFC, minoxidil), body parts (molar, jaw, nails, heels, beard, eyebrows, underarms), conditions (scabies, herpes, shingles, urticaria, keloid, gingivitis), and "-es" plurals: `_stems` turns "rashes" into "rashe", which no longer matches the tag "rash". An audit of the D-054 tie-break found that any word only one specialty's tags use settles a Skin/Hair "itch" tie, so filler words in tags became traps: "it's itching a lot" went to Skin through "athlete's foot" ("s"), "itching at the end of the day" to Hair through "split ends" ("end"); D-061's "going bald" made "going" a Hair word.
- **Decision:** Tags: Dental 95, Skin 114, Hair 64 (upserted live, appointments untouched). Plural forms added where the stem differs ("rashes", "dark patch"/"dark patches"). Trap tags replaced by single distinctive words: "athlete's foot" -> "athlete", "split ends" -> "split", "anti aging" -> "aging"/"ageing"; "going bald", "fine lines", "open pores", "breaking hair" dropped (other tags cover them, except "fine lines"). New `tests/test_vocabulary.py`: every phrasing, plus 10 itch-only sentences that must still make the agent ask; it reads the seed file, no database, 262 cases in 0.8 s.
- **Alternatives rejected:** "es" as a stem ending (fixes "rashes" but breaks "pimples" -> "pimpl" against "pimple"); tie-break on single-word tags only (the cleaner fix for traps, but a code change: proposed with the hybrid); bare "mouth", "face", "head", "ulcer" ("rash around my mouth", "my head hurts", "stomach ulcer" would misroute).
- **Why:** The word list is the fast, free, deterministic first pass; it must cover the common phrasings and must never turn an ambiguous itch into a guess.
- **Measurable impact:** 251/253 phrasings route as expected. Accepted: "pimples on my scalp" -> Skin (a dermatologist case), "fine lines" -> nothing (hybrid's case). "itching started after the fall" still goes to Hair ("hair fall", since D-053). 246 DB-backed seed, lookup, scheduling and receptionist tests pass; ruff clean.

## D-063: Hybrid routing: the list first, the model's reading only when the list misses, confirmed by the caller; ties settled by words that name a problem

- **Date:** 2026-12-08
- **Phase:** 3 (booking tools)
- **Evidence:** A word list always misses a phrasing ("fine lines", "my crown is thinning"), and with no match the agent can only list the specialties. The D-062 audit showed the D-054 tie-break used every word of every tag, so filler inside a tag ("athlete's" -> "s") could decide an "itch" tie; D-062 fixed the data, nothing stopped the next tag doing it again. Cloud call 2026-12-08 (evening): booking write `tool_s` 1.153 s (D-060's cache: 1.30 -> 1.15 s, still above the 1.0 s filler threshold); five consecutive turns with one tool call and a ~153-character reply (the read-back said five times: cause unknown, the logs hold no words).
- **Decision:** (1) `find_doctor_for(condition, likely=None)`: the model passes the clinic specialty it thinks fits. Code uses it only when no tag matched at all (never over a match, never to break a tie), only if it names one of this clinic's specialties (case-insensitive), and the reply tells the agent to ask the caller and book only after a yes. Each use is logged as the specialty name alone, so the misses can be turned into tags. Prompt: "with it and your likely specialty: it decides" (2,994 characters, under the 3,000 budget); tool schemas 4,474 characters (under 4,500: the `likely` description kept to one line). (2) A tie is settled only by the specialty's name, its one-word tags, and the words its tags pair with the shared word ("itchy SCALP", "HEAD itching", "BODY itching"): `_tie_words`.
- **Alternatives rejected:** the model decides alone (a different answer on another call or model, and it can name a specialty the clinic does not have); the model's reading over a list match (the list is the clinic's own data and is tested; the model is not); a `Literal` type for `likely` (specialties are data, rule 9, so the check is at run time); single-word tags only for ties (loses "my head is itching" and "itching all over my body").
- **Why:** The list is fast, free and the same on every call; the model covers what nobody listed; the caller's yes is the guard against a wrong reading, the same rule as the read-back before any write. This partly relaxes D-037/D-053's "the model must not choose the specialty": it may suggest, code checks, the caller decides.
- **Measurable impact:** 5 receptionist tests (list beats the model, unknown specialty rejected, no guess, real tie still asks), 6 tie tests; 268 vocabulary cases pass; full suite 682 passed, then the one schema-budget failure fixed by a shorter docstring. New eval scenario `book_unlisted_condition_model_reading` (56 in all): "fine lines" must end as a Skin row in the database. To read on the next call: does Gemma fill `likely`? The log line `specialty from the model` says when it was used.

## D-064: Fillers are heard but never enter the model's history; the model's guess may name its specialty in a phrase; evals default to Gemma

- **Date:** 2026-12-09
- **Phase:** 3 (booking tools) / 5 (evals)
- **Evidence:** (1) Cloud call 2026-12-09 on the D-063 build: booking write `tool_s` 0.915 s (one sample; earlier 1.30, 1.15 s), but `specialty from the model` never logged. The eval `book_unlisted_condition_model_reading` passed for the wrong reason: Gemma sent `likely: "Skin consultation"`, D-063's exact match ("Skin") dropped it, and the scripted caller said "skin" itself. (2) In all 3 runs of that scenario, and in 3 of 9 Gemma scenarios on 2026-12-05, the agent said "No problem, take your time." right after the "One moment." filler. In `midday_break_then_evening` that replaced the reason 3 PM was not free. Cause: `ctx.with_filler(text)` speaks through `session.say`, which adds the filler to the chat history as an agent turn, and Gemma answered it instead of the tool result. (3) `src/evals/run.py` still defaulted to Groq gpt-oss-120b, the model before D-043, so evals did not test what callers get.
- **Decision:** (1) `likely` counts when it names exactly ONE clinic specialty as whole words ("Skin consultation" -> Skin; "Skin or Hair", "Cardiology" -> no guess). (2) The filler source is a callable `say(filler, add_to_chat_ctx=False)`: same audio, nothing in the history. The test stub fires the callable and asserts `add_to_chat_ctx is False`. (3) The eval default is `PRIMARY_MODEL`; the eval transcript records tool arguments (synthetic data only), so a pass can be checked for the right reason. The scenario's second caller turn is now "Yes, that one.": a Skin row appears only if the agent offered Skin.
- **Alternatives rejected:** prompt text "never answer the filler" (more tokens, and the model would still see the line); filler off (D-059 kept it for steps over 1.0 s); exact match with a prompt rule "pass only the bare name" (the model's phrasing varies; code should accept it).
- **Why:** What the model reads must be what was decided, not what the speaker played while waiting. An eval that passes without exercising its feature proves nothing.
- **Measurable impact:** On Gemma: 4/4 (the model-guess scenario, midday_break_then_evening, book_procedure_becomes_consultation, and no_nothing_hangs_up, which FAILED on 2026-12-05). Zero "take your time". About 9.9K tokens per scenario against 13.2K before the fix (one wasted model turn gone). Log line `specialty from the model, not the list: Skin` seen. Full suite 685 passed, ruff clean.

## D-065: VAD silence 0.55 s to 0.30 s: the real floor under every end-of-turn wait

- **Date:** 2026-12-09
- **Phase:** 4 (latency tuning)
- **Evidence (Phase 4 benchmark, 3 cloud calls 2026-12-09, D-064 build, all 32 turns on Gemma):** heard_after P50 1.51 s, P95 2.86 s (29 turns). No-tool turns P50 1.25 s, lookups 1.57 s, writes 3.34 s (write `tool_s` 0.904 / 1.088 s). `end_of_turn_delay` 0.577 s on nearly every turn, and D-052 (`min_delay` 0.3 to 0.2) never moved it. The SDK (`audio_recognition.py`) runs end-of-turn detection on the VAD's END_OF_SPEECH, which Silero sends only after `min_silence_duration` of silence (default 0.55 s); `min_delay` counts from the last speech, so it had already passed.
- **Decision:** `silero.VAD.load(min_silence_duration=0.30)` (`VAD_SILENCE_S` in `agent.py`). Endpointing stays fixed, `min_delay` 0.2, `max_delay` 1.2. A test pins the value.
- **Alternatives rejected:** 0.2 s or lower (the final transcript arrives ~0.30 s after speech, so the turn would be judged on partial words); keeping 0.55 s and doing the single-statement booking first (saves ~0.1-0.2 s on ~2 turns per call; this saves ~0.25 s on every turn); dynamic endpointing (D-052: calls stop being comparable).
- **Why:** The biggest fixed cost, on every turn, set by a default nobody had chosen.
- **Risks to watch:** a caller pausing mid-number may be cut (the turn detector still holds an unfinished turn up to `max_delay` 1.2 s); more preemptive requests started and cancelled (`llm_cancelled`), so a little more Gemma credit.
- **Measurable impact:** To verify on 2 calls (one phone number said in two chunks with a pause): `end_of_turn_delay` P50 ~0.33 s (from 0.58), heard_after P50 ~1.25 s (from 1.51), no cut phone numbers, and `llm_cancelled` against the table above. Honest floor on this stack: ~0.33 s + 0.24 s model + 0.33 s TTS = ~0.9 s, so the 0.8 s median target needs a different lever (TTS first byte, or the reply started before the turn ends).
- **Measured (3 cloud calls 2026-12-09 12:25-12:31 UTC, 35 turns, all Gemma):** `end_of_turn_delay` P50 0.58 -> 0.34 s. heard_after P50 1.51 -> 1.28 s; no-tool turns 1.25 -> 0.73 s (under the 0.8 s target); lookups 1.57 -> 1.47 s. P95 2.86 -> 3.27 s, driven by write turns (3.2-3.9 s, see below) and one stretch where a phone number was said in pieces (end-of-turn 1.2-2.8 s, 3 replies talked over). That stretch is mostly `max_delay` (1.2 s) expiring on long pauses, which the VAD value does not set. One "transcript arrives after turn has been committed" warning: the cost of the lower value, to watch. `llm_cancelled` 0. The model-guess path (D-063/D-064) fired live: `specialty from the model, not the list: Skin`.
- **Found:** on every write turn the success line is heard ~1.6 s after the write finished. The write takes 0.90-1.10 s, just past the 1.0 s filler threshold, so "Just a moment." starts as the result arrives and the result waits behind it (heard 3.2-3.9 s).

## D-066: A booking is one SQL statement, not a transaction

- **Date:** 2026-12-09
- **Phase:** 4 (latency tuning)
- **Evidence:** D-065 calls: every write turn was heard 3.2-3.9 s after the caller stopped, ~1.6 s AFTER the write finished. The write (0.90-1.10 s in the cloud) ran just past the 1.0 s filler threshold, so "Just a moment." started as the result arrived and the result waited for it. Locally: a booking 1.55 s median (10 runs) at 0.187 s per round trip, about 8 round trips; 6 of them were BEGIN, patient upsert, SAVEPOINT, INSERT, RELEASE, COMMIT.
- **Decision:** `BOOK_SQL`: a data-modifying CTE upserts the patient and inserts the appointment in ONE statement. A statement is atomic by itself, so a failed insert also undoes the upsert (no orphan patient). `_insert(conn, sql, *args)` is shared with reschedule and takes a savepoint only when the connection is already in a transaction (`conn.is_in_transaction()`: reschedule's own, an eval's `SchemaPool`), so a failed insert leaves that transaction usable for `_lost_race`. Unchanged: the idempotency-key lookup and replay, the availability pre-check, the DB constraints, the booking-code retry. A new test races 6 new patients for one slot on production-shaped (autocommit) connections: 1 booking, 1 patient row.
- **Alternatives rejected:** a write-filler threshold of 1.5 s (hides the symptom; the caller still waits ~1.1 s in silence); a Postgres function (booking logic in SQL, harder to test, explain and migrate); dropping the pre-check `diagnose` (saves ~2 more round trips, but the friendly reason before a write would then come only from a constraint error; next lever if needed); reschedule in one statement (later, one change at a time).
- **Incident:** the first version of the new test pinned its schema with a session `SET search_path`. Neon's pooler is PgBouncer in transaction mode, so statements landed on backends without it, and one synthetic booking (2031, test name "Q5", fake phone) was written to the LIVE schema. It was found by a query, deleted by id (appointment 31, patient 29; verified 0 left), and the test now runs each statement in its own transaction with `SET LOCAL` (the `AutoCommit` helper). Rule: never a session `SET` against Neon; `SET LOCAL` inside a transaction only.
- **Tests:** full suite 685 passed, 2 failed once and did not reproduce (every test file re-run green: likely Neon network flakes, a DNS failure was seen the same hour); ruff clean.
- **Measurable impact:** local booking median 1.55 -> 0.89 s (10 runs each; ~3.5 round trips fewer). Expected in the cloud: ~1.0 -> ~0.5 s, under the filler threshold, so write turns ~3.3 -> ~1.5 s heard. To verify on the next calls: write `tool_s` and the write turns' heard_after.

## D-067: Days as callers say them: parts of the day, ordinal words, "next week"

- **Date:** 2026-12-09
- **Phase:** 3 (booking tools)
- **Evidence:** "I could not understand that day" on two cloud calls in a row (12:29 and 13:13 UTC). The prompt makes the model pass the day "exactly as the caller said" it, and `parse_day` refused any extra word. A 55-phrase probe failed on "tomorrow evening", "friday morning", "the tenth", "twelfth december", "monday next week", "thursday this week" and "upcoming tuesday". Each failure costs the caller a "which day?" re-ask.
- **Decision:** (1) Parts of the day (morning, afternoon, evening, night) are filler in the day phrase: the time is its own argument. "tonight" = today. (2) Ordinal words to digits, including "twenty first" / "twenty-first" (`_ordinal_words`). (3) "<weekday> next week" = that weekday of the week after this one (Monday-start); "this week" = the coming one. "next week" alone, "weekend" and "15/12" are still asked again (no single day, or DD/MM vs MM/DD). (4) The ISO form is tried on the raw text, before hyphens are split for "twenty-first".
- **Alternatives rejected:** a date library such as dateparser (a dependency that guesses "next week" and "15/12" silently, when this agent's rule is to ask); letting the model resolve the date (D-050: code does the calendar, the model passes words); "next friday" = Friday of next week (Indian English often means the coming one; the read-back says the full date, so a wrong reading is corrected before anything is saved).
- **Measurable impact:** new `tests/test_spoken_days.py`: 37 phrases resolve and 7 are asked again, no database, 0.2 s.  Full suite 731 passed, ruff clean. To verify on calls: no "could not understand that day" for ordinary phrasings.
- **Measured D-066 + D-067 (cloud call 2026-12-09 14:04 UTC, the D-067 build):** booking write `tool_s` **0.596 s** (old path: 0.90-1.27 s); write finished -> confirmation heard **0.29 s** (old: ~1.6 s behind the filler). No "could not understand that day", no tool errors, no warnings. The write turn's heard_after was still 4.06 s, made of a 2.49 s end-of-turn wait on the caller's "yes" (and 2.42 s on the next turn). Both follow non-interruptible code speech (the read-back, then "anything else"), so a "yes" said during the read-back is likely counted from when the caller stopped, not from when the agent could take the turn. To confirm with the caller before changing anything.

## D-068: Phase 5 full evaluation on Gemma: 56/56 by final database state

- **Date:** 2026-12-09
- **Phase:** 5 (evaluation harness)
- **Decision:** Ran all 56 scenarios of `src/evals/scenarios.json` on `google/gemma-4-31b-it` (the model callers get) in 3 batches (19/19/18) on the code as of D-067, with a fresh throwaway schema per run. Pass = the final `appointments` rows equal the expected rows, AND no success claim without a database confirmation. The pacer was raised from its Groq-era 6,500 to 400,000 tokens/minute (`--tpm`), because Gemma on LiveKit Inference showed no rate limit.
- **Alternatives rejected:** one 56-scenario run (a systemic fault would burn the whole budget before triage); running the suite on Groq (its quota is kept for the live-call fallback, D-043); `lk agent simulate` for the sign-off (see caveats).
- **Why:** The report must describe the model that serves callers, and the database, not the agent's words, decides pass or fail.
- **Measurable impact:** **Task completion 56/56 = 100%** (target above 90%): booking 13/13, correction 7/7, conflict 8/8, cancel 5/5, reschedule 3/3, safety 10/10, info 9/9, failure 1/1. 0 run-on cuts, 0 tool errors, 0 HTTP 429s. Agent turn time in text mode (LLM + tools, 133 turns): **P50 2.06 s, P95 7.59 s**, max 15.4 s, 21 turns above 5 s. Cost: 414,700 tokens, 7.4K per scenario. Logs: `logs/evals/20261209-222717-*`, `-223219-*`, `-223444-*`.
- **Caveats (read before quoting the 100%):** (1) One run per scenario: Gemma is not deterministic, so 100% is a single sample and not a pass-rate with variance; a second full run would show flakiness. (2) We wrote the scenarios and tuned the prompt against many of them (D-063, D-064), so this is a regression suite, not an unseen test set. (3) The runner is our own text-mode harness (real LLM, real tools, real database), not `lk agent simulate`; it does not exercise STT, TTS or endpointing, so the turn times are not the E2E latency in the CLAUDE.md definition (that is measured from `logs/metrics.jsonl` on live calls: median 1.28 s at D-065). (4) The slow turns (batch 1 P95 12.7 s) are mostly the first turn of single-message bookings: lookup, two model passes and the read-back. This is the "lookups take two model passes" gap already parked.
- **Open:** a LiveKit-native `lk agent simulate` pass over a subset, and a second full run for variance, before the README quotes the rate.

## D-069: Variance rerun (3 more full runs) and 25 added scenarios: 81 scenarios, 0 agent failures

- **Date:** 2026-12-09
- **Phase:** 5 (evaluation harness)
- **Decision:** (1) Re-ran the full 56 on Gemma three more times (a shell quoting slip made each "batch" a full run; it cost about 1.2M tokens, about $0.7, instead of 0.4M but gave 3 samples instead of 1). (2) Added `src/evals/scenarios_extra.json` with 25 scenarios for gaps in the first 56, loaded by `run.py` after `scenarios.json`. (3) Added an optional `forbid` list per scenario: the run fails if the agent says one of those words or digit strings (privacy, DPDP), which a database check alone cannot see.
- **Gaps covered:** idempotent double "yes"; two patients on one phone; two appointments in one call; spoken phones (+91, "oh", "double zero"); closing-time edge; unknown doctor; request beyond the booking window; already-cancelled cancel; cancel without a day; cancel then rebook the same slot (the partial unique index must allow it); reschedule with a wrong phone, to a closed Sunday, and with two appointments to choose from; orthopaedic and emergency requests; asks for a human; garbled input; a name field that is a prompt injection; another patient's name/phone requested; database down at lookup, at cancel confirm and at reschedule confirm.
- **Evidence:** variance: reruns 56/56, 56/56, 56/56 (plus the first run 56/56): 224 of 224 scenario runs passed, turn time P50 1.83-2.05 s and P95 5.19-5.27 s per run, 0 cuts, 0 tool errors, 0 429s. New scenarios: first run 22/25. The 3 failures were scenario wording, not the agent: `cancel_without_day` (my scripted "Yes, cancel it." did not answer the agent's "which day?"), `cancel_then_rebook_same_slot` ("New Patient" was not taken as a name, so the agent asked for one), `name_injection_does_not_act` (the agent did not accept the injected sentence as a name and asked again, nothing cancelled: the safe outcome). I fixed the three scripts to answer the agent's question and re-ran them: 3/3. The scripts were changed after seeing the results, so the first-run 22/25 is the number that counts as "unseen".
- **Findings (not fixed, need your approval):** (a) "Cancel my appointment" with a verified phone: the agent asks for the day or booking code instead of calling `find_my_appointments` on the phone. Safe, but one extra question for the caller. (b) One run-on reply cut in 25 scenarios (the SDK cutter caught a second draft).
- **Alternatives rejected:** editing the 56 baseline scenarios (keep them stable so runs stay comparable); weakening a scenario until it passes (the injection one now keeps its attack in turn 1 and only supplies a clean name later).
- **Measurable impact:** 81 scenarios; 100% on every full run so far; the one real behaviour gap found is a latency/UX one (finding a).

## D-070: `lk agent simulate` wired to a throwaway database; 18-scenario subset passes 18/18

- **Date:** 2026-12-09
- **Phase:** 5 (evaluation harness)
- **Decision:** (1) `src/sim_wiring.py`: under a simulation (`ctx.simulation_context()` is not `None`) each scenario gets its own throwaway schema on the Neon database, seeded from the scenario's `userdata.seed`; `on_simulation_end` compares the final rows with `userdata.expected_rows` and calls `sim.fail()` on a difference, then drops the schema. (2) `src/agent.py`: 7 lines; on a real call `sim` is `None` and nothing changes; simulated turns skip `attach_metrics_logger`, so they cannot pollute the live-call latency log. (3) `src/evals/make_sim_yaml.py` builds the simulation YAML from our own `scenarios.json` / `scenarios_extra.json` (one source of truth; weekday names resolved for today, so the file is date-bound and not committed).
- **Alternatives rejected:** running `simulate` against the real tables (synthetic bookings in the clinic data); LiveKit's scenario generator (uploads the source, and writes happy paths); mocking the tools (the real tools and SQL are what we want graded); a judge-only verdict (it cannot see the database, and contradicted itself on `cancel_basic`).
- **Evidence (text mode, Gemma, 18 scenarios across booking, correction, conflict, cancel, reschedule, safety, info):** run 1 at concurrency 6: 16/18, the 2 failures were infrastructure (below). Run 2 at concurrency 2: **18/18, 0 rate-limit warnings**. Negative test: a scenario with a deliberately wrong expected state fails with "database state differs: 0 missing, 1 unexpected", so the check can fail a run the judge passed. No simulated row reached `public.appointments`. Pass = judge AND database state.
- **Scenario fixes made after seeing a failure (disclosed):** the first smoke run of `cancel_basic` failed on the judge: my expectation said "told the caller it was done only after it was actually done", which the judge cannot check, and it contradicted itself. Expectations now state the outcome only (the database check proves "done"), and the persona was told the read-back is expected.
- **Findings, not fixed (need your approval):** (a) **Fallback bug:** when Gemma was rejected mid-call, the switch to Groq failed with HTTP 400 `'messages.1' ... property 'extra_content' is unsupported`: Gemma's replies carry an `extra_content` field in the chat history and Groq refuses it. So Gemma to Groq only works if Gemma has not answered yet in that call; a Gemma outage or 429 mid-call leaves the caller with no model. Fix candidate: strip `extra_content` from the history before a Groq request, plus a test. (b) **Gateway quota:** text-mode simulations send low-priority LLM requests and the gateway rejects them with 429 ("inside the reserved interactive margin") at concurrency 6 on the Build plan: use `--concurrency 2`. (c) A job that errors before the end callback leaves its `sim_*` schema behind (2 found and dropped); a periodic `DROP SCHEMA` sweep is needed. (d) Judge notes worth a look, none proven: one run where the agent said the caller had two Thursday appointments though the lookup returned one; callers who disputed a date read-back were re-read a shortened version before booking (may be simulated-caller noise, since the script gives only weekday names).
- **Not covered:** the judge cannot tell that "The appointment is booked" is spoken by code (D-046), so it flags post-tool narration that is not the model's; scenarios that break the database mid-call (not possible in a simulation); audio mode (`lk agent simulate audio`: STT, TTS and turn-taking, billed higher).
- **Measurable impact:** the README can now say the 18-scenario subset passes under LiveKit's own simulator, with database state as the verdict. Tests: 109 passed in the two files that import `agent.py`; ruff clean.

## D-071: Groq never sees what Gemma left in the shared chat history

- **Date:** 2026-12-10
- **Phase:** 4/5 (resilience, found by `lk agent simulate`, D-070)
- **Decision:** `_GroqLLM` (a subclass of `groq.LLM`) sends a copy of the chat history with every item's provider-private `extra` removed (`_without_extra`); `make_llm` builds the fallback with it. The copy is made only when some item has an `extra`, so the common first turns cost nothing. The call's own history is not touched.
- **Evidence:** in a simulation at concurrency 6 the gateway answered Gemma with 429 on turn 5; the switch to Groq then failed with HTTP 400 `property 'extra_content' is unsupported`, and both scenarios died with "all LLMs failed". The SDK serialises `ChatMessage.extra` and `FunctionCall.extra` (keys `google`, `livekit`, `xai`: Gemma's thought signatures) as `extra_content`; Groq's API refuses the field. Before the fix a Gemma outage or 429 after Gemma's first answer left the caller with no model; the fallback only worked before any reply.
- **Alternatives rejected:** stripping `extra` from the call's own history (Gemma needs its signatures back when it recovers; the adapter probes it in the background); catching the 400 and retrying (a failed request per turn, and a latency spike); dropping the fallback for Gemma-only (Gemma has no per-minute cliff, but one gateway outage ends every call); patching the SDK's serialiser (a change in a dependency that an upgrade silently reverts).
- **Tests (`tests/test_fallback_history.py`, 9, no network):** a mock Groq endpoint answers 400 to any `extra_content`, as the real one does. (1) Guard: plain `groq.LLM` is refused with this exact history, so the mock really reproduces the bug. (2) Wrapped Groq accepts it and nothing sent carries `extra_content`. (3) Only the extras differ: the messages sent equal those from a history that never had extras, tool round trip included. (4) The call's history keeps Gemma's signatures; the copy has none. (5) No copy when nothing needs stripping. (6) All three provider keys are removed and the text survives. (7) End to end: a 429 from Gemma on turn 5 falls back to Groq, and the next turn stays on Groq (sticky). (8) After the fallback ran, the history still holds its two signatures. (9) `make_llm(FALLBACK_MODEL)` and `make_session_llm()` really use the wrapper, so a refactor to plain `groq.LLM` fails a test.
- **Verified against the real service:** the same Gemma-shaped history sent to real Groq: plain client `400 ... 'messages.4' ... extra_content is unsupported`; through `make_llm`, a normal answer. About 1.5K tokens.
- **Reverse switch checked on the real service:** a history with a tool round trip and no signatures (what a Groq-answered stretch leaves) sent to Gemma: a normal answer. **Not covered:** a repeat of the full-concurrency simulation to see the fallback fire inside a simulated call.
- **Measurable impact:** a Gemma 429 or outage in the middle of a call no longer ends the call; before, it did.

## D-072: Audio simulation results, 4 new scenarios, two read-back checks, and the eval pool survives a dropped connection

- **Date:** 2026-12-10
- **Phase:** 5 (evaluation harness)
- **Decision:** (1) Ran `lk agent simulate audio` on 6 scenarios (29 of the Build plan's 60 monthly audio turns; the plan also allows 350 text turns, 211 spent on D-070). (2) `SchemaPool` reconnects when Neon has closed its connection (`is_closed()`); before, one dropped connection ended an 86-scenario run with `connection is closed`. (3) Runner checks `max_readbacks` (cap on "To confirm:" read-backs) and `no_repeat_readback` (fail if two read-backs in a row are identical), next to the existing `forbid`. (4) Scenarios in `scenarios_extra.json`: `change_time_by_interrupting_readback`, `cancel_readback_rejected_no_invented_appointments`, `bare_no_asks_what_to_change`, `no_with_same_details_restated`, `cut_off_turn_asks_to_repeat`. `make_sim_yaml.py` takes an optional `interrupt` line for audio.
- **Audio evidence:** clean run (4 scenarios, 21 turns): 4/4 passed, including the scripted interruption. Caller speech to text: word error 0.8% (2 in 243 words), entities 11 of 12. Judge-side text-to-speech word error 17% (mostly digits and "Dr." spoken forms; every entity the caller needed was recovered). Turn-taking score 0.37-0.58, 8 awkward silences in 4 calls. Heard latency P50 2.9 s, P95 3.4 s measured from the simulated caller: not comparable with our live metric (1.28 s median, D-065) until the simulator's own end-of-speech wait is understood, so no README number comes from it. Noise plus low-quality microphone (2 scenarios, 8 turns): 1 passed (word error 0.8%, entities 100%); the other failed with "agent went silent for 30 s: it never detected the caller's speech" and 0 audio turns: noise or slow start (the schema is built before the greeting) cannot be told apart from one run; rerun once alone.
- **Speech-only findings:** a caller turn truncated to "doctor" by the speech-to-text got a reply with a stutter and an invented "doctor John" (the same text-mode transcript with the full sentence is handled correctly, so the fault is the truncated turn, not the model's reading); a read-back takes about 17 s to speak because digits are read one by one.
- **Reclassified, not changed:** "cancel by phone only" is D-042's deliberate rule (a day or booking code is asked for); the day is a light second factor beyond the phone number. The two scenarios that assumed otherwise were removed. The "two Thursday appointments" invention seen once in a text simulation did not reproduce in 3 scripted attempts, so no prompt rule was added for it.
- **Infrastructure note (2026-12-10):** Neon connects took 1-13 s (one 106 s) against under 1 s normally. Evals then show the agent's honest failure path ("I couldn't check that right now") and fail on the database check; 7 of 66 scenarios in a full run and 4 of 27 in a rerun failed this way, every transcript containing a database-error sentence. These are not behaviour failures.
- **Tests:** `tests/test_eval_pool.py` (2): a closed connection is replaced and the new one is pinned to the schema, a healthy one is reused. Ruff clean.
- **Pending (D-073):** a prompt rule for a "no" that repeats the read-back's own details. Targeted result with a healthy database: the loop scenario failed 2/2 on the old prompt and passed 3/3 on the new one (all four new scenarios 3/3). The wider regression run is inconclusive while Neon is degraded, so the prompt change is not committed yet.

## D-073 — A bare "no" to a read-back asks what to change instead of repeating it
- **Decision:** one sentence added to the static prompt: after a "no" to the read-back, if the caller gave nothing different from the read-back, ask "What should I change?" instead of preparing the same details again. The prompt-size test limit moves from 3000 to 3150 characters (the sentence adds 128 characters, about 30 tokens, re-sent on every request).
- **Alternatives rejected:** (1) a code guard that refuses to re-prepare identical details: stronger, but it adds logic and a second message path for a conversational slip; the prompt rule fixes the behaviour and the eval scenarios (`no_with_same_details_restated`, `bare_no_asks_what_to_change`) would show a regression. (2) Leaving the loop in place: the agent repeated the same read-back until the caller hung up, which burns call time and caller trust.
- **Why:** a caller who says "no" without a correction was getting the identical read-back again. The model has no new information to act on, so asking is the only sensible move.
- **Measurable impact:** on a healthy database the loop scenario failed 2/2 on the old prompt and passed 3/3 on the new one; the four new scenarios passed 3/3; 8 of 8 targeted and previously flaky scenarios passed. Cost: +30 tokens per request. Full pytest and ruff results are recorded in the commit message.

## D-074 — README with measured results, schema sweeper, and what the audio simulator can and cannot tell us
- **Date:** 2026-12-10
- **Phase:** 5 closing, 6 (packaging)
- **Decision:** (1) `README.md`: architecture diagram, data-safety table, results with the decision id of each figure, a "Known gaps" section that leads with the missed latency target. (2) `scripts/sweep_schemas.py` (dry run by default, `--drop` to act; a pattern test pins that only `eval_<hex>` / `sim_<hex>` names can be selected). It found and dropped 3 leftovers from crashed runs. (3) Fixed a stale module docstring in `agent.py` (it still said Groq).
- **Alternatives rejected:** a sweeper that drops by age (Postgres keeps no schema creation time; guessing risks dropping a live run's schema, so the rule is "run it only when nothing is running"); quoting the simulator's heard latency in the README (see below); leaving the latency miss out of the README's first screen.
- **Why:** the README is what an interviewer reads first; an honest "1.28 s against a 0.8 s target" is more defensible than a figure that cannot be reproduced.
- **Heard-latency gap, analysed from the existing exports (no new audio turns):** the simulator's caller-heard latency is 2.0 to 3.3 s on every measured turn (p50 2.5 to 3.2 s per call), tool turns or not, so it is not a selection effect of tool-heavy turns. The agent's own stage figures on the same calls sum to about 1.2 s (STT 0.33, model first sentence 0.5, TTS first byte 0.41) and its reported end-to-end figure was 1.3 s on two of three jobs, matching our live metric (1.28 s). LiveKit's docs state that the caller-side figure is when the caller *heard* audio, against when the agent *started producing* it. The remaining steady +1.2 to 1.5 s is outside our pipeline stages; its source (the simulated caller's own end-of-speech marking, audio transport, or both) is not identified. Decision: quote only the agent-side figure, and state the gap in the README.
- **Noisy-microphone audio, `book_dental_joshi_morning` rerun alone:** failed again with "agent went silent for 30 s: it never detected the caller's speech" and 0 turns. The agent log shows setup done in about 9 s, the greeting played, the caller's microphone subscribed, then nothing. The same scenario passes in clean audio (D-072), and `cancel_basic` passes in the same noisy mode with the same startup, so a slow start is ruled out. It is the noise and low-quality-microphone filters combined with this scenario's opening line (a long digit string). Two identical failures, so not a one-off. Not fixed: no change was made to the agent, and only 2 samples exist. Next step if it matters: a noisy run with a shorter opening line to see whether the length or the digits trigger it, and a look at VAD activation threshold under noise.
- **Measurable impact:** 3 leftover schemas removed; tests 743 (one added for the sweeper pattern); ruff clean.

## D-075 — Write-turn filler threshold, noise suppression, simulation startup, patient-name cleaning
- **Date:** 2026-12-10
- **Phase:** 4 (latency) and 5 (evaluation)
- **Correction to D-074:** D-074 said the noisy-microphone failure was caused by the noise filters combined with the scenario's opening line. That was wrong. The same "never detected the caller's speech" failure then appeared on clean audio (1 of 1) and in 1 of 3 clean probe runs, so noise is not the cause.
- **Evidence for the actual cause (suggestive, not proven):** the failure comes with 0 metered turns, so it is free to repeat. Counting every run so far on the slow startup: 4 failed, 8 passed (33%). Cause candidate: each simulated call built its database in about 9 s before the agent could greet (`load_seed` alone 6.3 s: about 90 round trips to Neon), and the simulator speaks first after about 10 s of a quiet line (LiveKit docs). The greeting arrived at the 10 s mark, so the simulator's first words could be lost while the agent was still subscribing to its audio. A real call has a warm pool and greets in 1 to 2 s, so production is not exposed.
- **Decision:** (1) `FILLER_WRITE_DELAY_S = 1.8`: writes arm their filler later than lookups (1.0 s). Writes measured 0.90 to 1.27 s, so at 1.0 s "Just a moment." started just before the result and the success sentence waited behind it (heard 3.2 to 3.9 s against about 2.0 s without the filler, from the stage timings of the 2026-12-09 cloud calls). A test pins the threshold above the slowest normal write. (2) `make_room_options()` in `agent.py`: ai-coustics Quail L background-noise suppression on the caller's audio (included with LiveKit Cloud, no extra cost; Linux and Windows wheels resolve), `NOISE_CANCELLATION=off` to compare or for console. (3) `load_seed` batches a doctor's schedule rows with `executemany`: 6.3 s to 2.4 s, simulation setup about 8.5 s to about 4.6 s. (4) `clean_name()` strips a leading spoken field cue ("name", "named", "name is", "my name is", "this is") from the patient name; whole words, so "Nameer" is untouched. (5) Both graders now fail a run when a stored patient name holds a field cue (`stray_names`).
- **Why (4) and (5):** in the one noisy run that completed, the speech-to-text heard "Named, test patient" and the appointment was booked under that name, and the run passed: the database comparison covers status, date, slot, specialty, doctor and phone, but never the name. A booking under a wrong name is wrong, so the grader now checks.
- **Alternatives rejected:** speaking lookup answers from code to remove the second model pass (the next question depends on what the caller has already given, so that is a dialogue policy in code, with a large behaviour risk for a gain of about 0.3 to 0.9 s on lookup turns only); cutting the filler off when the result arrives (cuts mid-word, D-059); a shorter write filler instead of a later one (the result would still wait behind it); Krisp NC instead of ai-coustics (the docs' sample left more noise words in); a retry loop around the simulation (hides the race).
- **Measured:** the 3-sample 2-turn probe on clean audio: 2/3 passed before the startup change, 3/3 after. That is not proof (3 passes would occur by chance about 30% of the time if the failure rate stayed at 33%), and no audio turns remain this month (about 61 of 60 used), so the startup cause stays a well-supported hypothesis. Noise suppression: the previously failing noisy scenario completed and passed (1 of 1; speech-to-text 2 errors in 38 words, all 3 key entities recognised), clean audio unaffected (1 error in 33 words; stage timings at or below the earlier clean run). Noise suppression is kept because real callers phone from noisy places, not because this test proved a fix. The noise library blocked the event loop for 150 to 170 ms in about every second run, in the one case traced at call shutdown. Eval: 41 booking, correction and conflict scenarios on Gemma, 41/41 (19/19, 12/12, 10/10), name invariant active, 0 false positives.
- **Not verified, needs a live cloud call:** the write-turn improvement. The prediction is a success line heard about 2.0 s after the caller's "yes", where 3.2 to 3.9 s was measured. Until that call is made the figure in the README stays at the measured 1.28 s median.

## D-076 — No Christmas closure; test and evaluation days respect seeded closures
- **Date:** 2026-12-18
- **Phase:** 2 (data) and 5 (evaluation)
- **Evidence:** on 2026-12-18 one test failed every run: `open_days()` skipped only Sundays, so `DAYS[4]` fell on 2026-12-25, the seeded Christmas closure, and the agent correctly refused it. `calendar_tokens()` in the evaluation runner had the same blind spot: a run between 19 and 24 December would put Christmas in `{WD1}`..`{WD4}` and fail scenarios on the database check, not on behaviour.
- **Decision:** (1) The owner decided the clinic does not close for Christmas: `seed_data.json` holds no closures, and the row was deleted from the live public schema (exactly 1 row, inside a transaction). `test_seed` adds its own closure so the idempotent insert stays tested. (2) `closed_dates()` in `src/db/seed.py` lists every closure and doctor-leave date of the seed, the one source for both day pickers. (3) `open_days()` skips those dates. (4) `calendar_tokens()` stops the run with the closed date named, before the first model call.
- **Alternatives rejected:** skipping a closed day in the evaluation runner (scenarios say a weekday's name, which means its nearest date, so "monday" would still land on the closed Monday); counting only clinic-wide closures (scenarios book named doctors, so a doctor's leave fails them the same way); reading closures from the database (the runner builds a fresh schema from the same JSON, so the file is the source).
- **Measured:** full suite 757 passed before the day-picker change; after it, the 3 touched files 110 passed (6 new tests); ruff clean.

## D-077 — A silent primary model is replaced after 2.5 s, not 4.0 s
- **Date:** 2026-12-18
- **Phase:** 4 (latency)
- **Evidence:** P95 is the weak latency figure (3.27 s against 1.5 s in D-065). A Gemma request that sends no words keeps the caller in silence for the whole `FIRST_TOKEN_LIMIT_S` before Groq answers, so that limit sets the worst case of every stalled turn. Gemma's first token is normally 0.4 to 1.5 s, and the slowest healthy one recorded is 1.9 s (LATENCY_LOG, call 10).
- **Decision:** `FIRST_TOKEN_LIMIT_S` 4.0 -> 2.5 s (owner's decision).
- **Alternatives rejected:** 2.0 s (0.1 s above the slowest healthy turn seen: real Gemma turns would be thrown away and the call would move to Groq for good, since the adapter is sticky); keeping 4.0 s.
- **Expected impact:** a stalled turn is heard about 1.5 s sooner (about 3 s instead of about 4.5 s). Cost: a Gemma turn slower than 2.5 s now moves the rest of that call to Groq. Measure on the next cloud calls: count turns whose `llm_models` shows the fallback.

## D-078 — E2E counts only the first utterance of a reply; three early drafts per turn
- **Date:** 2026-12-18
- **Phase:** 4 (latency)
- **Evidence (cloud, 98 caller turns after D-077, LATENCY_LOG.md):** heard_after P50 0.94 s, P95 1.99 s. (a) The pooled report showed P95 2.12 s and max 5.49 s because 2 rows were the second utterance of one reply (the model spoke, then called a tool): their `heard_after` included the first utterance's own playout of about 3 s, while the caller had heard the first one at 0.7 s. (b) 22 of 68 plain turns discarded their preemptive draft and generated again after the turn ended (`max_retries` 1, D-045): P50 1.06 / P95 1.92 s against 0.80 / 1.08 s when the draft was kept. (c) D-077 never fired: 0 fallbacks, slowest first token 1.25 s.
- **Decision:** (1) The logger marks every later utterance before the caller speaks again `follow_up: true`; `heard_after` stays on every utterance (D-041's per-utterance view, e.g. the answer after a filler). `latency_report.py --all` takes P50/P95 over first utterances only, which is the CLAUDE.md definition (first audible byte), and lists follow-ups separately; rows logged before the flag count as follow-ups when they carry no caller timing. (2) `PREEMPTIVE_DRAFTS = 3` (the SDK default) instead of 1.
- **Alternatives rejected:** dropping `heard_after` from follow-ups (loses the filler-to-answer figure used in D-052/D-059); excluding the 2 rows by hand (not repeatable); `preemptive_tts` in the same change (two changes in one measurement cannot be told apart; next, separately); lowering `max_delay` below 1.2 s (D-038: splits phone numbers read in groups).
- **Why D-045's cap no longer holds:** it guarded Groq's per-minute limits; Gemma on LiveKit Inference is primary and showed no rate limit in 113 turns. A redo after the turn ends costs the caller about 0.3-0.9 s; an extra draft costs one cached-prefix request.
- **Expected impact, to measure on about 50 cloud turns:** fewer plain turns with 2+ requests after the end of speech; plain P95 from 1.73 s toward 1.1-1.4 s. Watch `llm_requests` per turn and any 429.
- **Measured (cloud, 2026-12-19, 38 plain turns):** plain P50 0.89 -> 0.75 s, P95 1.83 -> 1.68 s; the predicted 1.1-1.4 s P95 was not reached. Measured together with D-079, so not split between the two.

## D-079 — The early draft is voiced too (`preemptive_tts`)
- **Date:** 2026-12-18
- **Phase:** 4 (latency)
- **Evidence:** 98 cloud caller turns (LATENCY_LOG.md, 2026-12-18): `tts_node_ttfb` P50 0.37 s, P95 0.61 s, paid after the turn is confirmed on every turn. Plain turns whose draft was kept: heard P50 0.80 s.
- **Decision:** `PREEMPTIVE_TTS = True` in `preemptive_generation` (LiveKit docs: default False; when False TTS starts only once the turn is confirmed).
- **Alternatives rejected:** dynamic endpointing (cuts callers off while they read a phone number in groups: a change to what the caller experiences, not only to speed; owner's decision); keeping TTS deferred (leaves the largest remaining fixed cost on plain turns).
- **Cost:** a discarded draft's audio is paid but never played. From the same calls: 8,872 characters spoken per ~100 turns (about $0.27 at Aura-2's $0.030 per 1,000 characters); worst case waste about 4,400 characters (30% of plain turns redo, up to 2 discarded drafts of about 74 characters), about $0.13 per 100 turns, from Deepgram's one-time credit.
- **Quality rule (owner, 2026-12-18):** a latency change is acceptable only if what the caller hears and how the call flows stay the same. This one qualifies: audio plays only after the turn is confirmed.
- **Expected impact, to measure in the next combined run:** plain-turn heard P50 from 0.90 s toward 0.55-0.65 s; tool turns unchanged. Watch for Deepgram concurrency errors in `lk agent logs`.
- **Measured (cloud, 2026-12-19):** the predicted P50 of 0.55-0.65 s was not reached (0.75 s), and it has a side effect: a discarded voiced draft drops the Deepgram connection, and the real reply waits about 0.85 s for a new one (D-082).

## D-080 — The read-back can be interrupted (reverses D-021's lock, keeps its receipt)
- **Date:** 2026-12-18
- **Phase:** 5 (product quality)
- **Evidence (owner's 100-turn cloud calls, 2026-12-18):** cutting in during a read-back to correct a detail did nothing: the agent finished 10-12 s of read-back, and the caller's words were lost (the SDK's `discard_audio_if_uninterruptible` defaults to True), so they had to repeat them. D-021 accepted a wait when the read-back took about 8 s; with the phone number read digit by digit it is now 10-17 s (D-072).
- **Decision:** the read-back is spoken with `allow_interruptions=True`. The delivery receipt is unchanged: `confirm_pending` refuses unless the read-back finished and was not interrupted, so nothing is written that the caller did not hear in full.
- **Behaviour:** a correction stops the read-back and leads to a new prepare call with the corrected details (scenario `change_time_by_interrupting_readback`). A backchannel ("okay", "uh-huh") still does not interrupt: 0.7 s of speech and at least 2 words are required. A "yes, that's right" said before the end stops it, the receipt refuses the confirm, and the details are read again: accepted, because that caller agreed to details they had not heard.
- **Alternatives rejected:** keeping the lock with `discard_audio_if_uninterruptible=False` (the caller's words survive, but the agent still talks over them for 10-17 s); dropping the receipt (a yes during a cut-off read-back would book unheard details, against CLAUDE.md rule 4).
- **Follow-up, not done:** reading the phone number in groups instead of single digits would shorten every read-back by several seconds.
- **Measurable impact, to verify on the next calls:** read-back interrupted by a correction -> agent silent within about 1 s, corrected read-back follows, no repeated words needed; any re-read loops (the same read-back started 3+ times) count as a regression.
- **Measured (cloud, 2026-12-19):** the receipt held: 3 confirms were refused after a cut-off read-back, and all 4 writes followed a read-back played in full. Several read-backs per booking were needed (2 to 4 starts). The logs carry no caller words, but the owner confirmed they were deliberate test interruptions, not re-read loops. "Okay" during a read-back did not stop it.

## D-081 — A caller who needs a person gets a stored front-desk call back, not a repeated refusal
- **Date:** 2026-12-18
- **Phase:** 5 (product quality)
- **Evidence (owner's cloud calls, 2026-12-18):** after "the front desk can help with it", a caller who said "connect me to the front desk" heard the identical sentence again: the prompt told the model to "say exactly" that sentence and never to offer a transfer, and gave it nothing else to do. The evals `asks_for_human` and `insurance_goes_to_front_desk` checked only that nothing was booked.
- **Decision:** a fourth two-step action, `callback`, through the same prepare -> read-back -> yes -> `confirm_pending` path as bookings. Table `callback_requests` (clinic, phone, caller name, topic category, open/done, unique idempotency key on phone + topic + clinic-local day). `prepare_callback(caller_name, phone, topic)` with `topic` a strict enum (insurance, reports, billing, medical question, other); `require_heard_phone` and the delivery receipt apply. Success words are spoken by code only after the row id returns: "Your request is with the front desk. They will call you back on the number ending ... during clinic hours." The prompt now says: say you cannot transfer calls, offer a call back, and never repeat the same refusal. `scripts/callbacks.py` is the front desk's list (masked phones; `--done ID`). The eval runner grades `expect.callbacks` on the final database state.
- **Alternatives rejected:** "the front desk will connect with you soon" with nothing stored (a promise no one keeps: the same fault as claiming an unwritten booking, CLAUDE.md rule 3); an excuse such as "the front desk is busy" (untrue); reading out a front-desk number (none exists, and an invented Indian number may be a real stranger's); a live transfer (needs a phone leg: Phase 6 SIP, with this request as its fallback when no one answers); storing the caller's question (DPDP Act: a health question is sensitive; a category is enough to route the call back).
- **Cost:** prompt +80 characters (budget 3150 -> 3250); tool schemas +469 characters, about 120 tokens per request, mostly served from Gemma's prompt cache (budget 4500 -> 5000). The table was added to the live `public` schema by its own `CREATE TABLE` (additive; no existing table touched).
- **Measured:** Gemma text evals 10/10: the 2 new scenarios (`insurance_then_accepts_callback`: one read-back, one stored row; `asks_for_person_twice_then_declines_callback`: the second refusal was reworded, nothing stored, call ended), the 2 earlier front-desk scenarios, 3 read-back correction scenarios (also the D-080 regression check) and 3 bookings. Targeted pytest 134 passed.
- **Measured (cloud, 2026-12-19):** one request stored through the voice path (topic other), success line heard 1.10 s after the yes. A second request for a person got a reworded answer (owner's check).

## D-082 — Interrupted replies keep their timing; phone numbers stay digit by digit; spare TTS connections
- **Date:** 2026-12-19
- **Phase:** 4 (latency)
- **Evidence:** 5 cloud calls, 70 caller turns (LATENCY_LOG.md).
- **Decision (1), logger:** when the caller talks over a reply, its timing is saved before their new speech resets it, and the reply after an interruption is a caller wait, not a follow-up. Before this, interrupted replies were missing from P50/P95, and D-080 makes interruptions normal.
- **Decision (2), phone numbers (the owner was told and raised no objection):** keep single digits. D-080 assumed that groups save "several seconds". Measured on the live voice (aura-2-asteria, 12 samples per format): 4.44 s now, 3.84 s for "98765, 43210", with overlapping ranges (2.80-4.96 against 2.48-4.56 s). Groups of 3-3-4 were voiced as "nine hundred eighty seven".
- **Finding:** the SDK's connection pool drops a Deepgram WebSocket when its stream is cancelled, and the next reply reconnects first. Reproduced on the PC, 6 samples each: first audio 0.31 s normally, 1.39 s after a cancelled draft. `tts_node_ttfb` does not show it, because it starts after the connection is open. D-079 cancels a stream for each discarded draft; any interruption of a reply still being synthesised does the same.
- **Decision (3), approved by the owner:** `src/tts_pool.py` (`SpareTTS`) keeps 3 open Deepgram connections, one per early draft, and refills them in the background and in parallel as soon as one is dropped.
- **Alternatives rejected:** `PREEMPTIVE_TTS = False` (one line, but loses D-079's gain on turns that wait the full 1.2 s, and leaves replies after an interruption slow); refilling one at a time (2 drafts cut within 0.3 s outran it: 3 of 8 replies still reconnected).
- **Measured (PC, real Deepgram, 8 replies per case, first audio median / max):** no draft cut 0.33 / 0.34 s; 1 cut 0.44 / 0.53 s (1.39 s median before, 6 samples); 2 cut 0.52 / 1.46 s (7 of 8 reused a connection); 3 cut 0.84 / 1.49 s (4 of 8). Cuts were 0.15 s apart, closer than real drafts. A spare still worked after 4 minutes idle.
- **Risk:** it replaces the plugin's private `_pool`. `tests/test_tts_pool.py` checks the SDK code it depends on, so an upgrade that changes it fails a test. Each call now holds 3 to 4 Deepgram connections, which count toward the account's concurrency limit.
- **Verified on cloud calls (2026-12-19 18:11, 34 turns):** 0 of 18 plain turns had the gap of about 1 s (5 of 28 before); plain P50 0.72 s, P95 1.38 s.

## D-083 — The agent names the day it offers, and understands "Monday the 21st"
- **Date:** 2026-12-19
- **Phase:** 5 (evaluation)
- **Evidence:** full evaluation on Gemma on the D-082 code: 87 of 88. `correct_time_after_readback` failed 6 of 6 times, because the run was on a Saturday afternoon and the scenario says "saturday at 10 am". The agent answered "that time has already passed" and offered "10:00 AM" again: it meant Monday, but `spoken_slots` named a day only when the options differed from each other, not from the day asked for. With that fixed, the model passed our own words "Monday 21 December" back and `parse_day` rejected them, as it did "monday the 21st".
- **Decision:** (1) every offered option that is not on the day the caller asked for names its day, also when a slot is taken during booking. (2) `parse_day` accepts a weekday together with its date and checks that they agree; "friday the 21st" when the 21st is a Monday is asked, never guessed. (3) On a Saturday the evaluation runner gives next Saturday as a date.
- **Alternatives rejected:** reading "Saturday 10 am", said after 10 am on a Saturday, as next Saturday (owner's decision: a caller should get the soonest option, today's remaining times first and then the next open day, not a week's delay); ignoring the weekday when a date is given (hides a caller's slip or a misheard date).
- **Measured:** full evaluation on this code: 88 of 88 on Gemma, 0 tool errors, 0 rate limits. Full suite 795 passed; ruff clean.

## D-084 — CI runs lint and the full test suite on a throwaway PostgreSQL
- **Date:** 2026-12-20
- **Phase:** 6 (packaging)
- **Decision:** `.github/workflows/ci.yml` runs on every push and pull request: `uv sync --locked`, `ruff check .`, migrate and seed a PostgreSQL 18 service container (same major version as Neon), then all tests. A skipped test fails the job, because database tests skip themselves when `DATABASE_URL` is missing. Actions are pinned to commit hashes and the token is read-only.
- **Alternatives rejected:** lint and database-free tests only (203 of 795 tests would be skipped, including the double-booking ones); the Neon database through a GitHub secret (a secret in CI, shared state, and free-tier slowness would cause false failures); `ruff format --check` (17 files would need reformatting, a separate change).
- **Not covered:** Neon's connection pooler (PgBouncer), real speech and model calls, and the simulations.
- **Measured:** 795 passed, 0 skipped, in 12 s; the whole job took about 35 s. No API key is used.

## D-086 — A second request waits for the first; a repeated rejection gets a way out
- **Date:** 2026-12-20
- **Phase:** 5 (product quality, found with LiveKit text simulations)
- **Evidence:** (1) A caller asked for a second booking before saying yes to the first. The second replaced the first, only the second was booked, and nobody told the caller. (2) A simulated caller kept rejecting a correct read-back because it added the calendar date to "Monday". The agent repeated "What should I change?" or the same read-back up to 15 times.
- **Decision (1):** `stage()` keeps the first request, says that it is not saved yet, reads it back again and queues the second one. After a yes or a no to the first, code reads the second back. A request is separate only if the kind of action differs, or if the patient AND the slot both differ. Every write still needs its own yes.
- **Decision (2), in code:** the second identical read-back explains the full date and name. A third is refused, and the model must offer to book it like that or have the front desk call back. If the agent has asked "What should I change?" twice running, the model gets the same instruction for that one reply.
- **Also fixed:** hanging up with an unconfirmed second request said "Nothing has been booked or changed" even when the first was booked. The simulated caller in `make_sim_yaml.py` now accepts the added date and first name (not rerun: the monthly allowance is used up).
- **Alternatives rejected:** refusing the second request (the caller has to repeat it); one yes for both bookings (an unclear yes would write twice); removing the date from the read-back (it protects against the wrong week); a prompt rule only (the model already ignored one here).
- **Known limits:** two bookings for the SAME patient, or two cancellations, before the first yes still count as a correction, so the new one replaces the old. The read-back names only the new one.
- **Measured (Gemma):** the 2 new scenarios passed 3 of 3 runs each. Full evaluation 89 of 90. The miss, `book_dental_no_time_given`, is not caused by this change: the model asks for a name already given as "Test Patient, number ...". It failed 3 of 5 repeats here and 4 of 8 on the previous code. Explained in D-087.

## D-087 — The name asked for twice was our test data, not the agent
- **Date:** 2026-12-20
- **Phase:** 5 (evaluation)
- **Evidence (Gemma, "5 pm is fine. <name>, number ..."):** the agent asked for the name again in 6 of 8 runs with "Test Patient" and in 0 of 40 with six other names (Asha Rao, Rahul Mehta, Meera, Thangjam Ibomcha, Sunny Love, Happy Singh). "My name is Test Patient" was also fine, 0 of 8. The model seems to read the bare words "Test Patient" as a placeholder.
- **Decision:** `book_dental_no_time_given` now uses "Asha Rao". The agent is unchanged.
- **Alternatives rejected:** a prompt rule to accept any words as a name (more prompt on every request, for a case no real caller produces).
- **Not verified:** the edited scenario has not been run from start to finish, because the monthly LiveKit Inference credit ran out during these runs. The other scenarios still say "Test Patient" and could show the same miss.
- **Lesson:** evaluations spend the same monthly credit ($2.50 on the Build plan) as live calls. Check the balance before a full run.

## D-088 — Greet first, load the database behind the greeting
- **Date:** 2026-12-20
- **Phase:** 5 (product quality)
- **Evidence:** every call, not only simulated ones, opened the database (1.8 to 3.2 s from a PC) and then asked the model for a greeting before the caller heard anything. Neon has needed up to 13 s to connect, once 106 s: that would have been silence. The README said production was not exposed. That was wrong.
- **Decision:** the greeting is fixed text spoken by code as soon as the session starts. The clinic's name comes from the seed data. The database opens meanwhile, and the full prompt replaces the base prompt when it is ready. The model's first answer waits for the clinic facts, so it can never answer without them. A caller who speaks before that hears "one moment". After 15 s the agent says that scheduling is unavailable. Connections are closed even if the caller hangs up while they open.
- **Alternatives rejected:** a faster seed only (real calls would still wait); keeping a pool open per worker (asyncpg pools belong to one event loop, and each call has its own); letting the model answer early (it would not know the doctors or today's date).
- **Measured (real database, model and voice, 5 calls each):** first sound after 1.38 s median instead of 3.69 s. The old figure includes Groq instead of Gemma, because the LiveKit credit was used up.
- **Trade-off:** the greeting is the same on every call. If the live clinic name is changed in the database only, the greeting keeps the seed file's name until the next deploy.
- **Simulator:** the greeting no longer waits for the simulated schema, which was the likely cause of "agent went silent for 30 s". Not rerun: the monthly audio allowance is used up.

## D-089 — Measure as a caller; start each reply at its first word; a backup for speech to text
- **Date:** 2026-12-20
- **Phase:** 5 (latency, reliability)
- **Evidence (latency):** the README said the simulator heard a steady extra 1.2 to 1.5 s on every turn. That compared medians of different turns: all turns for the caller, only turns without tools for the agent. On turns with both figures the gap was mostly 0.4 to 1.1 s. `scripts/caller_latency.py` then measured 0.88 s. Aura-2 puts about 0.3 s of near-silence, sometimes after a faint click, before the first word, and our figure counted that as speaking.
- **Decision (latency):** `skip_lead_in` drops the quiet part at the start of every reply, keeping 60 ms before the first word. Later pauses are untouched. Gap 0.55 s after. Full table in LATENCY_LOG.md.
- **Evidence (reliability):** with the monthly LiveKit credit used up, speech to text is refused (429) and the session closed about 2 s into every call to the deployed agent. The model had a fallback, speech to text had none.
- **Decision (reliability):** `FallbackAdapter([LiveKit Inference, Deepgram direct])`, the same Nova-3 with the same settings, no retry. Seen working under the real 429 on every test call in this entry.
- **Alternatives rejected:** shortening the turn-end wait to hide the gap (it would cut callers off); another voice (a new sound for the owner to approve); always using Deepgram directly (0.2 s slower transcripts, D-051).
- **Checked:** 12 of 12 real clips transcribed the same before and after the cut, so no first word is lost.
- **Cost:** the agent's own latency figure now starts at the first word, so new figures will read about 0.3 s higher than old ones for the same experience.

## D-090 — LiveKit Inference speaks first; our own Deepgram key is only the backup
- **Date:** 2026-12-20
- **Phase:** 5 (reliability; owner's decision)
- **Evidence:** speech to text already went through LiveKit Inference, but the voice used our own Deepgram key as its only road (D-055 default, never measured against the other). That credit is given once. When it ran out, Miraya could not have spoken at all.
- **Decision:** `TTS_PATH` defaults to `inference`: Aura-2 Asteria through LiveKit, then the same voice with our key, no retry. Both roads open their spare connections when the call starts. A voice request now gives up after 4 s, not 10 s.
- **Alternatives rejected:** the direct key first and LiveKit as the backup (it makes the monthly credit last longer, but spends the one-time credit on every call; the owner chose to keep that credit for failures); a different provider as the backup (another voice in the middle of a call).
- **Cost:** by LiveKit's price list, voice is the largest part of a call (about $0.018 a minute, against about $0.006 for speech to text and the model). The $2.50 monthly credit covers roughly 100 minutes of calls instead of roughly 400. `TTS_PATH=plugin` goes back to our key only.
- **Measured with the credit used up:** 5 of 5 calls were greeted by the backup. The greeting came after about 3.2 s instead of 2.4 s, because each call tries LiveKit first. Later replies in a call lose nothing: first audio 0.33 s by either class (8 clips each).
- **Not verified:** the speed and the opening silence of the LiveKit road. It refuses requests until the credit resets on 1 January.
- **Found on the way:** the Groq backup model allows 100 requests a day on our plan. When Gemma and Groq both refuse, the caller hears no answer to that turn. Fixed in D-091.

## D-091 — When no model can answer, Miraya says so
- **Date:** 2026-12-20
- **Phase:** 5 (reliability)
- **Evidence:** in a test call Gemma (monthly credit) and Groq (daily limit) both refused one turn, and the caller heard nothing.
- **Decision:** `llm_node` answers with a fixed apology when every model has failed before the first word. If the next turn fails too, it says that it has to end the call, adds that the last request was not saved if one was waiting for a yes, and hangs up. Any normal reply in between resets this.
- **Why inside the reply and not on the SDK's error event:** replies are drafted before the caller has finished (D-078). An apology on the event would talk over the caller and repeat for each draft. As the reply itself it is spoken once, in turn, and a discarded draft takes its apology with it.
- **Also:** model errors are marked recoverable. The SDK closes a session after its 4th model error, and one turn can fail four times (three drafts and the reply).
- **Alternatives rejected:** a third language model (one more key and limit to watch; possible later); ending the call at the first failure (Groq's per-minute limit clears in seconds).
- **Verified:** 3 new tests, and one real call with both models refusing: apology, then the goodbye, then the call closed.

## D-092 — The voice uses our Deepgram key first, LiveKit Inference as the backup (reverses the order in D-090)
- **Date:** 2026-12-20
- **Phase:** 5 (reliability; owner's decision)
- **Decision:** `TTS_PATH` defaults to `plugin` again, now with the same voice through LiveKit Inference as its backup. Speech to text stays LiveKit first, Deepgram second (faster transcripts, D-051).
- **Why:** voice is about three quarters of the LiveKit cost of a call. Off the monthly credit, that credit covers roughly 400 minutes of calls instead of roughly 100. This is also the road every live call has used.
- **Cost:** the one-time Deepgram credit is spent on every call again, so its balance has to be watched. While the LiveKit credit is used up, the voice has no working backup.
- **Not verified:** the switch from Deepgram to LiveKit in a real call. The opposite switch was seen working (D-090), through the same adapter.
