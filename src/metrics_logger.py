"""Per-turn latency and token logger. Writes numbers only to logs/metrics.jsonl (no transcripts, no
PII)."""

import json
import logging
import os
import time
from pathlib import Path

from livekit.agents import AgentSession, ConversationItemAddedEvent
from livekit.agents.llm import ChatMessage
from livekit.agents.metrics import LLMMetrics

LOG_PATH = Path("logs/metrics.jsonl")
logger = logging.getLogger("turn_metrics")
USER_FIELDS = ("transcription_delay", "end_of_turn_delay")
AGENT_FIELDS = ("llm_node_ttft", "tts_node_ttfb", "e2e_latency")
# Running LLM totals kept by the SDK (session.usage), and the name each delta is logged under.
# Groq exempts cached input from its rate limits: uncached input = input - cached.
USAGE_FIELDS = {
    "input_tokens": "llm_input_tokens",
    "input_cached_tokens": "llm_cached_tokens",
    "output_tokens": "llm_output_tokens",
    "output_reasoning_tokens": "llm_reasoning_tokens",  # hidden; already inside output_tokens
}


def pick(metrics: dict, fields: tuple[str, ...]) -> dict:
    """Keep only whitelisted numeric fields, rounded to ms. A whitelist cannot leak new data."""
    return {k: round(metrics[k], 3) for k in fields if isinstance(metrics.get(k), int | float)}


def llm_totals(session: AgentSession) -> dict[str, int]:
    """Cumulative LLM token counts for this call; the SDK keeps only running totals."""
    usage = [u for u in session.usage.model_usage if u.type == "llm_usage"]
    return {f: sum(getattr(u, f, 0) for u in usage) for f in USAGE_FIELDS}


def _heard_after(heard: dict) -> dict:
    """Seconds from the end of the caller's voice to this utterance's first audible audio. Unlike
    the SDK's e2e_latency it exists for every utterance, including tool turns (D-041)."""
    end, start = heard["user_end"], heard["agent_start"]
    if end is None or start is None or start < end:
        return {}
    return {"heard_after": round(start - end, 3)}


def _after(end: float | None, marks: list[float]) -> list[float]:
    """Each mark as seconds after the caller stopped speaking. Negative: it began before that
    (a preemptive request). Wall clock throughout: the SDK stamps all of these with time.time()."""
    return [] if end is None else [round(t - end, 3) for t in marks]


def _since_first(said: dict, heard: dict) -> dict:
    """The caller's whole wait, from the end of their FIRST stretch of speech, and how many
    stretches they gave. Only when the caller spoke since the previous reply."""
    first, start = said["first_end"], heard["agent_start"]
    if first is None or start is None or start < first:
        return {}
    return {"heard_after_first": round(start - first, 3), "user_segments": said["segments"]}


