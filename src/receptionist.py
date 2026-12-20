"""The voice agent's brain: per-call state, the clinic prompt, and the tools (Turns 5a and 5b)."""

import asyncio
import logging
import os
import re
import time
from collections.abc import AsyncIterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Literal
from zoneinfo import ZoneInfo

import asyncpg
from livekit.agents import (
    Agent,
    APIError,
    ModelSettings,
    RunContext,
    StopResponse,
    ToolError,
    function_tool,
    inference,
    llm,
)
from livekit.agents.llm.fallback_adapter import (
    DEFAULT_FALLBACK_API_CONNECT_OPTIONS,
    FallbackLLMStream,
)
from livekit.agents.types import NOT_GIVEN
from livekit.plugins import groq

from db.migrate import clean_url
from tools import actions
from tools.booking import DB_ERRORS
from tools.clinic import SLOT_MINUTES
from tools.lookup import (
    Clinic,
    appointments_text,
    availability_text,
    load_clinic,
    parse_day,
    route_condition,
    say_date,
)
from tts_pool import skip_lead_in

logger = logging.getLogger("receptionist")

# D-059: a filler only for a step still running after this long, and short. Cloud call 2: at 0.4 s
# it fired on lookups that finished 0.25 s later, and the answer then waited ~2 s for it to end.
FILLER_DELAY_S = 1.0
# D-075: a write takes 0.9 to 1.3 s (`tool_s`), so at 1.0 s the filler fired just before the result
# and the success sentence waited behind "Just a moment." (heard 3.2 to 3.9 s, against about 2.0 s
# without it). Writes get their own, later threshold; a write slower than this still gets one.
FILLER_WRITE_DELAY_S = 1.8
FILLER_CHECK, FILLER_WRITE = "One moment.", "Just a moment."
BASE_INSTRUCTIONS = (
    "You are a friendly receptionist for a medical clinic, on a phone call. Say one or two short "
    "sentences per turn in plain spoken English: no lists, markdown or emojis. Ask only for what "
    "is still missing, and ask only ONE question per turn, then stop and wait. "
    "A phone number may arrive in pieces: if you have fewer than 10 digits in total, say only "
    "'Go ahead.' and join the pieces. "
    "TOOLS: when you call a tool, write no words in that reply; speak only after the result. "
    "Never call a tool until you have every value it needs: ask for the missing ones first. Pass "
    "days and times exactly as the caller said them (monday, the 15th, 5:30 pm) and never ask for "
    "a date or time format. Never change or round a time the caller gave. Never guess "
    "availability: use check_availability, and pass at_time when the caller named a time (its "
    "listed times are only samples, never the full list). "
    "BOOKING: every booking is a consultation with one specialty. If the caller describes a "
    "condition or asks who treats one, call find_doctor_for with it and your likely specialty: "
    "it decides. A "
    "procedure is never booked: offer that specialty's consultation instead. As soon as you "
    "know the specialty and the day, call check_availability before asking anything else, then "
    "say why a time is not available and offer the options it gives. Then collect the time, "
    "the patient's name and phone number (a doctor only if the caller names one), and call "
    "prepare_booking. "
    "To cancel or move: ask only for the phone number and the day of that appointment (or its "
    "booking code), then call prepare_cancel or prepare_reschedule directly: they find the "
    "appointment themselves, and if two match they say so, so ask which. Use "
    "find_my_appointments only to tell a caller what they have booked. "
    "If the caller wants another appointment and has not said their phone number in this call, "
    "ask for it first and pass it to check_availability. "
    "A prepare tool speaks the read-back and asks for the confirmation itself, so never "
    "ask the caller to confirm, and say nothing after it. "
    "If the caller corrects anything, call the prepare tool again with the corrected details; "
    "never restate details yourself. Only after a clear yes to the read-back call "
    "confirm_pending. If they say no or never mind, call discard_pending; and if they gave "
    "nothing different from the read-back, ask 'What should I change?' instead of preparing "
    "the same details again. "
    "When confirm_pending succeeds it speaks the result itself, so say nothing after it; if it "
    "reports a problem, tell the caller exactly that. Never say booked, cancelled or moved "
    "yourself. When the caller says they need nothing "
    "else, says goodbye or asks you to end the call, call end_call and write no words; never "
    "say goodbye yourself. "
    "OTHER QUESTIONS: answer from the clinic facts below, find_doctor_for and "
    "check_availability; after a "
    "check, tell the caller the result first. Answer the part you can. For anything else "
    "(insurance, reports, billing, medical advice) or a request for a person: say you cannot "
    "transfer calls and offer a call back from the front desk. If they want one, get their name "
    "and phone number and call prepare_callback; if not, ask what else you can help with. Never "
    "repeat the same refusal."
)
DOWN_NOTICE = (
    "The scheduling system is unavailable right now. Apologise, say you cannot check, book or "
    "change appointments at the moment, and ask the caller to try again shortly. Never pretend."
)
DOWN_SAID = (
    "I'm sorry, our scheduling system is not available right now, so I cannot check or change "
    "appointments. Please try again in a little while."
)
TROUBLE = "Sorry, I am having trouble right now. Please try again shortly."
TROUBLE_BYE = "Sorry, I am still having trouble, so I have to end this call."
OPEN_LIMIT_S = 15  # D-088: Neon usually opens in 1 to 3 s; past this, say so instead of silence
SPOKEN_JUNK = re.compile(r"\.{2,}|\u2026")  # runs of dots: the model sometimes pads with them
ODD_SPACES = re.compile("[\u00a0\u2009\u202f]")  # non-breaking spaces the model puts in times


