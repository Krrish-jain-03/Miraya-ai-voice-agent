import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from livekit.agents.llm import ChatMessage  # noqa: E402

from metrics_logger import attach_metrics_logger, pick  # noqa: E402


class FakeSession:
    """Captures handlers registered via @session.on(...) and fakes the SDK's running token total."""

    def __init__(self):
        self.handlers = {}
        self.llm_in = self.llm_out = 0  # running totals, like AgentSession.usage

    def on(self, name):
        def register(fn):
            self.handlers[name] = fn
            return fn

        return register

    @property
    def usage(self):
        llm = SimpleNamespace(type="llm_usage", input_tokens=self.llm_in,
                              output_tokens=self.llm_out)  # fmt: skip
        stt = SimpleNamespace(type="stt_usage", input_tokens=999, output_tokens=999)  # ignored
        return SimpleNamespace(model_usage=[llm, stt])


def fire(session, role, text, metrics):
    msg = ChatMessage(role=role, content=[text], metrics=metrics)
    session.handlers["conversation_item_added"](SimpleNamespace(item=msg))


def fire_tools(session, *calls):
    session.handlers["function_tools_executed"](SimpleNamespace(function_calls=list(calls)))


def test_one_line_per_turn_numbers_only(tmp_path):
    log = tmp_path / "metrics.jsonl"
    s = FakeSession()
    attach_metrics_logger(s, log)
    user_m = {"transcription_delay": 0.1234, "end_of_turn_delay": 0.4}
    agent_m = {"llm_node_ttft": 0.3, "tts_node_ttfb": 0.15, "e2e_latency": 0.9}
    fire(s, "user", "my phone is 9876543210", user_m)
    fire(s, "assistant", "secret reply", agent_m)

    raw = log.read_text()
    assert "9876543210" not in raw and "secret" not in raw  # privacy rule #8
    rec = json.loads(raw.strip())
    assert rec["transcription_delay"] == 0.123 and rec["e2e_latency"] == 0.9
    assert set(rec) == {"ts", "transcription_delay", "end_of_turn_delay", "llm_node_ttft",
                        "tts_node_ttfb", "e2e_latency", "llm_input_tokens", "llm_output_tokens",
                        "tool_calls", "reply_chars", "interrupted"}  # fmt: skip


def test_pending_cleared_between_turns(tmp_path):
    log = tmp_path / "m.jsonl"
    s = FakeSession()
    attach_metrics_logger(s, log)
    fire(s, "user", "a", {"end_of_turn_delay": 0.5})
    fire(s, "assistant", "b", {"e2e_latency": 1.0})
    fire(s, "assistant", "c", {"e2e_latency": 2.0})  # greeting-style turn, no user half
    lines = [json.loads(x) for x in log.read_text().splitlines()]
    assert "end_of_turn_delay" in lines[0] and "end_of_turn_delay" not in lines[1]


def test_pick_ignores_missing_and_non_numeric():
    assert pick({"e2e_latency": "x", "llm_node_ttft": None}, ("e2e_latency", "llm_node_ttft")) == {}


def test_tokens_are_per_turn_deltas_and_tool_calls_are_counted_then_reset(tmp_path):
    log = tmp_path / "m.jsonl"
    s = FakeSession()
    attach_metrics_logger(s, log)
    s.llm_in, s.llm_out = 1800, 40  # turn 1: one request
    fire(s, "assistant", "hello", {"e2e_latency": 1.0})
    fire(s, "user", "book it", {})
    fire_tools(s, SimpleNamespace(name="prepare_booking", arguments='{"phone": "9876543210"}'))
    s.llm_in, s.llm_out = 1800 + 2100 + 2300, 40 + 60 + 30  # turn 2: tool request + final reply
    fire(s, "assistant", "ok", {"e2e_latency": 2.0})
    fire(s, "assistant", "again", {"e2e_latency": 2.5})  # next turn: nothing new

    raw = log.read_text()
    one, two, three = (json.loads(x) for x in raw.splitlines())
    assert (one["llm_input_tokens"], one["llm_output_tokens"], one["tool_calls"]) == (1800, 40, 0)
    assert (two["llm_input_tokens"], two["llm_output_tokens"], two["tool_calls"]) == (4400, 90, 1)
    assert (three["llm_input_tokens"], three["tool_calls"]) == (0, 0)  # deltas, not running totals
    assert "prepare_booking" not in raw and "9876543210" not in raw  # no names, no arguments
