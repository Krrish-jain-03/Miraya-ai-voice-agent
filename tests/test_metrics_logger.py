import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from livekit import rtc  # noqa: E402
from livekit.agents.llm import ChatMessage  # noqa: E402
from livekit.agents.metrics import LLMMetrics  # noqa: E402
from livekit.agents.metrics.base import Metadata  # noqa: E402

from metrics_logger import attach_metrics_logger, pick  # noqa: E402


class FakeSession:
    """Captures handlers registered via @session.on(...) and fakes the SDK's running token total."""

    def __init__(self):
        self.handlers = {}
        self.llm_in = self.llm_out = 0  # running totals, like AgentSession.usage
        self.llm_cached = self.llm_reasoning = 0
        self.llm = rtc.EventEmitter()  # the LLM plugin emits per-request metrics_collected

    def on(self, name):
        def register(fn):
            self.handlers[name] = fn
            return fn

        return register

    @property
    def usage(self):
        llm = SimpleNamespace(type="llm_usage", input_tokens=self.llm_in,
                              output_tokens=self.llm_out, input_cached_tokens=self.llm_cached,
                              output_reasoning_tokens=self.llm_reasoning)  # fmt: skip
        stt = SimpleNamespace(type="stt_usage", input_tokens=999, output_tokens=999)  # ignored
        return SimpleNamespace(model_usage=[llm, stt])


def fire(session, role, text, metrics):
    msg = ChatMessage(role=role, content=[text], metrics=metrics)
    session.handlers["conversation_item_added"](SimpleNamespace(item=msg))


def fire_tools(session, *calls, at=0.0):
    ev = SimpleNamespace(function_calls=list(calls), created_at=at)
    session.handlers["function_tools_executed"](ev)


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
                        "llm_cached_tokens", "llm_reasoning_tokens", "llm_requests",
                        "llm_cancelled", "llm_models", "tool_calls", "reply_chars",
                        "interrupted", "llm_done_after", "tools_done_after", "tool_s",
                        "follow_up"}  # fmt: skip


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


def llm_request(session, cancelled=False, model="openai/gpt-oss-120b", ended=0.0):
    m = LLMMetrics(label="groq", request_id="r", timestamp=ended, duration=0.1, ttft=0.1,
                   cancelled=cancelled, completion_tokens=0, prompt_tokens=0,
                   prompt_cached_tokens=0, total_tokens=0, tokens_per_second=0.0,
                   metadata=Metadata(model_name=model, model_provider="x"))  # fmt: skip
    session.llm.emit("metrics_collected", m)


def test_cached_reasoning_requests_and_cancelled_are_logged_per_turn(tmp_path):
    log = tmp_path / "m.jsonl"
    s = FakeSession()
    attach_metrics_logger(s, log)
    llm_request(s, cancelled=True)  # a request aborted mid-stream: no usage, but it is counted
    llm_request(s)
    s.llm_in, s.llm_cached, s.llm_out, s.llm_reasoning = 2000, 1500, 120, 100
    fire(s, "assistant", "hello", {})
    llm_request(s)
    s.llm_in, s.llm_cached, s.llm_out, s.llm_reasoning = 4100, 3500, 150, 120
    fire(s, "assistant", "again", {})

    one, two = (json.loads(x) for x in log.read_text().splitlines())
    assert (one["llm_requests"], one["llm_cancelled"]) == (2, 1)
    assert (one["llm_cached_tokens"], one["llm_reasoning_tokens"]) == (1500, 100)
    assert (two["llm_requests"], two["llm_cancelled"]) == (1, 0)  # counts reset each turn
    assert (two["llm_input_tokens"], two["llm_cached_tokens"]) == (2100, 2000)
    assert two["llm_reasoning_tokens"] == 20


def test_the_models_that_served_each_turn_are_logged_so_a_fallback_is_visible(tmp_path):
    log = tmp_path / "m.jsonl"
    s = FakeSession()
    attach_metrics_logger(s, log)
    llm_request(s)
    fire(s, "assistant", "on groq", {})
    llm_request(s, cancelled=True)  # Groq failed before replying
    llm_request(s, model="google/gemma-4-31b-it")
    llm_request(s, model="google/gemma-4-31b-it")  # a tool step: listed once
    fire(s, "assistant", "on gemma", {})

    one, two = (json.loads(x) for x in log.read_text().splitlines())
    assert one["llm_models"] == ["openai/gpt-oss-120b"]
    assert two["llm_models"] == ["openai/gpt-oss-120b", "google/gemma-4-31b-it"]