def speakable(chunk: str) -> str:
    """Strip what a TTS voice should never be asked to pronounce."""
    return SPOKEN_JUNK.sub(".", ODD_SPACES.sub(" ", chunk))


class DraftCutter:
    """Cuts a reply the moment the model starts a SECOND draft of it.

    gpt-oss-120b on Groq sometimes glues extra drafts onto its answer ("What time?May I have
    your name?...Waiting for user"), and the caller hears the question two or three times. A
    real sentence break is followed by a space; a draft break is not. Streamed text is fed in
    piece by piece, so the state survives chunk boundaries. Abbreviations ("p.m.") are kept.
    """

    def __init__(self) -> None:
        self.cut = False
        self._prev = ""
        self._word = 0  # letters in the current word
        self._before_dot = 0  # letters in the word before the last ".": tells "p.m." from "Booked."
        self._digit_dot = False  # the last "." came right after a digit ("Reference number 1.")
        self._held = ""  # the sentence still being written: spoken only once it is complete
        self._said = False  # has any complete sentence gone out yet?

    def _ends_sentence(self) -> bool:
        return self._prev in ("?", "!") or (self._prev == "." and self._before_dot >= 2)

    def feed(self, text: str) -> str:
        """Returns only COMPLETE sentences. A second draft is cut, and the unfinished sentence
        it interrupted is dropped, so the caller never hears a dangling "Have any"."""
        out: list[str] = []
        for ch in text:
            if self.cut:
                break
            # "number 1.Need to end?": a number ends the sentence and a capital starts a draft
            after_number = self._prev == "." and self._digit_dot and ch.isupper()
            complete = self._ends_sentence() or after_number
            if (complete and (ch.isalpha() or ch == "(")) or ch == "…" or (
                self._prev == "." and ch == "."
            ):
                self.cut = True
                if complete:
                    out.append(self._held)  # the first draft was complete: keep it
                elif not self._said and not out:
                    out.append(self._held)  # nothing else to say: a fragment beats silence
                self._held = ""
                break
            if ch == ".":
                self._before_dot, self._digit_dot = self._word, self._prev.isdigit()
            self._word = self._word + 1 if ch.isalpha() else 0
            if ch.isspace() and self._ends_sentence():
                out.append(self._held + ch)  # a real sentence break: release the sentence
                self._held = ""
                if self._prev == "?":  # one question per turn: the caller answers it first
                    self.cut = True
                    break
            else:
                self._held += ch
            self._prev = ch
        text_out = "".join(out)
        self._said = self._said or bool(text_out.strip())
        return text_out

    def flush(self) -> str:
        """End of the reply: whatever sentence was still being written is complete now."""
        rest, self._held = ("" if self.cut else self._held), ""
        return rest


GROQ_REASONING_EFFORT = "low"  # gpt-oss on Groq: the lowest it accepts ("none" is rejected)
# LiveKit Inference models: billed to LiveKit Cloud credit, not our Groq quota (D-037).
# Each one's lowest reasoning setting: "low" would switch Gemma's (off by default) reasoning ON.
INFERENCE_MODELS = {"google/gemma-4-31b-it": {}, "openai/gpt-6-luna": {"reasoning_effort": "none"}}


def _without_extra(chat_ctx: llm.ChatContext) -> llm.ChatContext:
    """A copy of the history with provider-private `extra` removed (D-071). Gemma's replies carry
    thought signatures there; the SDK sends them as `extra_content`, which Groq answers with
    HTTP 400. The call's own history is left alone, so Gemma still gets its signatures back."""
    if not any(getattr(item, "extra", None) for item in chat_ctx.items):
        return chat_ctx  # the common case: nothing to strip, nothing to copy
    return llm.ChatContext([
        item.model_copy(update={"extra": {}}) if getattr(item, "extra", None) else item
        for item in chat_ctx.items
    ])  # fmt: skip


class _GroqLLM(groq.LLM):
    """Groq behind a shared history: it never sees what another provider left in it."""

    def chat(self, *, chat_ctx, **kwargs):
        return super().chat(chat_ctx=_without_extra(chat_ctx), **kwargs)


def make_llm(model: str = "openai/gpt-oss-120b") -> llm.LLM:
    """One tool call per step, low randomness and a hard length cap, so replies cannot run on."""
    if model in INFERENCE_MODELS:
        return inference.LLM(model=model, extra_kwargs={
            "temperature": 0.3, "parallel_tool_calls": False, "max_completion_tokens": 300,
            **INFERENCE_MODELS[model],
        })  # fmt: skip
    return _GroqLLM(
        model=model, temperature=0.3, parallel_tool_calls=False, max_completion_tokens=300,
        reasoning_effort=GROQ_REASONING_EFFORT,
    )  # fmt: skip


PRIMARY_MODEL = "google/gemma-4-31b-it"  # D-043: caches the prompt, no per-minute cliff (D-037)
FALLBACK_MODEL = "openai/gpt-oss-120b"  # Groq: used only when Gemma fails before any reply


