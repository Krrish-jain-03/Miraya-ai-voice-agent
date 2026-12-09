"""Gemma -> Groq fallback in the middle of a call (D-071).

Found by `lk agent simulate` (D-070): when Gemma was rejected after it had already answered, the
switch to Groq failed with HTTP 400 "property 'extra_content' is unsupported". Gemma's replies
carry provider-private `extra` data (thought signatures) in the shared chat history, the SDK
sends it as `extra_content`, and Groq refuses it.

No network: Groq is a mock HTTP endpoint that answers 400 to any message holding `extra_content`,
exactly as the real one did, and streams a normal reply otherwise.
"""

import asyncio
import json

import httpx2 as httpx
import openai
import pytest
from livekit.agents import APIStatusError, llm
from livekit.agents.llm.chat_context import ChatContext

import receptionist
from receptionist import _FirstTokenAdapter, _GroqLLM, _without_extra

GEMMA_SIGNATURE = {"google": {"thought_signature": "c2lnbmF0dXJl"}}


def history(*, with_extra: bool = True) -> ChatContext:
    """A mid-call history the way Gemma leaves it: a reply, a tool round trip, another reply."""
    extra = GEMMA_SIGNATURE if with_extra else {}
    ctx = ChatContext.empty()
    ctx.add_message(role="system", content="You are the receptionist.")
    ctx.add_message(role="user", content="Cancel my appointment on friday.")
    ctx.items.append(llm.FunctionCall(call_id="c1", name="prepare_cancel",
                                      arguments='{"day": "friday"}', extra=dict(extra)))
    ctx.items.append(llm.FunctionCallOutput(call_id="c1", name="prepare_cancel",
                                            output="To confirm: cancel it.", is_error=False))
    ctx.add_message(role="assistant", content="To confirm: cancel it. Is that correct?",
                    extra=dict(extra))  # fmt: skip
    ctx.add_message(role="user", content="Yes.")
    return ctx


class MockGroq:
    """Groq as an HTTP endpoint. Records every request body it is sent."""

    def __init__(self):
        self.bodies: list[dict] = []
        self.client = openai.AsyncClient(
            api_key="test", base_url="http://groq.test/openai/v1", max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self._handle)))  # fmt: skip

    def _handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        if any("extra_content" in m or any("extra_content" in tc for tc in m.get("tool_calls", []))
               for m in body["messages"]):
            return httpx.Response(400, json={"error": {
                "message": "'messages.1' : for 'role:assistant' the following must be satisfied"
                           "[('messages.1' : property 'extra_content' is unsupported)]",
                "type": "invalid_request_error"}})  # fmt: skip
        chunk = {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m",
                 "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Done."},
                              "finish_reason": None}]}  # fmt: skip
        end = {**chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
        sse = "".join(f"data: {json.dumps(c)}\n\n" for c in (chunk, end)) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)

    def llm(self, cls=_GroqLLM):
        return cls(model="openai/gpt-oss-120b", api_key="test", client=self.client)


class RejectedLLM(llm.LLM):
    """Gemma while the inference gateway answers 429."""

    @property
    def model(self):
        return "google/gemma-4-31b-it"

    def chat(self, *, chat_ctx, tools=None, conn_options=None, **kw):
        return _RejectedStream(self, chat_ctx=chat_ctx, tools=tools or [],
                               conn_options=conn_options)  # fmt: skip


class _RejectedStream(llm.LLMStream):
    async def _run(self):
        raise APIStatusError("rate limited", status_code=429, retryable=True)


async def say(model, ctx) -> str:
    stream = model.chat(chat_ctx=ctx)
    try:
        return "".join([c.delta.content async for c in stream if c.delta and c.delta.content])
    finally:
        await stream.aclose()


def sent_extra(bodies) -> bool:
    return any("extra_content" in json.dumps(b) for b in bodies)


