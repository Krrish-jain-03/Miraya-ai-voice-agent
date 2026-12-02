"""Per-turn latency logger. Writes numbers only to logs/metrics.jsonl (no transcripts, no PII)."""

import json
import time
from pathlib import Path

from livekit.agents import AgentSession, ConversationItemAddedEvent
from livekit.agents.llm import ChatMessage

LOG_PATH = Path("logs/metrics.jsonl")
USER_FIELDS = ("transcription_delay", "end_of_turn_delay")
AGENT_FIELDS = ("llm_node_ttft", "tts_node_ttfb", "e2e_latency")


def pick(metrics: dict, fields: tuple[str, ...]) -> dict:
    """Keep only whitelisted numeric fields, rounded to ms. A whitelist cannot leak new data."""
    return {k: round(metrics[k], 3) for k in fields if isinstance(metrics.get(k), int | float)}


def llm_totals(session: AgentSession) -> tuple[int, int]:
    """Cumulative LLM (input, output) tokens for this call; the SDK keeps only a running total."""
    usage = [u for u in session.usage.model_usage if u.type == "llm_usage"]
    return sum(u.input_tokens for u in usage), sum(u.output_tokens for u in usage)


def attach_metrics_logger(session: AgentSession, path: Path = LOG_PATH) -> None:
    """One JSON line per turn: user-side fields are held until the agent's reply arrives.

    Per-turn tokens are the difference between two running totals, so a turn that needed a tool
    lookup (two LLM requests) counts both. That sum is what Groq's tokens-per-minute cap sees.
    """
    pending: dict = {}
    seen = {"input": 0, "output": 0, "tools": 0}  # totals at the previous reply; tools this turn
    path.parent.mkdir(parents=True, exist_ok=True)

    @session.on("function_tools_executed")
    def _on_tools(ev) -> None:
        seen["tools"] += len(ev.function_calls)  # a count only: never names or arguments (PII)

    @session.on("conversation_item_added")
    def _on_item(ev: ConversationItemAddedEvent) -> None:
        item = ev.item
        if not isinstance(item, ChatMessage):
            return
        if item.role == "user":
            pending.update(pick(item.metrics, USER_FIELDS))
        elif item.role == "assistant":
            tokens_in, tokens_out = llm_totals(session)
            record = {
                "ts": round(time.time(), 3),
                **pending,
                **pick(item.metrics, AGENT_FIELDS),
                "llm_input_tokens": tokens_in - seen["input"],
                "llm_output_tokens": tokens_out - seen["output"],
                "tool_calls": seen["tools"],
                "reply_chars": len(item.text_content or ""),  # a length only, never the words
                "interrupted": bool(item.interrupted),  # True: the caller heard only part of it
            }
            seen.update(input=tokens_in, output=tokens_out, tools=0)
            pending.clear()
            with path.open("a", encoding="utf-8") as f:  # tiny append; a crash loses <=1 line
                f.write(json.dumps(record) + "\n")