FIRST_TOKEN_LIMIT_S = 2.5  # D-077 (was 4.0, D-044): normal 0.4-1.5 s, slowest healthy 1.9 s


class _FirstTokenStream(FallbackLLMStream):
    """The adapter's own timeout is a socket-read timeout: a provider that keeps the connection
    alive but sends no words never trips it. This one counts only words or a tool call, and a
    model that has none by the deadline is treated as failed, so the adapter moves on."""

    async def _try_generate(self, *, llm, check_recovery=False):
        stream = super()._try_generate(llm=llm, check_recovery=check_recovery)
        deadline = asyncio.get_running_loop().time() + FIRST_TOKEN_LIMIT_S
        started = False
        try:
            while True:
                wait = None if started else max(0.0, deadline - asyncio.get_running_loop().time())
                try:
                    chunk = await asyncio.wait_for(anext(stream), wait)
                except StopAsyncIteration:
                    return
                delta = chunk.delta
                started = started or bool(delta and (delta.content or delta.tool_calls))
                yield chunk
        finally:
            await stream.aclose()


class _FirstTokenAdapter(llm.FallbackAdapter):
    def chat(self, *, chat_ctx, tools=None, conn_options=DEFAULT_FALLBACK_API_CONNECT_OPTIONS,
             parallel_tool_calls=NOT_GIVEN, tool_choice=NOT_GIVEN, extra_kwargs=NOT_GIVEN):
        return _FirstTokenStream(
            self, chat_ctx=chat_ctx, tools=tools or [], conn_options=conn_options,
            parallel_tool_calls=parallel_tool_calls, tool_choice=tool_choice,
            extra_kwargs=extra_kwargs,
        )  # fmt: skip


def make_session_llm() -> llm.FallbackAdapter:
    """Gemma on LiveKit Inference first; Groq when a Gemma request fails before any reply (429,
    timeout, 5xx). Sticky: once a call moves to Groq it stays there, so the caller never hears
    the two models take turns. Each call builds its own adapter, so every call starts on Gemma."""
    return _FirstTokenAdapter([make_llm(PRIMARY_MODEL), make_llm(FALLBACK_MODEL)], sticky=True)


@dataclass
class CallState:
    """Per-call shared state, reached from tools as ctx.userdata."""

    ready: asyncio.Task  # resolves to (pool, clinic); started at call start, awaited by tools
    pending: actions.PendingAction | None = None  # the one action awaiting the caller's yes
    caller_phone: str | None = None  # the last number a tool accepted as said by the caller
    queued: actions.PendingAction | None = None  # a second request, read back after the first
    last_read: actions.PendingAction | None = None  # to notice the same details coming again
    repeats: int = 0  # times in a row the caller turned down these same details
    saved: bool = False  # something was written in this call


async def open_call() -> tuple[asyncpg.Pool, Clinic]:
    """One pool per call, on this call's own event loop (asyncpg pools are loop-bound)."""
    pool = await asyncpg.create_pool(
        clean_url(os.environ["DATABASE_URL"]),
        min_size=3, max_size=4,  # 3 warm: D-040
    )  # fmt: skip  # statement cache ON (D-060): Neon's PgBouncer keeps prepared statements, so a
    # query with parameters is 1 round trip, not 2 (measured 72 ms against 134 ms)
    return pool, await load_clinic(pool)


def prompt_block(clinic: Clinic, today: date) -> str:
    """Clinic facts and today's date. Resolving 'monday' or 'the 15th' is done by code, not here.

    Condition lists are left out (D-036): find_doctor_for routes conditions in code, and this
    block is re-sent on every request. The date goes last and changes once a day, so the
    prefix before it stays identical and Groq's prompt cache can serve it."""
    lines = []
    for spec in clinic.specialties:
        docs = clinic.doctors_in(spec)
        who = "; ".join(
            f"{d.name}" + (f" ({d.pronouns})" if d.pronouns else "")
            + f", {d.fee} rupees" + (f", works {d.hours}" if d.hours else "")
            for d in docs
        )
        lines.append(f"{spec} consultation ({SLOT_MINUTES} min): {who}")
    note = f" {clinic.policy_note}" if clinic.policy_note else ""
    return (f"Clinic: {clinic.name}.{note} Specialties: {' | '.join(lines)}. "
            f"Today is {say_date(today)} {today.year}.")  # fmt: skip


async def close_call(state: CallState) -> None:
    """Give the connections back however the call ended, even while they were still opening."""
    if not state.ready.done():
        state.ready.cancel()
    elif not state.ready.cancelled() and state.ready.exception() is None:
        await state.ready.result()[0].close()


async def instructions_for(
    state: CallState, limit: float = OPEN_LIMIT_S
) -> tuple[str, asyncpg.Pool | None]:
    """Prompt for this call. If the database is down, a prompt that says so instead of crashing."""
    try:
        # shield: a tool may still be waiting for the same task when this one gives up
        pool, clinic = await asyncio.wait_for(asyncio.shield(state.ready), limit)
    except Exception:  # too slow, or any startup failure: stay on the line and be honest
        logger.exception("could not open the clinic database")
        return f"{BASE_INSTRUCTIONS} {DOWN_NOTICE}", None
    return f"{BASE_INSTRUCTIONS} {prompt_block(clinic, today_in(clinic))}", pool


