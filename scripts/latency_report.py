"""Per-call latency summary from logs/metrics.jsonl, as a markdown table (no transcripts, no PII).

Usage: uv run python scripts/latency_report.py [--call N]   (N = index; default: the last call)
A new call starts after a 3-minute gap in the log.
"""

import argparse
import json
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
    lines += ["| stage | n | P50 | P95 | max |", "|---|---|---|---|---|"]
    for s in STAGES:
        v = [r[s] for r in call if r.get(s) is not None]
        if v:
            p50, p95 = pct(v, 0.5), pct(v, 0.95)
            lines.append(f"| {s} | {len(v)} | {p50:.2f} | {p95:.2f} | {max(v):.2f} |")
    eot = [r["end_of_turn_delay"] for r in call if r.get("end_of_turn_delay") is not None]
    slow = sum(x >= SLOW_END_OF_TURN_S for x in eot)
    tin = sum(r["llm_input_tokens"] for r in call)
    lines += ["", f"- turns with end_of_turn_delay >= {SLOW_END_OF_TURN_S}s: {slow} of {len(eot)}"]
    lines += [f"- turns with no e2e (tool-call turns): {sum('e2e_latency' not in r for r in call)}"]
    lines += [f"- interrupted replies: {sum(r['interrupted'] for r in call)}"]
    lines += [f"- LLM tokens in/out: {tin}/{sum(r['llm_output_tokens'] for r in call)}"]
    return "\n".join(lines)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--call", type=int, default=-1)
    path = Path(__file__).resolve().parents[1] / "logs" / "metrics.jsonl"
    rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    print(report(split_calls(rows)[ap.parse_args().call]))