def test_heard_after_covers_tool_turns_the_sdk_e2e_misses(tmp_path):
    """D-041: the caller's wait for each utterance, from the end of their voice to first audio."""
    log = tmp_path / "metrics.jsonl"
    s = FakeSession()
    attach_metrics_logger(s, log)
    st = SimpleNamespace
    s.handlers["user_state_changed"](st(old_state="listening", new_state="speaking",
                                        speech_timestamp=None, created_at=100.0))
    s.handlers["user_state_changed"](st(old_state="speaking", new_state="listening",
                                        speech_timestamp=103.0, created_at=103.6))  # backdated end
    fire(s, "user", "cancel it", {})
    s.handlers["agent_state_changed"](st(new_state="speaking", created_at=104.0))  # the filler
    fire(s, "assistant", "One moment", {})
    s.handlers["agent_state_changed"](st(new_state="speaking", created_at=105.5))  # the answer
    fire(s, "assistant", "Cancelled", {})
    first, second = (json.loads(x) for x in log.read_text().splitlines())
    assert first["heard_after"] == 1.0 and second["heard_after"] == 2.5
    assert not first["follow_up"] and second["follow_up"]  # D-078: only the filler is the wait
    assert "e2e_latency" not in first and "e2e_latency" not in second  # the SDK left it out


def test_no_heard_after_without_a_user_turn(tmp_path):
    log = tmp_path / "metrics.jsonl"
    s = FakeSession()
    attach_metrics_logger(s, log)
    s.handlers["agent_state_changed"](SimpleNamespace(new_state="speaking", created_at=5.0))
    fire(s, "assistant", "Hello, this is the clinic", {})  # the greeting: nobody spoke first
    assert "heard_after" not in json.loads(log.read_text())


def test_the_silence_prompt_is_not_a_wait_for_the_caller(tmp_path):
    """Call 6 logged 20 s and 22.7 s 'waits' for the still-there prompt; nobody was waiting."""
    log = tmp_path / "metrics.jsonl"
    s = FakeSession()
    attach_metrics_logger(s, log)
    st = SimpleNamespace
    s.handlers["user_state_changed"](st(old_state="speaking", new_state="listening",
                                        speech_timestamp=10.0, created_at=10.5))  # fmt: skip
    s.handlers["user_state_changed"](st(old_state="listening", new_state="away",
                                        speech_timestamp=None, created_at=30.0))  # fmt: skip
    s.handlers["agent_state_changed"](st(new_state="speaking", created_at=30.2))
    fire(s, "assistant", "Are you still there?", {})
    assert "heard_after" not in json.loads(log.read_text())


def test_fixed_tags_mark_every_row_so_an_ab_test_splits_by_field(tmp_path):
    """D-049: each row says which STT path served the call."""
    log = tmp_path / "m.jsonl"
    s = FakeSession()
    attach_metrics_logger(s, log, tags={"stt_path": "inference"})
    fire(s, "user", "a", {"transcription_delay": 0.4})
    fire(s, "assistant", "b", {"e2e_latency": 1.0})
    fire(s, "assistant", "c", {"e2e_latency": 2.0})
    lines = [json.loads(x) for x in log.read_text().splitlines()]
    assert [r["stt_path"] for r in lines] == ["inference", "inference"]