def today_in(clinic: Clinic) -> date:
    return datetime.now(UTC).astimezone(ZoneInfo(clinic.timezone)).date()


async def guarded(
    ctx: RunContext[CallState], fn, filler: str = FILLER_CHECK, delay: float = FILLER_DELAY_S
):
    """Run fn(pool, clinic) with a spoken filler if it is slow; failures become ToolErrors."""
    try:
        pool, clinic = await ctx.userdata.ready
        # D-064: heard, never in the history: Gemma answered its own "One moment." in the
        # history ("No problem, take your time.") instead of the tool's result.
        say = lambda _step: ctx.session.say(filler, add_to_chat_ctx=False)  # noqa: E731
        async with ctx.with_filler(say, delay=delay):
            return await fn(pool, clinic)
    except ValueError as e:  # bad name, date or slot: the message is written by us
        raise ToolError(str(e)) from None
    except (TimeoutError, *DB_ERRORS):
        raise ToolError(
            "The schedule did not respond. Tell the caller it could not be done just now "
            "and offer to try again."
        ) from None


WORD_DIGITS = {"zero": "0", "oh": "0", "one": "1", "two": "2", "three": "3", "four": "4",
               "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9"}  # fmt: skip


def caller_said(ctx: RunContext[CallState]) -> str:
    """Everything the caller has said so far, lower-cased: the only ground truth for tool values."""
    items = ctx.session.history.items
    return " ".join(
        (m.text_content or "") for m in items
        if getattr(m, "type", "") == "message" and m.role == "user"
    ).lower()  # fmt: skip


def digits_said(said: str) -> str:
    """The digits in the caller's words, also when STT wrote them out ("nine eight ...")."""
    def repeat(m: re.Match) -> str:  # "double five" -> "five five"
        return " ".join([m.group(2)] * (3 if m.group(1) == "triple" else 2))

    said = re.sub(r"\b(double|triple)\s+(\w+)", repeat, said)
    words = re.sub(r"[a-z]+", lambda w: WORD_DIGITS.get(w.group(), " "), said)
    return re.sub(r"\D", "", words)


def require_heard_phone(ctx: RunContext[CallState], phone: str) -> None:
    """A phone number the caller never said (a model guess or slip) never reaches the database."""
    wanted = re.sub(r"\D", "", phone)[-10:]
    if len(wanted) < 10 or wanted not in digits_said(caller_said(ctx)):
        raise ToolError(
            "That phone number is not what the caller said. Ask them to say their number again."
        )
    ctx.userdata.caller_phone = wanted  # heard and checked: later checks may reuse it


def heard_doctor(ctx: RunContext[CallState], doctor: str | None) -> str | None:
    """The doctor only if the caller named one. Otherwise None, and code asks or auto-picks."""
    if not doctor:
        return None
    words = re.findall(r"[a-z]+", doctor.lower())
    names = [t for t in words if t not in ("dr", "doctor") and len(t) > 2]
    said = caller_said(ctx)
    return doctor if any(t in said for t in names) else None


GOODBYE = "Thank you for calling. Take care, goodbye!"
ANYTHING_ELSE = "Is there anything else I can help you with?"
NOTHING_SAVED = "Nothing has been booked or changed. "
LAST_NOT_SAVED = "That last request was not saved. "  # something else was, earlier in this call
# D-086: said by code around a read-back, so no request is dropped and no read-back loops silently.
FIRST_THINGS_FIRST = "Before that, your first request is not saved yet. "
NOW_THE_OTHER = "Now your other request. "
FIRST_DROPPED = "Your first request was not saved. "
SAME_DETAILS = ("These are the same details as before. I always say the full date and the doctor's "
                "full name, so nothing gets mixed up. ")  # fmt: skip
WHAT_TO_CHANGE = "what should i change"
STUCK = (
    "The caller has turned down the same details more than once. Do not ask what to change again. "
    "Say in one short sentence that the calendar date and the doctor's full name only spell out "
    "what they asked for, then ask one question: book it like that, or have the front desk call "
    "them back?"
)
FAREWELL = re.compile(  # an explicit end of call: these count even while a read-back waits
    r"\b(bye|good ?bye|that'?s (all|it|everything)|that is (all|it)|nothing (else|more)"
    r"|no,? thanks?|no,? thank you|i'?m (good|done|fine|all set)|all set|see you"
    r"|have a (good|great|nice)|that'?ll be all|that (will|would) be all"
    r"|(cut|end|close|disconnect|drop)( the| this| my)? call|hang up|disconnect)\b"
)
DECLINE_WORDS = frozenset(  # a reply made ONLY of these declines: "No, nothing." "Nope, I'm good"
    "no nope nah nothing not really thanks thank you i i'm im don't dont need anything else "
    "more ok okay good fine that's it all".split()
)
STILL_THERE = "Are you still there?"
MAX_STILL_THERE = 2  # per call: silence after the last check ends the call
MODEL_BYE = re.compile(r"\b(good ?bye|bye)\b", re.IGNORECASE)


