import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))

from latency_report import is_follow_up, parse_since, pct, pooled_report, report, split_calls  # noqa: E402

GEMMA, GROQ = "google/gemma-4-31b-it", "openai/gpt-oss-120b"


def row(ts, heard, tools=0, models=(GEMMA,)):
    return {"ts": ts, "end_of_turn_delay": 0.3, "heard_after": heard, "tool_calls": tools,
            "llm_models": list(models),
            "interrupted": False, "llm_input_tokens": 10, "llm_output_tokens": 2}  # fmt: skip


def test_p95_of_100_turns_is_the_sixth_largest():
    assert pct([float(i) for i in range(1, 101)], 0.95) == 95.0


def test_pooled_report_splits_plain_and_tool_turns_and_counts_fallback():
    fallback = row(500, 3.0, tools=1, models=(GROQ,))
    rows = [row(0, 1.0), row(10, 1.2), row(20, 2.5, tools=1), fallback]
    out = pooled_report(rows)
    assert "2 calls, 4 turns" in out  # a gap over 3 minutes starts a new call
    assert "### caller turns (4)" in out
    assert "### plain turns (2)" in out and "### tool turns (2)" in out
    assert f"'{GEMMA}': 3" in out and f"'{GROQ}': 1" in out


def test_pooled_report_handles_an_empty_group():
    assert "### tool turns (0)" in pooled_report([row(0, 1.0)])


def test_per_call_report_still_works():
    assert "| heard_after | 2 |" in report(split_calls([row(0, 1.0), row(5, 2.0)])[0])


def test_since_is_local_time_like_the_rows():
    from datetime import datetime

    assert parse_since("2026-12-18 02:37") == datetime(2026, 12, 18, 2, 37).timestamp()


def test_follow_ups_are_left_out_of_the_e2e_percentiles():
    rows = [row(0, 1.0), {**row(5, 5.5, tools=1), "follow_up": True}]
    out = pooled_report(rows)
    assert "### caller turns (1)" in out and "### follow-up utterances (not in E2E) (1)" in out


def test_rows_from_before_the_flag_are_judged_by_their_caller_timing():
    assert not is_follow_up({"end_of_turn_delay": 0.3, "heard_after": 0.9})
    assert is_follow_up({"heard_after": 5.49, "tool_calls": 1})  # the 17:01 row
    assert not is_follow_up({"follow_up": False})
