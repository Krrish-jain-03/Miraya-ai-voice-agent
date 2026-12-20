"""D-088: the caller is greeted at once, and the database opens behind the greeting.

These run the real entrypoint and a real AgentSession. Only the model, speech and the database
are stand-ins, so the order of events is the one a caller gets."""

import asyncio
import time
from types import SimpleNamespace

import pytest
from livekit.agents import NOT_GIVEN, APIConnectionError, llm

import agent
import receptionist
from receptionist import (
    DOWN_SAID,
    FILLER_CHECK,
    TROUBLE,
    TROUBLE_BYE,
    CallState,
    close_call,
    trouble_words,
)
from tools.clinic import Clinic, Doctor

CLINIC = Clinic(
    1, "Test Clinic", "Asia/Kolkata",
    {"Dr. A": Doctor(1, "Dr. A", "Dental", 300, ("fever",), "she/her", "", "Monday")}, "",
)  # fmt: skip
GREETING = "Hello, thank you for calling Miraya Clinic. How can I help you today?"


class _Pool:
    closed = False

    async def close(self):
        self.closed = True


class _Stream(llm.LLMStream):
    async def _run(self):
        delta = llm.ChoiceDelta(role="assistant", content="Sure, go ahead.")
        self._event_ch.send_nowait(llm.ChatChunk(id="1", delta=delta))


class _Model(llm.LLM):
    """Records the system prompt of every request it is sent."""

    def __init__(self):
        super().__init__()
        self.prompts = []

    def chat(self, *, chat_ctx, tools=None, conn_options=None, **kw):
        self.prompts.append(chat_ctx.items[0].text_content)
        return _Stream(self, chat_ctx=chat_ctx, tools=tools or [], conn_options=conn_options)


def call(monkeypatch, open_call, then, limit=None, model=None):
    """Answer one call with `open_call` as the database, run `then(call)`, and hang up."""
    c = SimpleNamespace(model=model or _Model(), heard=[], session=None, shutdown=[])
    started = 0.0

    def capture(session, tags):
        c.session = session

        @session.on("conversation_item_added")
        def _on_item(ev):
            if ev.item.type == "message":
                c.heard.append((ev.item.role, ev.item.text_content, time.monotonic() - started))

    monkeypatch.setattr(agent, "open_call", open_call)
    monkeypatch.setattr(agent, "make_session_llm", lambda: c.model)
    monkeypatch.setattr(agent, "make_stt", lambda: (NOT_GIVEN, "fake"))
    monkeypatch.setattr(agent, "make_tts", lambda: (NOT_GIVEN, "fake"))
    monkeypatch.setattr(agent, "make_room_options", lambda: NOT_GIVEN)
    monkeypatch.setattr(agent, "attach_metrics_logger", capture)
    if limit is not None:
        monkeypatch.setattr(agent, "OPEN_LIMIT_S", limit)
    ctx = SimpleNamespace(
        simulation_context=lambda: None, room=NOT_GIVEN, shutdown=lambda reason: None,
        proc=SimpleNamespace(userdata={"vad": NOT_GIVEN, "greeting": agent.make_greeting()}),
        add_shutdown_callback=c.shutdown.append, delete_room=None,
    )  # fmt: skip

    async def go():
        nonlocal started
        started = time.monotonic()
        c.task = asyncio.create_task(agent.entrypoint(ctx))
        try:
            await then(c)
        finally:
            c.task.cancel()
            await asyncio.gather(c.task, return_exceptions=True)
            await c.session.aclose()
            await c.shutdown[0]()  # the pool callback is registered first

    asyncio.run(asyncio.wait_for(go(), 20))
    return c


async def heard(c, words, timeout=5):
    async with asyncio.timeout(timeout):
        while not any(words in text for _, text, _ in c.heard):
            await asyncio.sleep(0.01)
    return next(at for _, text, at in c.heard if words in text)


def slow_db(pool, seconds):
    async def open_call():
        await asyncio.sleep(seconds)
        return pool, CLINIC

    return open_call


def test_the_greeting_names_the_clinic_from_its_data():
    assert agent.make_greeting() == GREETING


def test_the_caller_is_greeted_while_the_database_is_still_opening(monkeypatch):
    pool, opened, at = _Pool(), asyncio.Event(), {}

    async def open_call():  # opens only once the greeting was heard: waiting for it would hang
        await opened.wait()
        return pool, CLINIC

    async def then(c):
        await heard(c, GREETING)
        at["model_calls"] = len(c.model.prompts)
        opened.set()
        await c.task

    c = call(monkeypatch, open_call, then)
    assert at["model_calls"] == 0  # no model before the greeting either
    assert [t for _, t, _ in c.heard] == [GREETING] and pool.closed