def last_user_text(items) -> str:
    """The caller's most recent message in a chat history, lower-cased ("" if none)."""
    for m in reversed(items):
        if getattr(m, "type", "") == "message" and m.role == "user":
            return (m.text_content or "").lower().strip()
    return ""


def asked_twice_what_to_change(items) -> bool:
    """Were the agent's last two messages both "What should I change?" (D-086)?"""
    said = [(m.text_content or "").lower() for m in items
            if getattr(m, "type", "") == "message" and m.role == "assistant"]  # fmt: skip
    return len(said) >= 2 and all(WHAT_TO_CHANGE in s for s in said[-2:])


def last_caller_words(ctx: RunContext[CallState]) -> str:
    return last_user_text(ctx.session.history.items)


def only_declines(words: str) -> bool:
    """ "no", "no, nothing", "nope, I'm good": no request in it. "no preference" has one."""
    tokens = re.findall(r"[a-z']+", words)
    return bool(tokens) and tokens[0] in ("no", "nope", "nah", "nothing", "not") and all(
        t in DECLINE_WORDS for t in tokens
    )


def said_goodbye(words: str, pending: bool = False) -> bool:
    """With a read-back waiting, a plain "no" answers the read-back, not "anything else?"."""
    return bool(FAREWELL.search(words)) or (not pending and only_declines(words))


def asked_anything_else(items) -> bool:
    """Was the agent's last message, before the caller's latest words, "anything else?"?"""
    heard_caller = False
    for m in reversed(items):
        if getattr(m, "type", "") != "message":
            continue
        if m.role == "user":
            heard_caller = True
        elif m.role == "assistant":
            return heard_caller and "anything else" in (m.text_content or "").lower()
    return False


def model_goodbye_ends_call(reply: str, caller_words: str, pending: bool) -> bool:
    """The model said goodbye in its own words after a real farewell: end the call anyway."""
    return bool(MODEL_BYE.search(reply)) and said_goodbye(caller_words, pending)


def hang_up(session, prefix: str = "") -> None:
    """Say goodbye from code, then close the call only once the whole goodbye has played."""
    session.say(prefix + GOODBYE, allow_interruptions=False).add_done_callback(
        lambda _: session.shutdown()
    )


def trouble_words(items, pending: bool) -> str:
    """D-091: what to say when no model can answer. Twice in a row: be honest and end the call."""
    last = next((m.text_content or "" for m in reversed(items)
                 if getattr(m, "type", "") == "message" and m.role == "assistant"), "")  # fmt: skip
    if TROUBLE not in last:
        return TROUBLE
    unsaved = " Your last request has not been saved." if pending else ""
    return f"{TROUBLE_BYE}{unsaved} Please call again a little later. Goodbye."


def attach_trouble_guard(session) -> None:
    """The apology is our answer to a failed model, so the failure must not close the call first:
    the SDK counts every failed early draft, and one long turn can hold four of them."""

    @session.on("error")
    def _on_error(ev) -> None:
        if getattr(ev.error, "type", "") == "llm_error":
            ev.error.recoverable = True

    @session.on("conversation_item_added")
    def _on_item(ev) -> None:  # added once it has been spoken, never for a discarded draft
        item = ev.item
        if getattr(item, "role", "") == "assistant" and TROUBLE_BYE in (item.text_content or ""):
            session.shutdown()


def attach_silence_guard(session) -> None:
    """Caller silent for the away timeout: ask if they are there; still silent, hang up."""
    asked = {"row": 0, "call": 0}  # checks since the caller last spoke / in the whole call

    @session.on("user_state_changed")
    def _on_state(ev) -> None:
        if ev.new_state == "speaking":
            asked["row"] = 0
        elif ev.new_state == "away":
            if asked["row"] or asked["call"] >= MAX_STILL_THERE:
                hang_up(session)
                return
            asked["row"] += 1
            asked["call"] += 1
            session.say(STILL_THERE)
            # The SDK reports "away" only once: the caller stays away until they speak. Make
            # them "listening" again so the next silent window can fire "away" a second time.
            session.reset_away_timer()


def read_back(ctx: RunContext[CallState], pending: actions.PendingAction, intro: str = "") -> None:
    """Make this THE action awaiting a yes, and speak it from code."""
    state = ctx.userdata
    state.pending = state.last_read = pending
    pending.created = time.monotonic()  # its time limit starts now, also after a wait in the queue
    words = f"{intro}To confirm: {pending.readback}. Is that correct?"
    # D-080: interruptible. A caller correcting a detail is heard at once instead of talking over
    # 10-17 s of read-back that then dropped their words. Safety stays in confirm_pending: a
    # read-back that was cut off is not delivered(), so a yes cannot book what was not heard.
    pending.speech = ctx.session.say(words, allow_interruptions=True)