def test_a_tool_turn_is_split_into_stages_on_the_read_back_row(tmp_path):
    """D-052: tool call written -> tools done -> read-back audio, all from the caller's end."""
    log = tmp_path / "m.jsonl"
    s = FakeSession()
    attach_metrics_logger(s, log)
    st = SimpleNamespace
    s.handlers["user_state_changed"](st(old_state="listening", new_state="speaking",
                                        speech_timestamp=None, created_at=99.0))
    llm_request(s, ended=99.8)  # a preemptive request that finished before the caller did
    s.handlers["user_state_changed"](st(old_state="speaking", new_state="listening",
                                        speech_timestamp=100.0, created_at=100.2))
    fire(s, "user", "book it", {})
    llm_request(s, ended=101.4)  # the tool call is written
    llm_request(s, cancelled=True, ended=101.5)  # discarded: no stage
    s.handlers["agent_state_changed"](st(new_state="speaking", created_at=101.9))
    fire(s, "assistant", "One moment", {})  # the filler
    fire_tools(s, "prepare_booking", at=102.6)
    s.handlers["agent_state_changed"](st(new_state="speaking", created_at=103.1))
    fire(s, "assistant", "To confirm: ...", {})  # the read-back

    filler, readback = (json.loads(x) for x in log.read_text().splitlines())
    assert filler["llm_done_after"] == [-0.2, 1.4] and filler["tools_done_after"] == []
    assert readback["llm_done_after"] == [-0.2, 1.4]  # kept for the whole caller turn
    assert readback["tools_done_after"] == [2.6] and readback["heard_after"] == 3.1
    s.handlers["user_state_changed"](st(old_state="listening", new_state="speaking",
                                        speech_timestamp=None, created_at=110.0))
    fire(s, "assistant", "next", {})
    assert json.loads(log.read_text().splitlines()[-1])["tools_done_after"] == []  # reset


def test_a_wait_across_several_stretches_of_speech_is_counted_from_the_first(tmp_path):
    """Call 2026-12-06: the caller paused mid-request; heard_after (from the last stretch) said
    2.5 s while the caller waited about 10 s (D-054)."""
    log = tmp_path / "m.jsonl"
    s = FakeSession()
    attach_metrics_logger(s, log)
    st = SimpleNamespace
    state = s.handlers["user_state_changed"]
    state(st(old_state="listening", new_state="speaking", speech_timestamp=None, created_at=99.0))
    state(st(old_state="speaking", new_state="listening", speech_timestamp=100.0, created_at=100.1))
    state(st(old_state="listening", new_state="speaking", speech_timestamp=None, created_at=107.0))
    state(st(old_state="speaking", new_state="listening", speech_timestamp=108.0, created_at=108.1))
    fire(s, "user", "itchiness ... hello?", {})
    s.handlers["agent_state_changed"](st(new_state="speaking", created_at=110.5))
    fire(s, "assistant", "Skin or scalp?", {})
    fire(s, "assistant", "Are you still there?", {})  # nobody spoke since the reply
    one, two = (json.loads(x) for x in log.read_text().splitlines())
    assert one["heard_after"] == 2.5 and one["heard_after_first"] == 10.5
    assert one["user_segments"] == 2
    assert "heard_after_first" not in two


def test_metrics_also_go_to_stdout_in_a_container_and_only_numbers(tmp_path, monkeypatch, caplog):
    """D-056: in LiveKit Cloud the file is out of reach; `lk agent logs` reads stdout."""
    monkeypatch.setenv("METRICS_STDOUT", "1")
    log = tmp_path / "m.jsonl"
    s = FakeSession()
    attach_metrics_logger(s, log)
    with caplog.at_level("INFO", logger="turn_metrics"):
        fire(s, "user", "my number is 9876543210", {"end_of_turn_delay": 0.5})
        fire(s, "assistant", "secret reply", {"e2e_latency": 1.0})
    (msg,) = [r.getMessage() for r in caplog.records if r.name == "turn_metrics"]
    assert msg.startswith("turn_metrics {") and "9876543210" not in msg and "secret" not in msg


