"""Receptionist wiring (Turns 5a-5b): prompt, tool registration, error mapping, tool flow.

No LLM is involved: tools are called directly with a stub RunContext. Database tests use the real
schema through FakePool.
"""

import asyncio
import json
import os
import re
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import asyncpg
import pytest
from dbutil import FakePool, seeded_schema
from dotenv import load_dotenv
from livekit.agents import Agent, StopResponse, ToolError, llm

from db.seed import SEED_FILE, closed_dates
from receptionist import (
    BASE_INSTRUCTIONS,
    FILLER_CHECK,
    FILLER_DELAY_S,
    FILLER_WRITE,
    FILLER_WRITE_DELAY_S,
    CallState,
    DraftCutter,
    Receptionist,
    guarded,
    instructions_for,
    make_llm,
    make_session_llm,
    open_call,
    prompt_block,
    speakable,
)
from tools.clinic import Clinic, Doctor
from tools.lookup import load_clinic

SEED_CLOSED = closed_dates(json.loads(SEED_FILE.read_text(encoding="utf-8")))
CLINIC = Clinic(
    1, "Test Clinic", "Asia/Kolkata",
    {"Dr. A": Doctor(1, "Dr. A", "Dental", 300, ("fever", "weakness"), "she/her", "",
                     "Monday to Saturday, 8:00 AM to 11:00 AM"),
     "Dr. B": Doctor(2, "Dr. B", "Skin", 400, ("acne",), "he/him", "",
                     "Monday, 12:00 PM to 1:00 PM")},
    "Closed on Sundays.",
)  # fmt: skip
TOOLS = {
    "find_doctor_for", "check_availability", "find_my_appointments", "prepare_booking",
    "prepare_cancel", "prepare_reschedule", "confirm_pending", "discard_pending", "end_call",
    "prepare_callback",
}  # fmt: skip


class FakeSpeech:
    """Stands in for the SDK's SpeechHandle: did the read-back finish, was it cut off?"""

    def __init__(self, done=True, interrupted=False):
        self._done, self.interrupted = done, interrupted

    def done(self):
        return self._done

    def add_done_callback(self, fn):
        fn(self)  # the goodbye "finished playing" at once


HEARD = (
    "joshi sharma singh kumar 98765 43210 9876500004 9876500001 9123456780"  # what the callers said
)


class StubSession:
    def __init__(self, speech_done=True, interrupted=False, heard=HEARD):
        self.said, self.speech_done, self.interrupted = [], speech_done, interrupted
        self.shut_down, self.handlers, self.away_resets = False, {}, 0
        message = SimpleNamespace(type="message", role="user", text_content=heard)
        self.history = SimpleNamespace(items=[message])

    def shutdown(self):
        self.shut_down = True

    def reset_away_timer(self):
        self.away_resets += 1

    def on(self, event):
        def register(fn):
            self.handlers[event] = fn
            return fn

        return register

    def say(self, text, *, allow_interruptions=True, **kwargs):
        self.said.append((text, allow_interruptions))
        return FakeSpeech(self.speech_done, self.interrupted)


class StubCtx:
    """Just enough of RunContext for our tools; records what the SDK would have been asked."""

    def __init__(self, state, interrupted=False, session=None):
        self.userdata, self.interrupted = state, interrupted
        self.interruptions_blocked, self.fillers = False, []
        self.session = session or StubSession()

    def disallow_interruptions(self):
        if self.interrupted:
            raise RuntimeError("already interrupted")
        self.interruptions_blocked = True

    @asynccontextmanager
    async def with_filler(self, source, *, delay=0, **kwargs):
        if callable(source):  # fire it once into a probe: what would be heard, and how
            heard = []
            self.session.say = lambda text, **kw: heard.append((text, kw)) or FakeSpeech(1, 0)
            source(0)
            del self.session.say
            [(source, kw)] = heard
            # D-064: a filler in the history gets answered ("No problem, take your time.")
            assert kw.get("add_to_chat_ctx") is False
        self.fillers.append((source, delay))
        yield


def call(agent, name, ctx, **kwargs):
    tool = next(t for t in agent.tools if t.info.name == name)
    return tool._func(agent, ctx, **kwargs)  # the plain async method behind @function_tool


def test_prompt_block_holds_clinic_data_and_todays_date_but_no_date_format_rules():
    text = prompt_block(CLINIC, date(2026, 11, 29))
    assert "Test Clinic" in text and "Closed on Sundays." in text
    assert "Dental consultation (15 min): Dr. A (she/her), 300 rupees, works" in text
    assert "Skin consultation (15 min): Dr. B (he/him), 400 rupees" in text
    # D-036: condition lists are routed by find_doctor_for in code, never re-sent in the prompt
    assert "fever" not in text and "acne" not in text
    assert text.endswith("Today is Sunday 29 November 2026.")  # the only daily change goes last
    assert "works Monday to Saturday, 8:00 AM to 11:00 AM" in text
    assert "Today is Sunday 29 November 2026." in text
    assert "YYYY" not in text and "YYYY" not in BASE_INSTRUCTIONS  # never ask callers for a format
    assert "as the caller said them" in BASE_INSTRUCTIONS


def test_tools_are_registered_with_strict_schemas_within_the_token_budget():
    schemas = llm.ToolContext(Receptionist("x").tools).parse_function_tools("openai")
    by_name = {s["function"]["name"]: s["function"] for s in schemas}
    assert set(by_name) == TOOLS
    assert all(f["strict"] and f["parameters"]["additionalProperties"] is False
               for f in by_name.values())  # fmt: skip
    # Re-sent on EVERY request against Groq's 8K tokens/minute: about 1000 tokens at this size.
    # D-047 added phone (check_availability) and which (cancel, reschedule): 4200 -> 4500.
    # D-081 added prepare_callback (+469, about 120 tokens; Gemma serves >95% from its prompt
    # cache): 4500 -> 5000.
    assert len(json.dumps(schemas)) < 5000