def test_an_early_question_waits_for_the_clinic_facts(monkeypatch):
    """The caller talks over the greeting: the model must not answer before it knows the clinic."""

    async def then(c):
        await heard(c, GREETING)
        await c.session.run(user_input="Which doctors do you have?")

    c = call(monkeypatch, slow_db(_Pool(), 1.0), then)
    assert c.model.prompts and all("Test Clinic" in p for p in c.model.prompts)
    assert c.heard[-1][1] == "Sure, go ahead."


def test_later_turns_keep_the_clinic_facts_and_do_not_greet_twice(monkeypatch):
    async def then(c):
        await c.task
        await c.session.run(user_input="Hello")
        await c.session.run(user_input="Which doctors do you have?")

    c = call(monkeypatch, slow_db(_Pool(), 0), then)
    assert len(c.model.prompts) == 2 and all("Test Clinic" in p for p in c.model.prompts)
    assert [t for _, t, _ in c.heard].count(GREETING) == 1


async def _broken():
    raise OSError("db down")


@pytest.mark.parametrize("db, limit", [(_broken, None), (slow_db(_Pool(), 60), 0.2)])
def test_a_database_that_is_down_or_stuck_is_said_out_loud(monkeypatch, db, limit):
    async def then(c):
        await heard(c, DOWN_SAID)
        await c.session.run(user_input="Can I book for Monday?")

    c = call(monkeypatch, db, then, limit)
    assert [t for _, t, _ in c.heard][:2] == [GREETING, DOWN_SAID]
    assert "Never pretend" in c.model.prompts[-1]


class _Down(_Model):
    """Both models refuse: what the fallback adapter raises when nothing is left to try."""

    def chat(self, **kw):
        class Refused(_Stream):
            async def _run(self):
                raise APIConnectionError("all LLMs failed", retryable=False)

        self.prompts.append("")
        return Refused(self, chat_ctx=kw["chat_ctx"], tools=[], conn_options=kw["conn_options"])


def test_when_no_model_answers_the_caller_hears_an_apology_then_an_honest_end(monkeypatch):
    """D-091: seen in a real test call, the caller heard nothing at all."""
    closed = []

    async def then(c):
        await c.task
        c.session.on("close", lambda ev: closed.append(ev.reason.value))
        await c.session.run(user_input="Can I book for Monday?")
        assert c.heard[-1][1] == TROUBLE and not closed  # one bad moment does not end the call
        c.session.userdata.pending = object()
        await c.session.run(user_input="Hello?")
        async with asyncio.timeout(5):
            while not closed:
                await asyncio.sleep(0.01)

    c = call(monkeypatch, slow_db(_Pool(), 0), then, model=_Down())
    last = c.heard[-1][1]
    assert last.startswith(TROUBLE_BYE) and "has not been saved" in last
    assert [t for r, t, _ in c.heard if r == "assistant"] == [GREETING, TROUBLE, last]


def test_a_model_that_recovers_goes_on_as_normal():
    said = llm.ChatContext()
    said.add_message(role="assistant", content=TROUBLE)
    assert trouble_words(said.items, False).startswith(TROUBLE_BYE)
    assert "not been saved" not in trouble_words(said.items, False)
    said.add_message(role="assistant", content="Dr. Joshi is free at ten.")
    assert trouble_words(said.items, False) == TROUBLE  # the count starts again


def test_failed_early_drafts_do_not_close_the_call():
    """The SDK ends a session after its 4th model error; three drafts and a reply make four."""
    handlers = {}
    session = SimpleNamespace(on=lambda name: lambda f: handlers.setdefault(name, f))
    receptionist.attach_trouble_guard(session)
    for kind, kept in (("llm_error", True), ("stt_error", False)):
        error = SimpleNamespace(type=kind, recoverable=False)
        handlers["error"](SimpleNamespace(error=error))
        assert error.recoverable is kept


def test_a_caller_who_speaks_before_the_database_opens_hears_a_filler():
    said = []

    async def go(done):
        facts = asyncio.get_running_loop().create_future()
        if done:
            facts.set_result(("prompt", _Pool()))

        class Agent(receptionist.Receptionist):
            session = SimpleNamespace(say=lambda text, **kw: said.append(text))

        await Agent("base", facts).on_user_turn_completed(None, None)

    asyncio.run(go(True))
    assert said == []
    asyncio.run(go(False))
    assert said == [FILLER_CHECK]


def test_hanging_up_while_the_database_is_opening_leaves_nothing_behind():
    async def go():
        pool = _Pool()
        opening = CallState(ready=asyncio.create_task(slow_db(pool, 60)()))
        await close_call(opening)
        await asyncio.gather(opening.ready, return_exceptions=True)
        failed = CallState(ready=asyncio.create_task(_broken()))
        await asyncio.gather(failed.ready, return_exceptions=True)
        await close_call(failed)  # must not raise
        opened = CallState(ready=asyncio.create_task(slow_db(pool, 0)()))
        await opened.ready
        await close_call(opened)
        return opening.ready.cancelled(), pool.closed

    assert asyncio.run(go()) == (True, True)
