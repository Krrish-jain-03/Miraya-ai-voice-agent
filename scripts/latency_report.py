"""Per-call latency summary from logs/metrics.jsonl, as a markdown table (no transcripts, no PII).

Usage: uv run python scripts/latency_report.py [--call N]   (N = index; default: the last call)
       uv run python scripts/latency_report.py --file metrics_cloud.jsonl --all \
           --since "2026-12-18 02:37"
       (--all pools every call: P50/P95 over all, plain and tool turns, and turns per model)
A new call starts after a 3-minute gap in the log.
"""

import argparse
import json
from collections import Counter
from datetime import datetime
from pathlib import Path

STAGES = [
    "transcription_delay", "end_of_turn_delay", "llm_node_ttft", "tts_node_ttfb", "e2e_latency",
    "heard_after",
]  # fmt: skip
GAP_S = 180
SLOW_END_OF_TURN_S = 2.0  # a turn the endpointing waited this long for: the caller felt unheard


def split_calls(rows: list[dict]) -> list[list[dict]]:
    calls: list[list[dict]] = []
    for r in rows:
        if not calls or r["ts"] - calls[-1][-1]["ts"] > GAP_S:
            calls.append([])
        calls[-1].append(r)
    return calls


def pct(values: list[float], p: float) -> float:
    s = sorted(values)
    return s[round(p * (len(s) - 1))]


def report(call: list[dict]) -> str:
    start = datetime.fromtimestamp(call[0]["ts"]).strftime("%Y-%m-%d %H:%M")
    models = sorted({m for r in call for m in r.get("llm_models", [])})
    lines = [f"call {start}, {len(call)} turns, models: {', '.join(models) or 'none'}", ""]
    lines += stage_table(call)
    eot = [r["end_of_turn_delay"] for r in call if r.get("end_of_turn_delay") is not None]
    slow = sum(x >= SLOW_END_OF_TURN_S for x in eot)
    tin = sum(r["llm_input_tokens"] for r in call)
    lines += ["", f"- turns with end_of_turn_delay >= {SLOW_END_OF_TURN_S}s: {slow} of {len(eot)}"]
    lines += [f"- turns with no e2e (tool-call turns): {sum('e2e_latency' not in r for r in call)}"]
    lines += [f"- interrupted replies: {sum(r['interrupted'] for r in call)}"]
    lines += [f"- LLM tokens in/out: {tin}/{sum(r['llm_output_tokens'] for r in call)}"]
    return "\n".join(lines)


def stage_table(rows: list[dict]) -> list[str]:
    lines = ["| stage | n | P50 | P95 | max |", "|---|---|---|---|---|"]
    for s in STAGES:
        v = [r[s] for r in rows if r.get(s) is not None]
        if v:
            p50, p95 = pct(v, 0.5), pct(v, 0.95)
            lines.append(f"| {s} | {len(v)} | {p50:.2f} | {p95:.2f} | {max(v):.2f} |")
    return lines


def is_follow_up(row: dict) -> bool:
    """A second utterance in one reply (D-078): its heard_after includes the first one's playout.
    Rows logged before the flag existed: a reply with no caller timing of its own."""
    if "follow_up" in row:
        return row["follow_up"]
    return "end_of_turn_delay" not in row and "transcription_delay" not in row


def pooled_report(rows: list[dict]) -> str:
    """Every turn of every call pooled, split into plain turns and tool turns (D-077 check).
    P50/P95 use the first reply to each caller turn; follow-ups are shown on their own."""
    follow = [r for r in rows if is_follow_up(r)]
    first = [r for r in rows if not is_follow_up(r)]
    plain = [r for r in first if not r.get("tool_calls")]
    tool = [r for r in first if r.get("tool_calls")]
    models = Counter(m for r in rows for m in r.get("llm_models", []))
    lines = [f"{len(split_calls(rows))} calls, {len(rows)} turns", ""]
    groups = (("caller turns", first), ("plain turns", plain), ("tool turns", tool),
              ("follow-up utterances (not in E2E)", follow))  # fmt: skip
    for name, group in groups:
        lines += [f"### {name} ({len(group)})", "", *stage_table(group), ""]
    lines += [f"- turns per model: {dict(models) or 'none'} (any second model = fallback)"]
    lines += [f"- turns with no model request: {sum(not r.get('llm_models') for r in rows)}"]
    lines += [f"- interrupted replies: {sum(r.get('interrupted', False) for r in rows)}"]
    return "\n".join(lines)


def parse_since(text: str) -> float:
    """Local time 'YYYY-MM-DD HH:MM' (or ISO) to a unix timestamp, matching the rows' ts."""
    return datetime.fromisoformat(text).timestamp()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--call", type=int, default=-1)
    ap.add_argument("--file", default="metrics.jsonl", help="in logs/: metrics_cloud.jsonl")
    ap.add_argument("--all", action="store_true", help="pool every call instead of one")
    ap.add_argument("--since", type=parse_since, help="keep turns from this local time on")
    a = ap.parse_args()
    path = Path(__file__).resolve().parents[1] / "logs" / a.file
    rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    rows = [r for r in rows if a.since is None or r["ts"] >= a.since]
    if not rows:
        raise SystemExit("no turns in range")
    print(pooled_report(rows) if a.all else report(split_calls(rows)[a.call]))