def attach_metrics_logger(
    session: AgentSession, path: Path = LOG_PATH, tags: dict | None = None
) -> None:
    """One JSON line per turn: user-side fields are held until the agent's reply arrives.

    Per-turn tokens are the difference between two running totals, so a turn that needed a tool
    lookup (two LLM requests) counts both. That sum is what Groq's tokens-per-minute cap sees.
    A request cancelled mid-stream never receives its usage chunk, so its tokens are missing from
    the totals: llm_cancelled counts those requests so the gap is at least visible.
    """
    pending: dict = {}
    seen = dict.fromkeys(USAGE_FIELDS, 0)  # totals at the previous reply
    turn = {"tools": 0, "requests": 0, "cancelled": 0}  # counts since the previous reply
    models: list[str] = []  # which LLMs served this turn: shows a Groq -> Gemma fallback (D-037)
    heard = {"user_end": None, "agent_start": None}  # wall-clock seconds (D-041)
    # D-078: only the first utterance after the caller spoke is their wait (the E2E definition).
    # A later one (the answer after a filler, or speech then a tool) also includes the earlier
    # utterance's playout, so it is flagged follow_up and kept out of the E2E percentiles.
    replied = {"since_caller": False}
    # D-054: a caller who pauses mid-request speaks in several stretches; heard_after starts at
    # the LAST one and hid a 10 s wait. first_end starts at the first stretch since the last reply.
    said = {"first_end": None, "segments": 0}
    # D-052: where a tool turn's time goes. Kept for the whole caller turn (not reset per reply),
    # so the read-back's row shows every stage: tool call written -> tools done -> first audio.
    stages: dict[str, list[float]] = {"llm_end": [], "tools_end": [], "tool_s": []}
    # D-082: the timing of a reply the caller is talking over, kept until its row is written (the
    # SDK adds the item only once the reply stops). Without it every interrupted reply had none.
    talked_over: dict = {}
    speaking = {"agent": False}
    path.parent.mkdir(parents=True, exist_ok=True)

    def _timing() -> dict:
        """When this utterance was heard, and the stages before it."""
        return {
            **_heard_after(heard),
            **_since_first(said, heard),
            "llm_done_after": _after(heard["user_end"], stages["llm_end"]),
            "tools_done_after": _after(heard["user_end"], stages["tools_end"]),
            "tool_s": list(stages["tool_s"]),
            "follow_up": replied["since_caller"],
        }

    @session.on("user_state_changed")
    def _on_user_state(ev) -> None:
        if ev.new_state == "speaking":
            if speaking["agent"] and not talked_over:
                talked_over.update(_timing())
                said.update(first_end=None, segments=0)  # what follows is a new caller turn
            heard.update(user_end=None, agent_start=None)  # a new user turn: forget the last one
            replied["since_caller"] = False
            said["segments"] += 1
            for marks in stages.values():
                marks.clear()
        elif ev.old_state == "speaking" and ev.new_state == "listening":
            heard["user_end"] = ev.speech_timestamp or ev.created_at  # when the voice stopped
            if said["first_end"] is None:
                said["first_end"] = heard["user_end"]
        elif ev.new_state == "away":
            heard["user_end"] = None  # "are you still there?" is not an answer to anything said
            said.update(first_end=None, segments=0)

    @session.on("agent_state_changed")
    def _on_agent_state(ev) -> None:
        speaking["agent"] = ev.new_state == "speaking"
        if ev.new_state == "speaking":
            talked_over.clear()  # a new utterance: the old one's timing is not its own
            heard["agent_start"] = ev.created_at  # the first audible audio of this utterance

    @session.on("function_tools_executed")
    def _on_tools(ev) -> None:
        turn["tools"] += len(ev.function_calls)  # a count only: never names or arguments (PII)
        stages["tools_end"].append(ev.created_at)
        # D-058: each tool's own run time, call written -> result made (outputs pair with calls by
        # index). Tells a slow database apart from speech that the tool's reply had to wait behind
        outs = getattr(ev, "function_call_outputs", None) or []
        stages["tool_s"] += [round(o.created_at - c.created_at, 3)
                             for c, o in zip(ev.function_calls, outs, strict=False)]

    def _on_llm_metrics(m) -> None:  # per-plugin event; only the session-level one is deprecated
        if isinstance(m, LLMMetrics):
            turn["requests"] += 1
            turn["cancelled"] += bool(m.cancelled)
            if not m.cancelled:
                stages["llm_end"].append(m.timestamp)  # stamped when the request finished
            name = m.metadata.model_name if m.metadata else None
            if name and name not in models:
                models.append(name)

    if (model := getattr(session, "llm", None)) is not None and hasattr(model, "on"):
        model.on("metrics_collected", _on_llm_metrics)

    @session.on("conversation_item_added")
    def _on_item(ev: ConversationItemAddedEvent) -> None:
        item = ev.item
        if not isinstance(item, ChatMessage):
            return
        if item.role == "user":
            pending.update(pick(item.metrics, USER_FIELDS))
        elif item.role == "assistant":
            totals = llm_totals(session)
            record = {
                "ts": round(time.time(), 3),
                **pending,
                **pick(item.metrics, AGENT_FIELDS),
                **(talked_over or _timing()),
                **{name: totals[f] - seen[f] for f, name in USAGE_FIELDS.items()},
                "llm_requests": turn["requests"],
                "llm_cancelled": turn["cancelled"],
                "llm_models": list(models),
                "tool_calls": turn["tools"],
                "reply_chars": len(item.text_content or ""),  # a length only, never the words
                "interrupted": bool(item.interrupted),  # True: the caller heard only part of it
                **(tags or {}),  # fixed per call, e.g. which STT path (D-049): never caller data
            }
            seen.update(totals)
            if not talked_over:  # else the caller has already spoken again: that wait is open
                replied["since_caller"] = True
                said.update(first_end=None, segments=0)  # this answered everything said so far
            talked_over.clear()
            speaking["agent"] = False  # this utterance is on record; later speech is a new turn
            turn.update(tools=0, requests=0, cancelled=0)
            models.clear()
            pending.clear()
            line = json.dumps(record)
            with path.open("a", encoding="utf-8") as f:  # tiny append; a crash loses <=1 line
                f.write(line + "\n")
            if os.environ.get("METRICS_STDOUT") == "1":  # D-056: a container's file is out of
                logger.info("turn_metrics %s", line)  # reach; `lk agent logs` reads stdout