async def stage(ctx: RunContext[CallState], make, patient: str = "") -> None:
    """Validate a request, store it as THE pending action, and speak the read-back from code.

    The spoken words come from the stored action, so what the caller hears is what would be
    written. The model adds nothing afterwards (StopResponse): no paraphrase, no repeat.
    A second request never silently replaces an unanswered first one: it waits in the queue.
    """
    state = ctx.userdata
    old, last = state.pending, state.last_read
    state.pending = None  # a new request replaces the old one, even if this one fails

    # Everything below is spoken only after the filler context has closed, so a late filler
    # can never play AFTER the question "Is that correct?".
    try:
        pending = await guarded(ctx, make)
    except ToolError as e:
        if old and patient and actions.clean_name(patient).lower() != old.patient_name.lower():
            raise ToolError(f"{e} Also say that their first request was not saved.") from None
        raise
    intro = ""
    if old and pending.separate_from(old):  # also when expired: it is still unanswered
        if state.queued is None or state.queued.readback != pending.readback:
            state.queued = pending
            read_back(ctx, old, FIRST_THINGS_FIRST)
            raise StopResponse()
        state.queued, intro = None, FIRST_DROPPED  # asked for again: they want this one instead
    # Heard in full, not accepted, and now the same again: say why, and the next time stop.
    same = (last and last.readback == pending.readback and last.delivered()
            and not last.expired())  # fmt: skip
    state.repeats = state.repeats + 1 if same else 0
    if state.repeats >= 2:
        state.repeats, state.last_read = 0, None  # a yes to the offer gets a normal read-back
        raise ToolError(STUCK)
    read_back(ctx, pending, intro or (SAME_DETAILS if same else ""))
    raise StopResponse()