def test_the_bug_is_real_plain_groq_rejects_a_history_with_gemma_extras():
    """Guards the guard: without the wrapper this exact history is refused with HTTP 400."""
    groq = MockGroq()

    async def go():
        with pytest.raises(Exception, match="extra_content"):
            await say(groq.llm(cls=receptionist.groq.LLM), history())

    asyncio.run(go())


def test_the_wrapped_groq_accepts_a_history_gemma_has_already_answered_in():
    groq = MockGroq()
    assert asyncio.run(say(groq.llm(), history())) == "Done."
    assert not sent_extra(groq.bodies)


def test_nothing_but_the_extras_changes_in_what_groq_is_sent():
    """Same messages, same order, same tool call: only `extra_content` is gone."""
    groq = MockGroq()
    asyncio.run(say(groq.llm(), history()))
    clean = MockGroq()
    asyncio.run(say(clean.llm(), history(with_extra=False)))
    assert groq.bodies[0]["messages"] == clean.bodies[0]["messages"]
    assert any(m.get("tool_calls") for m in groq.bodies[0]["messages"])  # the tool round trip


def test_the_shared_history_keeps_gemmas_signatures():
    """The copy is stripped, not the call's history: Gemma needs its signatures back on recovery."""
    ctx = history()
    stripped = _without_extra(ctx)
    assert stripped is not ctx
    assert all(not getattr(i, "extra", None) for i in stripped.items)
    assert [i.extra for i in ctx.items if getattr(i, "extra", None)] == [GEMMA_SIGNATURE] * 2
    assert [i.type for i in stripped.items] == [i.type for i in ctx.items]


def test_a_history_without_extras_is_passed_through_untouched():
    ctx = history(with_extra=False)
    assert _without_extra(ctx) is ctx  # no copy on the common first turns


def test_every_provider_private_key_is_removed_but_the_text_survives():
    ctx = ChatContext.empty()
    ctx.add_message(role="assistant", content="Hello.",
                    extra={"google": {"x": 1}, "livekit": {"y": 2}, "xai": {"z": 3}})  # fmt: skip
    (item,) = _without_extra(ctx).items
    assert item.extra == {} and item.text_content == "Hello."


def test_gemma_429_in_the_middle_of_a_call_falls_back_to_groq_and_stays_there():
    """The simulation failure end to end: Gemma rejected on turn 5, Groq must answer, and the
    next turn must stay on Groq (sticky) with the history still clean for it."""
    groq = MockGroq()
    adapter = _FirstTokenAdapter([RejectedLLM(), groq.llm()], sticky=True)

    async def go():
        ctx = history()
        first = await say(adapter, ctx)
        ctx.add_message(role="assistant", content=first)
        ctx.add_message(role="user", content="Thanks.")
        return first, await say(adapter, ctx)

    first, second = asyncio.run(go())
    assert (first, second) == ("Done.", "Done.")
    assert len(groq.bodies) == 2 and not sent_extra(groq.bodies)


def test_after_groq_answered_the_history_still_converts_for_gemma():
    """The signatures are still in the call's history after the fallback ran."""
    groq = MockGroq()
    ctx = history()
    asyncio.run(say(_FirstTokenAdapter([RejectedLLM(), groq.llm()], sticky=True), ctx))
    assert sum(1 for i in ctx.items if getattr(i, "extra", None)) == 2


def test_the_fallback_model_is_built_with_the_wrapper(monkeypatch):
    """make_llm is what a real call uses: a plain groq.LLM here would bring the bug back."""
    monkeypatch.setenv("GROQ_API_KEY", "dummy-for-test")  # never the real key
    for name in ("LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"):  # Gemma side of the adapter
        monkeypatch.setenv(name, "dummy-for-test")
    monkeypatch.setenv("LIVEKIT_URL", "wss://dummy.invalid")
    assert isinstance(receptionist.make_llm(receptionist.FALLBACK_MODEL), _GroqLLM)
    adapter = receptionist.make_session_llm()
    assert any(isinstance(m, _GroqLLM) for m in adapter._llm_instances)