def test_no_stdout_metrics_locally_unless_asked(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("METRICS_STDOUT", raising=False)
    s = FakeSession()
    attach_metrics_logger(s, tmp_path / "m.jsonl")
    with caplog.at_level("INFO", logger="turn_metrics"):
        fire(s, "assistant", "hello", {"e2e_latency": 1.0})
    assert not [r for r in caplog.records if r.name == "turn_metrics"]


def test_each_tools_own_run_time_is_kept_without_its_name_or_arguments(tmp_path):
    """D-058, cloud call 1: about 6 s of silence after a sentence. A slow database, or a reply
    queued behind speech? The tool's own run time tells them apart."""
    log = tmp_path / "m.jsonl"
    s = FakeSession()
    attach_metrics_logger(s, log)
    st = SimpleNamespace
    call = st(created_at=100.0, name="confirm_pending", arguments='{"phone": "9876543210"}')
    out = st(created_at=111.8, output="Cancelled. Code MRC123")
    s.handlers["function_tools_executed"](
        st(function_calls=[call], function_call_outputs=[out], created_at=112.0))
    fire(s, "assistant", "done", {})
    raw = log.read_text()
    assert json.loads(raw)["tool_s"] == [11.8]
    assert "9876543210" not in raw and "confirm_pending" not in raw and "MRC" not in raw
    s.handlers["user_state_changed"](st(old_state="listening", new_state="speaking",
                                        speech_timestamp=None, created_at=120.0))
    fire(s, "assistant", "next", {})
    assert json.loads(log.read_text().splitlines()[-1])["tool_s"] == []  # a new caller turn


def test_speech_then_a_tool_in_one_reply_is_a_follow_up_until_the_caller_speaks(tmp_path):
    """D-078, cloud 2026-12-18: the model spoke, then called a tool; the second utterance's 5.49 s
    included the first one's playout and was counted as a caller wait."""
    log = tmp_path / "m.jsonl"
    s = FakeSession()
    attach_metrics_logger(s, log)
    st = SimpleNamespace

    def caller_turn(start, end):
        s.handlers["user_state_changed"](st(old_state="listening", new_state="speaking",
                                            speech_timestamp=None, created_at=start))
        s.handlers["user_state_changed"](st(old_state="speaking", new_state="listening",
                                            speech_timestamp=end, created_at=end))
        fire(s, "user", "x", {"end_of_turn_delay": 0.3})

    caller_turn(10.0, 12.0)
    s.handlers["agent_state_changed"](st(new_state="speaking", created_at=12.7))
    fire(s, "assistant", "Sure, let me check.", {})
    fire_tools(s, "check_availability", at=15.4)
    s.handlers["agent_state_changed"](st(new_state="speaking", created_at=17.5))
    fire(s, "assistant", "Thursday at ten is free.", {})
    caller_turn(20.0, 21.0)
    s.handlers["agent_state_changed"](st(new_state="speaking", created_at=21.8))
    fire(s, "assistant", "Booked.", {})
    rows = [json.loads(x) for x in log.read_text().splitlines()]
    assert [r["follow_up"] for r in rows] == [False, True, False]
    assert [r["heard_after"] for r in rows] == [0.7, 5.5, 0.8]  # kept: D-041's per-utterance view


def test_a_reply_the_caller_talks_over_keeps_its_timing_and_the_next_one_is_a_real_wait(tmp_path):
    """D-082: 16 of 66 caller turns had no heard_after (12-19 calls), because the caller's new
    speech wiped it first; the reply after an interruption was then filed as a follow-up."""
    log = tmp_path / "metrics.jsonl"
    s = FakeSession()
    attach_metrics_logger(s, log)

    def user(new, at):
        old = "listening" if new == "speaking" else "speaking"
        s.handlers["user_state_changed"](
            SimpleNamespace(old_state=old, new_state=new, created_at=at, speech_timestamp=None)
        )

    def agent(new, at):
        s.handlers["agent_state_changed"](SimpleNamespace(new_state=new, created_at=at))

    user("speaking", 1.0), user("listening", 10.0), agent("speaking", 11.5)
    user("speaking", 14.0)  # the caller cuts in on the read-back
    fire(s, "assistant", "to confirm", {})
    agent("listening", 14.8)
    user("listening", 16.0), agent("speaking", 16.9)
    fire(s, "assistant", "corrected read-back", {})
    agent("listening", 25.0)
    user("speaking", 26.0), user("listening", 27.0), agent("speaking", 27.5)
    fire(s, "assistant", "booked", {})

    rows = [json.loads(x) for x in log.read_text().splitlines()]
    assert [r["heard_after"] for r in rows] == [1.5, 0.9, 0.5]
    assert [r["heard_after_first"] for r in rows] == [1.5, 0.9, 0.5]
    assert [r["follow_up"] for r in rows] == [False, False, False]