def test_static_prompt_stays_within_budget_and_holds_no_clinic_data():
    # D-036: about 600 tokens, re-sent on every request; clinic names come from data (rule 9)
    # D-047 added the early-clash sentence: 2900 -> 3000.
    # D-073 added the "no, with nothing new" rule (+128 characters, about 30 tokens): 3000 -> 3150.
    # D-081 replaced the "say exactly" refusal with the call-back offer (+80, about 20): -> 3250.
    assert len(BASE_INSTRUCTIONS) < 3250
    for word in ("Dental", "Skin", "Hair", "root canal", "PRP"):
        assert word not in BASE_INSTRUCTIONS


def run_guarded(fn, error=None):
    async def go():
        ready = asyncio.get_running_loop().create_future()
        ready.set_result(("pool", "clinic")) if error is None else ready.set_exception(error)
        ctx = StubCtx(SimpleNamespace(ready=ready))
        return await guarded(ctx, fn), ctx

    return asyncio.run(go())


def test_guarded_passes_results_through_and_arms_a_filler():
    async def fn(pool, clinic):
        return f"{pool}-{clinic}"

    result, ctx = run_guarded(fn)
    assert result == "pool-clinic" and ctx.fillers == [(FILLER_CHECK, FILLER_DELAY_S)]


def test_guarded_turns_bad_input_into_a_tool_error_with_our_message():
    async def fn(pool, clinic):
        raise ValueError("No single service matches 'x'.")

    with pytest.raises(ToolError, match="No single service"):
        run_guarded(fn)


@pytest.mark.parametrize(
    "exc", [TimeoutError(), OSError(), asyncpg.InterfaceError("closed"), asyncpg.PostgresError()]
)
def test_guarded_turns_database_trouble_into_a_plain_failure_message(exc):
    async def fn(pool, clinic):
        raise exc

    with pytest.raises(ToolError, match="did not respond"):
        run_guarded(fn)


def test_a_failed_startup_surfaces_as_a_tool_error_not_a_crash():
    async def fn(pool, clinic):
        return "unreachable"

    with pytest.raises(ToolError, match="did not respond"):
        run_guarded(fn, error=OSError("db down"))


def test_open_call_gives_a_working_pool_and_the_real_clinic():
    load_dotenv()
    url = os.environ.get("DATABASE_URL", "")
    if not url or "user:password@host" in url:
        pytest.skip("DATABASE_URL not configured")

    async def go():
        pool, clinic = await open_call()
        try:
            return clinic, await pool.fetchval("SELECT 1")
        finally:
            await pool.close()

    clinic, one = asyncio.run(go())
    assert one == 1 and clinic.name == "Miraya Clinic"


def test_cached_statements_survive_the_pooler_across_connections():
    """D-060: the statement cache is on. Through PgBouncer, connections share server backends; a
    pooler without prepared-statement support fails here with 'prepared statement does not
    exist', not in a live booking."""
    load_dotenv()
    url = os.environ.get("DATABASE_URL", "")
    if not url or "user:password@host" in url:
        pytest.skip("DATABASE_URL not configured")

    async def go():
        pool, _ = await open_call()
        try:
            async def one(i):
                async with pool.acquire() as conn:
                    async with conn.transaction():
                        return await conn.fetchval("SELECT $1::int + count(*) FROM doctors", i)

            first = await asyncio.gather(*(one(i) for i in range(8)))
            again = await asyncio.gather(*(one(i) for i in range(8)))  # cached by now
            return first, again
        finally:
            await pool.close()

    first, again = asyncio.run(go())
    assert first == again and len(set(first)) == 8


def test_agent_module_imports_and_exposes_the_entrypoint():
    import agent

    assert callable(agent.entrypoint)


def finished(result=None, error=None):
    async def go():
        fut = asyncio.get_running_loop().create_future()
        fut.set_exception(error) if error else fut.set_result(result)
        return await instructions_for(CallState(ready=fut))

    return asyncio.run(go())


def test_instructions_include_the_clinic_when_the_database_is_up():
    text, pool = finished(("the-pool", CLINIC))
    assert pool == "the-pool" and "Test Clinic" in text and "unavailable" not in text


def test_a_down_database_gives_an_honest_prompt_not_a_crash():
    text, pool = finished(error=OSError("db down"))
    assert pool is None and "unavailable" in text and "Never pretend" in text


# ---- the write tools, end to end (no LLM) ------------------------------------------------------


@pytest.fixture(scope="module")
def db():
    yield from seeded_schema()


def scenario(db, pool=None, interrupted=False, session=None):
    """(agent, ctx, pool) wired to a real seeded schema; create inside a running loop."""

    async def build():
        p = pool or FakePool(db["schema"])
        ready = asyncio.get_running_loop().create_future()
        ready.set_result((p, await load_clinic(FakePool(db["schema"]))))
        ctx = StubCtx(CallState(ready=ready), interrupted, session)
        return Receptionist("x"), ctx, p

    return build()


def open_days(n: int, closed: frozenset[date] = SEED_CLOSED) -> list[str]:
    """The next n days the clinic is open (not Sunday, not a seeded closure), starting 3 days
    from now, as ISO dates. Each test books on its own day, so tests never collide on the shared
    throwaway schema."""
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    days = (today + timedelta(days=3 + i) for i in range(366))
    return [d.isoformat() for d in days if d.weekday() != 6 and d not in closed][:n]


def test_open_days_skip_sundays_and_seeded_closures():
    closed = frozenset(date.fromisoformat(d) for d in open_days(3, frozenset()))
    days = [date.fromisoformat(d) for d in open_days(6, closed)]
    assert len(days) == 6 and not closed & set(days)
    assert all(d.weekday() != 6 for d in days)