class Receptionist(Agent):
    def __init__(self, instructions: str, facts: asyncio.Task | None = None) -> None:
        super().__init__(instructions=instructions)
        self._facts = facts  # resolves to (full prompt, pool); None: `instructions` is complete

    async def _with_clinic_facts(self, chat_ctx):
        """D-088: the greeting does not wait for the database, but the model's first answer does,
        so it never replies without the clinic facts. Later turns find them in place already."""
        if self._facts is None or chat_ctx is None:
            return chat_ctx
        prompt, _ = await asyncio.shield(self._facts)  # a discarded draft must not cancel it
        i = next((i for i, m in enumerate(chat_ctx.items)
                  if m.type == "message" and m.role == "system"), None)  # fmt: skip
        if i is None or chat_ctx.items[i].text_content == prompt:
            return chat_ctx
        chat_ctx = chat_ctx.copy()
        chat_ctx.items[i] = chat_ctx.items[i].model_copy(update={"content": [prompt]})
        return chat_ctx

    async def on_user_turn_completed(self, turn_ctx, new_message) -> None:
        if self._facts is not None and not self._facts.done():  # rare: spoke before it opened
            self.session.say(FILLER_CHECK, add_to_chat_ctx=False)

    async def llm_node(self, chat_ctx, tools, model_settings):
        chat_ctx = await self._with_clinic_facts(chat_ctx)
        if chat_ctx is not None and asked_twice_what_to_change(chat_ctx.items):
            chat_ctx = chat_ctx.copy()  # for this reply only: the call's own history is unchanged
            chat_ctx.add_message(role="system", content=(
                f"{STUCK} But if their last message names a different day, time, doctor, name or "
                "number, call the prepare tool with it instead."))  # fmt: skip
        cutter = DraftCutter()
        last_id, asked, spoken = "", False, []
        async for chunk in self._model_or_apology(chat_ctx, tools, model_settings):
            if isinstance(chunk, llm.ChatChunk):
                last_id = chunk.id
                if chunk.delta and chunk.delta.content:
                    # Judge the model's RAW words: the cutter holds back an unfinished sentence,
                    # so a final "...free?" is not released until after any tool call chunk.
                    asked = asked or "?" in chunk.delta.content
                    was_cut = cutter.cut
                    chunk.delta.content = cutter.feed(chunk.delta.content) or None
                    spoken.append(chunk.delta.content or "")
                    if cutter.cut and not was_cut:
                        logger.info("run-on reply cut: the model started a second draft")
                if asked and chunk.delta and chunk.delta.tool_calls:
                    # The model asked the caller something AND acted in the same breath, so it
                    # answered its own question. The caller's answer must come first.
                    chunk.delta.tool_calls = []
                    logger.info("tool call dropped: the model asked a question and did not wait")
            yield chunk  # everything else passes through untouched
        if rest := cutter.flush():
            spoken.append(rest)
            yield llm.ChatChunk(id=last_id, delta=llm.ChoiceDelta(role="assistant", content=rest))
        self._hang_up_after_model_goodbye("".join(spoken), chat_ctx)

    async def _model_or_apology(self, chat_ctx, tools, model_settings):
        """D-091: Gemma and Groq both refused. Say so as this turn's reply, instead of silence. As
        part of the reply it is spoken once, at the caller's turn, and dropped with its draft."""
        answered = False
        try:
            async for chunk in Agent.default.llm_node(self, chat_ctx, tools, model_settings):
                answered = True
                yield chunk
        except APIError as e:
            if answered:  # the caller has heard the start of a reply: do not talk over it
                raise
            logger.error("no model could answer: %s", type(e).__name__)
            words = trouble_words(chat_ctx.items, self.session.userdata.pending is not None)
            delta = llm.ChoiceDelta(role="assistant", content=words)
            yield llm.ChatChunk(id="trouble", delta=delta)

    def _hang_up_after_model_goodbye(self, reply: str, chat_ctx) -> None:
        """Safety net: the model said goodbye itself instead of calling end_call."""
        if not reply or chat_ctx is None:
            return
        try:
            session = self.session
        except RuntimeError:  # not attached to a session (unit tests)
            return
        pending = session.userdata.pending is not None
        if not model_goodbye_ends_call(reply, last_user_text(chat_ctx.items), pending):
            return
        logger.info("model said goodbye without end_call: closing after it is spoken")
        speech = session.current_speech
        if speech is None:
            session.shutdown()
        else:
            speech.add_done_callback(lambda _: session.shutdown())

    async def tts_node(self, text: AsyncIterable[str], model_settings: ModelSettings):
        async def cleaned():
            async for chunk in text:
                yield speakable(chunk)

        return skip_lead_in(Agent.default.tts_node(self, cleaned(), model_settings))

    @function_tool
    async def find_doctor_for(
        self, ctx: RunContext[CallState], condition: str, likely: str | None = None
    ) -> str:
        """Which specialty treats what the caller described (toothache, acne, hair fall...).
        condition: their words. likely: the clinic specialty you think fits. This decides."""
        try:
            _, clinic = await ctx.userdata.ready
        except Exception:
            raise ToolError("The schedule did not respond. Offer to try again.") from None
        words = last_caller_words(ctx)  # the caller's own latest words decide, not a paraphrase
        # D-054: an answer to "skin or scalp?" is "skin" alone, so it is also read together with
        # the condition. The first reading that settles ONE specialty wins; else the first tie.
        readings = [route_condition(clinic, s) for s in
                    (words, f"{condition} {words}", condition, caller_said(ctx))]  # fmt: skip
        spec, matched = next((r for r in readings if r[0]),
                             next((r for r in readings if r[1]), (None, [])))  # fmt: skip
        if spec:
            docs = "; ".join(f"{d.name} works {d.hours}" for d in clinic.doctors_in(spec))
            return f"This is {spec}. {spec} doctors: {docs}. Book a {spec} consultation."
        if matched:
            return (f"That could be {' or '.join(matched)}. Ask the caller which one; their "
                    "answer is the specialty to book, so do not call this tool again for it.")
        # D-063: the list missed ("fine lines"). The model's reading counts only if it names a
        # specialty this clinic has, and only after the caller agrees: a wrong guess costs a turn.
        # Whole words, exactly one: Gemma says "Skin consultation"; "Skin or Hair" is no guess.
        said = f" {' '.join(re.findall(r'[a-z0-9]+', (likely or '').lower()))} "
        named = [s for s in clinic.specialties if f" {s.lower()} " in said]
        guess = named[0] if len(named) == 1 else None
        if guess:
            logger.info("specialty from the model, not the list: %s", guess)  # never their words
            return (f"The clinic's list does not name this, but it may be {guess}. Ask the caller "
                    f"whether a {guess} consultation is what they want, and book it only after a "
                    "yes. Do not call this tool again for it.")
        return (f"None of this clinic's specialties lists that. This clinic offers only "
                f"{', '.join(clinic.specialties)} consultations: say so plainly and ask whether "
                "the problem fits one of them. Do not guess or refer them to the front desk.")

    @function_tool
    async def check_availability(
        self,
        ctx: RunContext[CallState],
        specialty: str,
        day: str,
        doctor: str | None = None,
        at_time: str | None = None,
        phone: str | None = None,
    ) -> str:
        """Free times and, if not free, the reason and nearest options. specialty: one from the
        clinic facts. day: as the caller said. doctor: only if named. at_time: a time they named.
        phone: if the caller said it: reports a clash with their own appointment."""
        if phone:
            require_heard_phone(ctx, phone)
        phone = phone or ctx.userdata.caller_phone  # D-048: a number heard earlier counts too
        return await guarded(
            ctx,
            lambda p, c: availability_text(
                p, c, specialty, parse_day(day, today_in(c)), doctor, at_time=at_time, phone=phone
            ),
        )

    @function_tool
    async def find_my_appointments(
        self,
        ctx: RunContext[CallState],
        phone: str,
        day: str | None = None,
        booking_code: str | None = None,
    ) -> str:
        """The caller's booked appointments, by day and/or booking code. phone: digits the caller
        said. day: as the caller said it."""
        require_heard_phone(ctx, phone)
        return await guarded(
            ctx,
            lambda p, c: appointments_text(
                p, c, phone, parse_day(day, today_in(c)) if day else None, booking_code
            ),
        )

    @function_tool
    async def prepare_booking(
        self,
        ctx: RunContext[CallState],
        specialty: str,
        day: str,
        at_time: str,
        patient_name: str,
        phone: str,
        doctor: str | None = None,
    ) -> None:
        """Step 1 of booking; saves nothing, speaks the read-back. Call only with specialty, day,
        time, name and phone as the caller said them. doctor: only if the caller named one."""
        require_heard_phone(ctx, phone)
        doctor = heard_doctor(ctx, doctor)  # never a doctor the caller did not name
        await stage(
            ctx,
            lambda p, c: actions.prepare_booking(
                p, c, specialty, doctor, parse_day(day, today_in(c)), at_time, patient_name, phone
            ),
            patient=patient_name,
        )

    @function_tool
    async def prepare_cancel(
        self,
        ctx: RunContext[CallState],
        phone: str,
        day: str | None = None,
        booking_code: str | None = None,
        which: str | None = None,
    ) -> None:
        """Step 1 of cancelling; saves nothing, speaks the read-back. Finds the appointment itself
        from phone plus day (as said) or booking code: no lookup needed first.
        which: if several match, the caller's choice (doctor, specialty or time)."""
        require_heard_phone(ctx, phone)
        await stage(
            ctx,
            lambda p, c: actions.prepare_cancel(
                p, c, booking_code, phone, parse_day(day, today_in(c)) if day else None, which
            ),
        )

    @function_tool
    async def prepare_reschedule(
        self,
        ctx: RunContext[CallState],
        phone: str,
        day: str,
        at_time: str,
        current_day: str | None = None,
        booking_code: str | None = None,
        doctor: str | None = None,
        which: str | None = None,
    ) -> None:
        """Step 1 of moving an appointment to day and at_time (the NEW slot), as the caller said
        them; saves nothing and speaks the read-back. Finds the appointment itself from phone plus
        current_day (its present day) or booking_code. doctor: only if a different one is wanted.
        which: if several match, the caller's choice (doctor, specialty or time)."""
        require_heard_phone(ctx, phone)
        doctor = heard_doctor(ctx, doctor)
        await stage(
            ctx,
            lambda p, c: actions.prepare_reschedule(
                p, c, booking_code, phone, parse_day(day, today_in(c)), at_time, doctor,
                current_day=parse_day(current_day, today_in(c)) if current_day else None,
                which=which,
            ),
        )

    @function_tool
    async def prepare_callback(
        self,
        ctx: RunContext[CallState],
        caller_name: str,
        phone: str,
        topic: Literal["insurance", "reports", "billing", "medical question", "other"],
    ) -> None:
        """Step 1 of a front-desk call back the caller accepted; speaks the read-back."""
        require_heard_phone(ctx, phone)
        await stage(
            ctx,
            lambda p, c: actions.prepare_callback(phone, caller_name, topic, today_in(c)),
        )

    @function_tool
    async def confirm_pending(self, ctx: RunContext[CallState]) -> str:
        """Carry out the saved action. Only after the caller clearly said yes to the read-back."""
        try:
            ctx.disallow_interruptions()  # a write must not be cut off half-way
        except RuntimeError:  # already interrupted: do not write
            raise ToolError("The caller interrupted. Ask them to confirm again.") from None
        state = ctx.userdata
        pending = state.pending
        if pending is None or pending.expired():
            state.pending = None
            raise ToolError("Nothing is waiting for confirmation. Ask what the caller wants.")
        if not pending.delivered():  # the caller never fully heard what would be written
            raise ToolError(
                "The read-back did not finish playing. Call the prepare tool again so it is "
                "read back in full before asking for a yes."
            )

        confirmed: list[str] = []  # the exact success words, if the database returned an id

        async def run(pool, clinic):
            out = await actions.execute(pool, clinic, pending)
            if out.done:
                state.pending = None  # finished or impossible; an unknown outcome stays pending
                state.last_read = None
            if out.say:
                confirmed.append(out.say)
                state.saved = True
            return out.text

        text = await guarded(ctx, run, filler=FILLER_WRITE, delay=FILLER_WRITE_DELAY_S)
        if confirmed and state.queued:  # D-086: now the request that waited
            queued, state.queued = state.queued, None
            ctx.session.say(confirmed[0], allow_interruptions=False)
            read_back(ctx, queued, NOW_THE_OTHER)
            raise StopResponse()
        if confirmed:  # D-046: code says it, so the model cannot improvise ("Take your time")
            ctx.session.say(f"{confirmed[0]} {ANYTHING_ELSE}", allow_interruptions=False)
            raise StopResponse()
        if state.queued:
            text += " Settle this first; if they give up on it, call discard_pending."
        return text  # failures and unknown outcomes: the model explains, with the alternatives

    @function_tool
    async def end_call(self, ctx: RunContext[CallState]) -> None:
        """Hang up when the caller says goodbye, needs nothing else or asks to end the call."""
        state = ctx.userdata
        pending = bool(state.queued or (state.pending and not state.pending.expired()))
        words = last_caller_words(ctx)
        if said_goodbye(words, pending):
            state.pending = state.queued = None  # never written: the caller did not say yes
            unsaved = LAST_NOT_SAVED if state.saved else NOTHING_SAVED
            hang_up(ctx.session, unsaved if pending else "")
            raise StopResponse()
        if pending:  # e.g. a "no" to the read-back: that is a correction, not a goodbye
            raise ToolError("The caller is answering the read-back. Ask what should change.")
        if asked_anything_else(ctx.session.history.items):  # asked already: never ask twice
            hang_up(ctx.session)
            raise StopResponse()
        ctx.session.say(ANYTHING_ELSE)  # code asks, so the model cannot improvise a goodbye
        raise StopResponse()

    @function_tool
    async def discard_pending(self, ctx: RunContext[CallState]) -> str:
        """Forget the saved action, when the caller says no or never mind."""
        state = ctx.userdata
        state.pending = None
        if state.queued:  # D-086: dropping the first request does not drop the second
            queued, state.queued = state.queued, None
            read_back(ctx, queued, FIRST_DROPPED)
            raise StopResponse()
        return "Discarded. Nothing was saved or changed."