DAYS = open_days(12)
BOOKING = {"specialty": "Dental", "doctor": "joshi", "day": DAYS[0], "at_time": "11:00",
           "patient_name": "Asha Rao", "phone": "98765 43210"}  # fmt: skip


async def prepare(agent, ctx, **kwargs):
    """A prepare tool speaks the read-back and then stops the model from adding anything."""
    with pytest.raises(StopResponse):
        await call(agent, "prepare_booking", ctx, **kwargs)


def test_the_booking_flow_is_spoken_by_code_then_confirmed(db):
    async def go():
        agent, ctx, pool = await scenario(db)
        try:
            await prepare(agent, ctx, **BOOKING)
            wrote_early = await pool.fetchval("SELECT count(*) FROM appointments")
            pending = ctx.userdata.pending
            with pytest.raises(StopResponse):  # D-046: code speaks it
                await call(agent, "confirm_pending", ctx)
            return wrote_early, pending, ctx
        finally:
            await pool.close()

    wrote_early, pending, ctx = asyncio.run(go())
    (spoken, interruptible), (confirmed, _) = ctx.session.said
    assert spoken == f"To confirm: {pending.readback}. Is that correct?"
    assert "phone number 9 8 7 6 5 4 3 2 1 0" in spoken  # digit by digit, from the stored value
    assert interruptible is True  # D-080: a correction is heard at once; delivered() guards yes
    assert wrote_early == 0 and pending.delivered()
    assert confirmed.startswith("The appointment is booked. Your booking code is M R C")
    assert confirmed.endswith("Is there anything else I can help you with?")
    assert ctx.userdata.pending is None and ctx.interruptions_blocked
    assert (FILLER_WRITE, FILLER_WRITE_DELAY_S) in ctx.fillers  # D-075: later than a lookup's


def test_a_correction_replaces_the_stored_number_and_the_new_number_is_what_is_spoken(db):
    """The call that went wrong: the number was misheard, the caller corrected it."""

    async def go():
        agent, ctx, pool = await scenario(db)
        try:
            await prepare(agent, ctx, **BOOKING | {"day": DAYS[1], "phone": "9876500004"})
            await prepare(agent, ctx, **BOOKING | {"day": DAYS[1], "phone": "9876500001"})
            with pytest.raises(StopResponse):
                await call(agent, "confirm_pending", ctx)
            row = await pool.fetchrow(
                "SELECT p.phone FROM appointments a JOIN patients p ON p.id = a.patient_id"
                " WHERE a.appointment_date = $1",
                date.fromisoformat(DAYS[1]),
            )
            return ctx, row
        finally:
            await pool.close()

    ctx, row = asyncio.run(go())
    first, second, _done = (text for text, _ in ctx.session.said)
    assert "9 8 7 6 5 0 0 0 0 4" in first and "9 8 7 6 5 0 0 0 0 4" not in second
    assert "phone number 9 8 7 6 5 0 0 0 0 1" in second  # what the caller heard last
    assert row["phone"] == "+919876500001"  # ...is exactly what was written


@pytest.mark.parametrize(
    "session",
    [StubSession(speech_done=False), StubSession(interrupted=True)],
    ids=["still-playing", "cut-off"],
)
def test_a_yes_does_not_count_until_the_whole_read_back_was_delivered(db, session):
    async def go():
        agent, ctx, pool = await scenario(db, session=session)
        try:
            await prepare(agent, ctx, **BOOKING | {"day": DAYS[2]})
            with pytest.raises(ToolError, match="did not finish playing"):
                await call(agent, "confirm_pending", ctx)
            return await pool.fetchval(
                "SELECT count(*) FROM appointments WHERE appointment_date = $1",
                date.fromisoformat(DAYS[2]),
            )
        finally:
            await pool.close()

    assert asyncio.run(go()) == 0  # nothing was written


def test_confirm_with_nothing_pending_is_refused(db):
    async def go():
        agent, ctx, pool = await scenario(db)
        try:
            return await call(agent, "confirm_pending", ctx)
        finally:
            await pool.close()

    with pytest.raises(ToolError, match="Nothing is waiting"):
        asyncio.run(go())


def test_a_stale_pending_action_cannot_be_confirmed(db):
    async def go():
        agent, ctx, pool = await scenario(db)
        try:
            await prepare(agent, ctx, **BOOKING | {"day": DAYS[3]})
            ctx.userdata.pending.created -= 200  # the read-back was 200 s ago
            return await call(agent, "confirm_pending", ctx)
        finally:
            await pool.close()

    with pytest.raises(ToolError, match="Nothing is waiting"):
        asyncio.run(go())


def test_a_failed_request_speaks_nothing_and_clears_the_old_pending_action(db):
    async def go():
        agent, ctx, pool = await scenario(db)
        try:
            await prepare(agent, ctx, **BOOKING | {"day": DAYS[4]})
            with pytest.raises(ToolError, match="Valid specialties"):
                await call(agent, "prepare_booking", ctx, **BOOKING | {"specialty": "cardiology"})
            return ctx
        finally:
            await pool.close()

    ctx = asyncio.run(go())
    assert ctx.userdata.pending is None  # a later stray "yes" cannot confirm the old request
    assert len(ctx.session.said) == 1  # only the valid request was ever read back


def test_discard_forgets_the_pending_action(db):
    async def go():
        agent, ctx, pool = await scenario(db)
        try:
            await prepare(agent, ctx, **BOOKING | {"day": DAYS[5]})
            text = await call(agent, "discard_pending", ctx)
            return text, ctx.userdata.pending
        finally:
            await pool.close()

    text, pending = asyncio.run(go())
    assert "Nothing was saved" in text and pending is None


def test_an_unknown_outcome_keeps_the_action_and_a_retry_books_once(db):
    async def go():
        flaky = FakePool(db["schema"], fail_first=1)
        agent, ctx, pool = await scenario(db, pool=flaky)
        try:
            await prepare(agent, ctx, **BOOKING | {"day": DAYS[6]})
            first = await call(agent, "confirm_pending", ctx)
            kept = ctx.userdata.pending is not None
            with pytest.raises(StopResponse):  # connection is back: success is spoken by code
                await call(agent, "confirm_pending", ctx)
            second = ctx.session.said[-1][0]
            rows = await pool.fetchval(
                "SELECT count(*) FROM appointments WHERE appointment_date = $1",
                date.fromisoformat(DAYS[6]),
            )
            return first, kept, second, rows
        finally:
            await pool.close()

    first, kept, second, rows = asyncio.run(go())
    assert "Do NOT say it is done" in first and "Confirmed" not in first and kept
    assert second.startswith("The appointment is booked") and rows == 1


def test_an_interrupted_call_does_not_write(db):
    async def go():
        agent, ctx, pool = await scenario(db, interrupted=True)
        try:
            await prepare(agent, ctx, **BOOKING | {"day": DAYS[7]})
            with pytest.raises(ToolError, match="interrupted"):
                await call(agent, "confirm_pending", ctx)
            return await pool.fetchval(
                "SELECT count(*) FROM appointments WHERE appointment_date = $1",
                date.fromisoformat(DAYS[7]),
            )
        finally:
            await pool.close()

    assert asyncio.run(go()) == 0


# ---- one voice per turn: configuration and speech cleanup ----------------------------------------


def test_the_llm_is_configured_so_replies_cannot_run_on(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key-not-real")
    opts = make_llm()._opts
    assert opts.parallel_tool_calls is False  # never a tool call plus words plus a second tool
    assert opts.temperature <= 0.3 and opts.max_completion_tokens <= 300
    assert opts.reasoning_effort == "low"  # D-036: locked; hidden reasoning is ~90% of output


@pytest.mark.parametrize(
    ("model", "effort"), [("google/gemma-4-31b-it", None), ("openai/gpt-6-luna", "none")]
)
def test_livekit_inference_models_get_the_same_caps_and_their_lowest_reasoning(
    monkeypatch, model, effort
):
    for k, v in (("LIVEKIT_API_KEY", "k"), ("LIVEKIT_API_SECRET", "s"), ("LIVEKIT_URL", "wss://x")):
        monkeypatch.setenv(k, v)
    m = make_llm(model)
    opts = m._opts.extra_kwargs
    assert m.model == model and opts["parallel_tool_calls"] is False
    assert opts["temperature"] <= 0.3 and opts["max_completion_tokens"] <= 300
    assert opts.get("reasoning_effort") == effort  # Gemma: any value at all turns reasoning ON


def test_the_session_llm_is_gemma_then_groq_and_sticky(monkeypatch):
    """D-043: Gemma on LiveKit Inference serves calls; Groq takes over when Gemma fails, with
    the same caps. Sticky keeps a call on Groq once it has switched."""
    for k, v in (("GROQ_API_KEY", "g"), ("LIVEKIT_API_KEY", "k"), ("LIVEKIT_API_SECRET", "s"),
                 ("LIVEKIT_URL", "wss://x")):  # fmt: skip
        monkeypatch.setenv(k, v)
    adapter = make_session_llm()
    primary, fallback = adapter._llm_instances
    assert primary.model == "google/gemma-4-31b-it"
    assert primary._opts.extra_kwargs["max_completion_tokens"] <= 300
    assert fallback.model == "openai/gpt-oss-120b" and fallback._opts.reasoning_effort == "low"
    assert adapter._sticky is True


def test_only_the_last_sentence_of_the_prompt_changes_from_day_to_day():
    """Groq caches an exact prompt prefix and exempts cached tokens from its limits. The prompt
    must be static: the date is its only changing part, and it comes last."""
    one, two = prompt_block(CLINIC, date(2026, 12, 5)), prompt_block(CLINIC, date(2026, 12, 6))
    cut = one.rindex("Today is")
    assert one[:cut] == two[:cut] and one != two
    assert re.search(r"\d{1,2}:\d{2}", one[cut:]) is None  # a date, never a clock time


def test_the_prompt_forbids_speaking_beside_a_tool_and_restating_details():
    for rule in (
        "write no words in that reply",
        "never restate details yourself",
        "Never change or round a time",
        "Never call a tool until you have every value",
    ):
        assert rule in BASE_INSTRUCTIONS  # fmt: skip


@pytest.mark.parametrize(
    ("said", "spoken"),
    [("Is that right?...... ok", "Is that right?. ok"), ("At 5:30\u202fPM", "At 5:30 PM"),
     ("Wait\u2026 sure", "Wait. sure"), ("Plain sentence.", "Plain sentence.")],
)  # fmt: skip
def test_text_is_cleaned_before_it_reaches_the_voice(said, spoken):
    assert speakable(said) == spoken


def stream(*pieces):
    """What the caller would hear when the model streams its reply in these pieces."""
    cutter = DraftCutter()
    return "".join(cutter.feed(piece) for piece in pieces) + cutter.flush()


@pytest.mark.parametrize(
    ("pieces", "heard"),
    [
        # the real glitch from the live call: extra drafts glued on with no space
        (["What time on Monday works for you?May I have your name and phone number, please?"],
         "What time on Monday works for you?"),
        (["What time works?M", "ay I have your name?"], "What time works?"),  # across chunks
        (["What time works?", "And what time would you prefer?"], "What time works?"),
        (["Is that right?...... Okay then."], "Is that right?."),  # padding dots
        (["Which day", "\u2026 I mean which time?"], "Which day"),
        (["Booked.Reference number 4."], "Booked."),
        (["Booked. Reference number 1.Need to end? "], "Booked. Reference number 1."),
        (["When after 10 works? Can you tell me the phone number?"], "When after 10 works? "),
        (["Sure. What day would you like? Also, your name?"], "Sure. What day would you like? "),
    ],
)  # fmt: skip
def test_a_second_draft_is_cut_but_the_first_is_kept(pieces, heard):
    assert stream(*pieces) == heard


@pytest.mark.parametrize(
    "reply",
    [
        "Dr. Sharma is free at 5:30 p.m. today. Shall I book it?",  # abbreviations
        "Your appointment is on Monday 30 November at 5.30 PM. Anything else?",
        "Sure, I can help. What day would you like?",
    ],
)
def test_normal_replies_are_never_touched(reply):
    assert stream(reply) == reply
    assert stream(*reply) == reply  # even streamed one character at a time


def test_a_doctor_the_caller_never_named_is_not_used_and_a_phone_they_never_said_is_refused(db):
    async def go():
        session = StubSession(heard="a consultation, 98765 43210")
        agent, ctx, pool = await scenario(db, session=session)
        try:
            with pytest.raises(ToolError, match="not what the caller said"):
                await call(agent, "prepare_booking", ctx, **BOOKING | {"phone": "98765 43211"})
            assert ctx.session.said == []  # nothing was read back
            # the model guesses "joshi" for 5 PM; the caller never said it, so the guess is
            # dropped and code picks the one doctor free then (Joshi works mornings only)
            with pytest.raises(StopResponse):
                await call(agent, "prepare_booking", ctx, **BOOKING | {"at_time": "17:00"})
            return ctx
        finally:
            await pool.close()

    said = asyncio.run(go()).session.said
    assert len(said) == 1 and "Dr. Rohan Sharma" in said[0][0] and "Joshi" not in said[0][0]


def test_spelled_out_digits_count_as_heard():
    from receptionist import digits_said

    assert digits_said("my number is nine eight 7 six five oh zero zero one one") == "9876500011"


def test_a_question_and_a_tool_call_in_one_reply_drops_the_tool_call(monkeypatch):
    tool_call = llm.FunctionToolCall(name="prepare_booking", arguments="{}", call_id="c1")
    chunks = [
        llm.ChatChunk(id="1", delta=llm.ChoiceDelta(role="assistant", content="Sharma or Joshi?")),
        llm.ChatChunk(id="1", delta=llm.ChoiceDelta(tool_calls=[tool_call])),
    ]

    async def fake_default(self, chat_ctx, tools, model_settings):
        for c in chunks:
            yield c

    class Default:
        llm_node = staticmethod(fake_default)

    monkeypatch.setattr(Agent, "default", Default, raising=False)

    async def go():
        return [c async for c in Receptionist("x").llm_node(None, [], None)]

    out = asyncio.run(go())
    assert all(not c.delta.tool_calls for c in out if isinstance(c, llm.ChatChunk) and c.delta)


def test_double_and_triple_digits_spoken_by_the_caller_count():
    from receptionist import digits_said

    assert digits_said("nine double eight triple five 1 2 3") == "9885551" + "23"


def hang_up_ctx(heard, pending=None, agent_said=None):
    state = CallState(ready=None, pending=pending)
    ctx = StubCtx(state, session=StubSession(heard=heard))
    if agent_said is not None:  # what the agent said just before the caller's words
        said = SimpleNamespace(type="message", role="assistant", text_content=agent_said)
        ctx.session.history.items.insert(0, said)
    return ctx


@pytest.mark.parametrize(
    "words",
    ["No, that's all, thanks", "Bye!", "nothing else", "No.", "Okay, I'm all set", "no thank you",
     "No, nothing.", "Nothing.", "No, I don't need anything.", "Nope, I'm good", "not really"],
)  # fmt: skip
def test_a_goodbye_hangs_up_after_the_spoken_goodbye(words):
    ctx = hang_up_ctx(words)
    with pytest.raises(StopResponse):
        asyncio.run(call(Receptionist("x"), "end_call", ctx))
    assert ctx.session.said == [("Thank you for calling. Take care, goodbye!", False)]
    assert ctx.session.shut_down  # only after the goodbye, which cannot be interrupted


@pytest.mark.parametrize(
    "words",
    [
        "can you please cut the call",
        "please hang up",
        "end the call",
        "that'll be all",
        "No, I'm fine",
    ],
)
def test_asking_to_end_the_call_hangs_up(words):
    ctx = hang_up_ctx(words)
    with pytest.raises(StopResponse):
        asyncio.run(call(Receptionist("x"), "end_call", ctx))
    assert ctx.session.shut_down


@pytest.mark.parametrize("words", ["Thanks", "okay", "what about Tuesday?", "yes", ""])
def test_a_mid_conversation_remark_gets_a_code_spoken_question_not_a_hang_up(words):
    ctx = hang_up_ctx(words)
    with pytest.raises(StopResponse):  # the model cannot add an improvised "Goodbye!"
        asyncio.run(call(Receptionist("x"), "end_call", ctx))
    assert not ctx.session.shut_down
    assert ctx.session.said == [("Is there anything else I can help you with?", True)]


@pytest.mark.parametrize("words", ["No preference.", "no, tuesday instead", "not sure yet"])
def test_a_no_with_a_request_in_it_is_not_a_goodbye(words):
    from receptionist import said_goodbye

    assert not said_goodbye(words.lower())


@pytest.mark.parametrize(
    "asked", ["Is there anything else I can help you with?", "Anything else today?"]
)
def test_end_call_after_anything_else_was_asked_hangs_up_instead_of_asking_again(asked):
    ctx = hang_up_ctx("hmm okay", agent_said=asked)  # words the regex cannot read as goodbye
    with pytest.raises(StopResponse):
        asyncio.run(call(Receptionist("x"), "end_call", ctx))
    assert ctx.session.shut_down  # live call 5: it asked "anything else?" seven times
    assert ctx.session.said == [("Thank you for calling. Take care, goodbye!", False)]


def test_end_call_after_another_question_still_asks_anything_else_first():
    ctx = hang_up_ctx("okay", agent_said="Would you like to book an appointment?")
    with pytest.raises(StopResponse):
        asyncio.run(call(Receptionist("x"), "end_call", ctx))
    assert not ctx.session.shut_down
    assert ctx.session.said == [("Is there anything else I can help you with?", True)]


def waiting():
    from tools.actions import PendingAction

    return PendingAction("cancel", "x", "+919876543210")


def test_a_bare_no_to_a_read_back_is_a_correction_not_a_goodbye():
    ctx = hang_up_ctx("no", pending=waiting())
    with pytest.raises(ToolError, match="answering the read-back"):
        asyncio.run(call(Receptionist("x"), "end_call", ctx))
    assert not ctx.session.shut_down and ctx.userdata.pending is not None


def test_a_goodbye_with_a_read_back_waiting_discards_it_and_says_so():
    ctx = hang_up_ctx("no, that's all, bye", pending=waiting())
    with pytest.raises(StopResponse):
        asyncio.run(call(Receptionist("x"), "end_call", ctx))
    assert ctx.session.said[0][0].startswith("Nothing has been booked or changed. Thank you")
    assert ctx.session.shut_down and ctx.userdata.pending is None


@pytest.mark.parametrize(
    ("reply", "caller", "pending", "ends"),
    [
        ("Goodbye! Have a nice day.", "no thanks", False, True),
        ("Okay, bye!", "that's all", False, True),
        ("Goodbye!", "no", True, False),  # a "no" to a waiting read-back is not a farewell
        ("Goodbye!", "what about tuesday", False, False),  # the caller is not leaving
        ("Is there anything else?", "no thanks", False, False),  # no goodbye in the reply
    ],
)  # fmt: skip
def test_a_goodbye_the_model_says_itself_still_ends_the_call_only_after_a_farewell(
    reply, caller, pending, ends
):
    from receptionist import model_goodbye_ends_call

    assert model_goodbye_ends_call(reply, caller, pending) is ends


def test_silence_asks_once_then_hangs_up_and_speech_resets_it():
    from receptionist import attach_silence_guard

    s = StubSession()
    attach_silence_guard(s)
    state = s.handlers["user_state_changed"]
    away, speaking = SimpleNamespace(new_state="away"), SimpleNamespace(new_state="speaking")
    state(away)
    assert [t for t, _ in s.said] == ["Are you still there?"] and not s.shut_down
    assert s.away_resets == 1  # "away" fires once; without this, silence never ends the call
    state(speaking)  # the caller came back
    state(away)
    assert [t for t, _ in s.said][-1] == "Are you still there?" and not s.shut_down
    state(away)  # silent again with no answer in between
    assert s.said[-1][0].startswith("Thank you for calling") and s.shut_down


def test_silence_checks_are_capped_per_call():
    from receptionist import attach_silence_guard

    s = StubSession()
    attach_silence_guard(s)
    state = s.handlers["user_state_changed"]
    away, speaking = SimpleNamespace(new_state="away"), SimpleNamespace(new_state="speaking")
    for _ in range(2):  # noise or a one-word reply each time, then silence again
        state(away)
        state(speaking)
    assert [t for t, _ in s.said].count("Are you still there?") == 2 and not s.shut_down
    state(away)  # a third silence never loops: the call ends
    assert s.shut_down


class _FakeStream(llm.LLMStream):
    def __init__(self, parent, *, delay, text, **kw):
        super().__init__(parent, **kw)
        self._delay, self._text = delay, text

    async def _run(self):
        await asyncio.sleep(self._delay)
        self._event_ch.send_nowait(llm.ChatChunk(
            id="x", delta=llm.ChoiceDelta(role="assistant", content=self._text)))  # fmt: skip


class _FakeLLM(llm.LLM):
    def __init__(self, name, delay):
        super().__init__()
        self._name, self._delay = name, delay

    @property
    def model(self):
        return self._name

    def chat(self, *, chat_ctx, tools=None, conn_options=None, **kw):
        return _FakeStream(self, delay=self._delay, text=self._name, chat_ctx=chat_ctx,
                           tools=tools or [], conn_options=conn_options)  # fmt: skip


async def _reply(adapter):
    stream = adapter.chat(chat_ctx=llm.ChatContext())
    return "".join([c.delta.content async for c in stream if c.delta and c.delta.content])


def test_a_primary_that_sends_no_words_in_time_is_replaced(monkeypatch):
    """D-044: Gemma kept the connection open and sent nothing for 12.7 s on a live call."""
    import receptionist

    monkeypatch.setattr(receptionist, "FIRST_TOKEN_LIMIT_S", 0.2)

    async def go():
        backup = _FakeLLM("backup", 0.0)
        slow = receptionist._FirstTokenAdapter([_FakeLLM("stalled", 5.0), backup], sticky=True)
        fast = receptionist._FirstTokenAdapter([_FakeLLM("fast", 0.0), backup], sticky=True)
        return await asyncio.wait_for(_reply(slow), 3), await _reply(fast)

    assert asyncio.run(go()) == ("backup", "fast")  # a prompt primary is left alone


def test_a_second_booking_at_the_same_time_is_refused_without_asking_for_the_number_again(db):
    """Call 7b: the number was given for the first booking, then asked for again (D-048)."""

    async def go():
        agent, ctx, pool = await scenario(db)
        try:
            await prepare(agent, ctx, **BOOKING | {"day": DAYS[8]})
            with pytest.raises(StopResponse):
                await call(agent, "confirm_pending", ctx)
            # the model passes no phone: the number heard for the first booking is reused
            return await call(agent, "check_availability", ctx, specialty="Skin",
                              day=DAYS[8], at_time="11:00")  # fmt: skip
        finally:
            await pool.close()

    text = asyncio.run(go())
    assert text.startswith("This patient already has a Dental appointment with Dr. Priya Joshi")
    assert "different person" in text  # no name yet: a family member on this phone may go ahead


@pytest.mark.parametrize(
    ("turns", "expected"),
    [(["I have itchiness, which doctor?", "skin"], "This is Skin."),
     (["I have itchiness, which doctor?", "on my scalp"], "This is Hair."),
     (["I have itchiness, which doctor?"], "That could be Hair or Skin.")],
)  # fmt: skip
def test_the_answer_to_skin_or_scalp_settles_the_specialty(db, turns, expected):
    """Call 2026-12-06: "skin" was routed alone (no tag), fell back to the tie, and the agent
    asked "skin or scalp?" two more times (D-054)."""
    session = StubSession()
    session.history.items = [SimpleNamespace(type="message", role="user", text_content=t)
                             for t in turns]  # fmt: skip

    async def go():
        agent, ctx, pool = await scenario(db, session=session)
        try:
            return await call(agent, "find_doctor_for", ctx, condition="itchiness")
        finally:
            await pool.close()

    assert asyncio.run(go()).startswith(expected)


@pytest.mark.parametrize(
    ("said", "likely", "expected"),
    [("I have fine lines on my face", "skin", "The clinic's list does not name this, but it may "
      "be Skin. Ask the caller"),  # the list missed: the model's reading, to be confirmed
     ("I have fine lines on my face", "Skin consultation", "The clinic's list does not name "
      "this, but it may be Skin."),  # Gemma's own wording in the 2026-12-09 eval
     ("I have fine lines on my face", "Skin or Hair", "None of this clinic's specialties"),
     ("I have fine lines on my face", "Cardiology", "None of this clinic's specialties"),
     ("I have fine lines on my face", None, "None of this clinic's specialties"),
     ("I have a toothache", "Skin", "This is Dental."),  # the list always beats the model
     ("I have itchiness", "Skin", "That could be Hair or Skin.")],  # a real tie: still ask
)  # fmt: skip
def test_the_models_reading_counts_only_when_the_list_misses(db, said, likely, expected):
    """D-063: "baldness in my hair" matched no tag (call 2026-12-08). The model's reading of the
    caller is a fallback, checked against this clinic's specialties and confirmed with them."""
    session = StubSession()
    session.history.items = [SimpleNamespace(type="message", role="user", text_content=said)]

    async def go():
        agent, ctx, pool = await scenario(db, session=session)
        try:
            return await call(agent, "find_doctor_for", ctx, condition=said, likely=likely)
        finally:
            await pool.close()

    assert asyncio.run(go()).startswith(expected)


def test_fillers_are_short_and_only_for_steps_that_are_really_slow():
    """D-059, cloud call 2: a 25-character filler at 0.4 s made each lookup's answer wait ~2 s for
    the filler to finish. The answer always waits for the whole filler, so it must stay short."""
    assert FILLER_DELAY_S >= 1.0
    assert all(len(f) <= 15 for f in (FILLER_CHECK, FILLER_WRITE))


def test_a_normal_write_finishes_before_its_filler_can_start():
    """D-075: writes measured 0.90 to 1.27 s (`tool_s`, cloud calls 2026-12-09). A filler at 1.0 s
    fired just before the result and the success line waited behind it (heard 3.2 to 3.9 s).
    The threshold must stay above the slowest normal write, with some room for Neon's jitter."""
    slowest_normal_write_s = 1.27
    assert FILLER_WRITE_DELAY_S >= slowest_normal_write_s + 0.3
    assert FILLER_WRITE_DELAY_S > FILLER_DELAY_S


def test_a_front_desk_call_back_is_read_back_then_stored_and_said_by_code(db):
    """D-081: the caller who asked for a person gets a stored request, not a repeated refusal."""

    async def go():
        agent, ctx, pool = await scenario(db)
        try:
            with pytest.raises(StopResponse):
                await call(agent, "prepare_callback", ctx, caller_name="Asha Rao",
                           phone="9123456780", topic="insurance")  # fmt: skip
            stored_early = await pool.fetchval("SELECT count(*) FROM callback_requests")
            with pytest.raises(StopResponse):
                await call(agent, "confirm_pending", ctx)
            row = await pool.fetchrow("SELECT phone, topic, caller_name FROM callback_requests")
            return stored_early, row, ctx
        finally:
            await pool.close()

    stored_early, row, ctx = asyncio.run(go())
    (readback, interruptible), (done, _) = ctx.session.said
    assert stored_early == 0  # nothing is saved before the yes
    assert readback.startswith("To confirm: a call back from the front desk about insurance")
    assert "phone number 9 1 2 3 4 5 6 7 8 0" in readback and interruptible
    assert tuple(row) == ("+919123456780", "insurance", "Asha Rao")
    assert done.startswith("Your request is with the front desk. They will call you back on the "
                           "number ending 6 7 8 0")  # fmt: skip


def test_a_call_back_to_a_number_the_caller_never_said_is_refused(db):
    async def go():
        agent, ctx, pool = await scenario(db)
        try:
            await call(agent, "prepare_callback", ctx, caller_name="Asha Rao",
                       phone="9000000000", topic="other")  # fmt: skip
        finally:
            await pool.close()

    with pytest.raises(ToolError, match="not what the caller said"):
        asyncio.run(go())


# ---- D-086: no request dropped in silence, no endless read-back --------------------------------

WIFE = {"patient_name": "Meera Rao", "at_time": "11:15"}


def on_a_call(db, steps, **kwargs):
    """Runs steps(agent, ctx) on a fresh call; returns (what code said, state, patients booked)."""

    async def go():
        agent, ctx, pool = await scenario(db, **kwargs)
        try:
            async with pool.acquire() as c:
                await c.execute("DELETE FROM appointments")
                await c.execute("DELETE FROM patients")
            await steps(agent, ctx)
            rows = await pool.fetch(
                "SELECT p.name FROM appointments a JOIN patients p ON p.id = a.patient_id"
                " WHERE a.status = 'booked' ORDER BY a.slot_start"
            )
            return [t for t, _ in ctx.session.said], ctx.userdata, [r["name"] for r in rows]
        finally:
            await pool.close()

    return asyncio.run(go())


async def stops(agent, name, ctx, **kwargs):
    with pytest.raises(StopResponse):
        await call(agent, name, ctx, **kwargs)


def test_a_second_request_waits_until_the_first_is_answered_and_both_get_booked(db):
    async def steps(agent, ctx):
        await prepare(agent, ctx, **BOOKING)
        await prepare(agent, ctx, **BOOKING | WIFE)
        await stops(agent, "confirm_pending", ctx)
        assert ctx.session.said[-2][1] is False  # "booked" cannot be talked over
        await stops(agent, "confirm_pending", ctx)

    said, state, booked = on_a_call(db, steps)
    assert said[1].startswith("Before that, your first request is not saved yet. To confirm:")
    assert "Asha Rao" in said[1] and said[2].startswith("The appointment is booked")
    assert said[3].startswith("Now your other request. To confirm:") and "Meera Rao" in said[3]
    assert booked == ["Asha Rao", "Meera Rao"] and state.queued is state.pending is None


def test_declining_the_first_request_moves_on_to_the_second(db):
    async def steps(agent, ctx):
        await prepare(agent, ctx, **BOOKING)
        await prepare(agent, ctx, **BOOKING | WIFE)
        await stops(agent, "discard_pending", ctx)
        await stops(agent, "confirm_pending", ctx)

    said, _, booked = on_a_call(db, steps)
    assert said[2].startswith("Your first request was not saved. To confirm:")
    assert booked == ["Meera Rao"]


def test_asking_for_the_second_again_replaces_the_first_and_says_so(db):
    async def steps(agent, ctx):
        await prepare(agent, ctx, **BOOKING)
        for _ in range(2):
            await prepare(agent, ctx, **BOOKING | WIFE)

    said, state, booked = on_a_call(db, steps)
    assert said[2].startswith("Your first request was not saved. To confirm:")
    assert state.pending.patient_name == "Meera Rao" and state.queued is None and booked == []


def test_a_second_request_that_is_not_possible_still_mentions_the_first(db):
    async def steps(agent, ctx):
        await prepare(agent, ctx, **BOOKING)
        with pytest.raises(ToolError, match="their first request was not saved"):
            await call(agent, "prepare_booking", ctx, **BOOKING | WIFE | {"at_time": "23:00"})

    assert on_a_call(db, steps)[1].pending is None


@pytest.mark.parametrize("change", [{"patient_name": "Asha Roy"}, {"at_time": "11:15"}])
def test_a_corrected_name_or_time_replaces_the_request_at_once(db, change):
    async def steps(agent, ctx):
        await prepare(agent, ctx, **BOOKING)
        await prepare(agent, ctx, **BOOKING | change)

    said, state, _ = on_a_call(db, steps)
    assert said[1].startswith("To confirm:") and state.queued is None


def test_the_same_details_are_explained_once_and_then_the_loop_stops(db):
    async def steps(agent, ctx):
        await prepare(agent, ctx, **BOOKING)
        await prepare(agent, ctx, **BOOKING)
        with pytest.raises(ToolError, match="front desk"):
            await call(agent, "prepare_booking", ctx, **BOOKING)
        assert ctx.userdata.pending is None
        await prepare(agent, ctx, **BOOKING)  # "book it like that": read back as usual
        await stops(agent, "confirm_pending", ctx)

    said, _, booked = on_a_call(db, steps)
    assert said[1].startswith("These are the same details as before.")
    assert said[2].startswith("To confirm:") and booked == ["Asha Rao"]


def test_a_cut_off_read_back_is_repeated_without_counting_as_turned_down(db):
    async def steps(agent, ctx):
        for _ in range(4):
            await prepare(agent, ctx, **BOOKING)

    said, _, _ = on_a_call(db, steps, session=StubSession(interrupted=True))
    assert len(said) == 4 and all(s.startswith("To confirm:") for s in said)


def test_goodbye_never_says_nothing_was_booked_after_a_booking(db):
    async def steps(agent, ctx):
        await prepare(agent, ctx, **BOOKING)
        await stops(agent, "confirm_pending", ctx)
        await prepare(agent, ctx, **BOOKING | WIFE)
        ctx.session.history.items.append(
            SimpleNamespace(type="message", role="user", text_content="that's all, bye")
        )
        await stops(agent, "end_call", ctx)

    assert on_a_call(db, steps)[0][-1].startswith("That last request was not saved. Thank you")


@pytest.mark.parametrize(("asked", "stuck"), [(1, False), (2, True)])
def test_asking_what_to_change_twice_running_brings_in_the_way_out(monkeypatch, asked, stuck):
    seen = []

    async def fake_default(self, chat_ctx, tools, model_settings):
        seen.append(chat_ctx)
        yield llm.ChatChunk(id="1", delta=llm.ChoiceDelta(role="assistant", content="Okay."))

    monkeypatch.setattr(Agent.default, "llm_node", fake_default)
    history = llm.ChatContext.empty()
    for _ in range(asked):
        history.add_message(role="user", content="No, leave the date out.")
        history.add_message(role="assistant", content="What should I change?")
    size = len(history.items)

    async def go():
        async for _ in Receptionist("x").llm_node(history, [], None):
            pass

    asyncio.run(go())
    assert ("front desk" in (seen[0].items[-1].text_content or "")) is stuck
    assert len(history.items) == size  # the call's own history is never edited
