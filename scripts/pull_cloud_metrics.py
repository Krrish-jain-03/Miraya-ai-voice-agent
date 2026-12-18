"""Turn rows from a deployed agent's logs into logs/metrics_cloud.jsonl (D-056).

In LiveKit Cloud the agent's metrics file lives inside the container; with METRICS_STDOUT=1 each
row is also logged as `turn_metrics {json}`. Pipe the logs in:

    lk agent logs | uv run python scripts/pull_cloud_metrics.py

`lk agent logs` is a live tail and never ends: wait until the saved count stops growing (about
10-20 s), then press Ctrl+C. Each row is written the moment it is read, so nothing is lost.

Rows already in the file (same ts) are skipped, so pulling twice never double-counts a call.
Only the JSON after the marker is kept: numbers, no caller words (the logger never writes any).
"""

import json
import sys
from pathlib import Path

MARKER = "turn_metrics "
OUT = Path("logs/metrics_cloud.jsonl")


def rows_in(lines) -> list[dict]:
    """Every metrics row found in log lines, in order. Lines without a valid row are skipped."""
    found = []
    for line in lines:
        try:  # LiveKit Cloud logs each record as JSON: the row is escaped inside "message"
            line = json.loads(line).get("message", "")
        except (json.JSONDecodeError, AttributeError):
            pass  # a plain-text log line: search it as it is
        at = line.find(MARKER + "{")
        if at < 0:
            continue
        text = line[at + len(MARKER):]
        try:  # the JSON object may be followed by logger extras: decode the first object only
            row, _ = json.JSONDecoder().raw_decode(text)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and "ts" in row:
            found.append(row)
    return found


def append_new(rows: list[dict], out: Path = OUT) -> int:
    """Append rows whose ts is not in the file yet. Returns how many were added."""
    seen = set()
    if out.exists():
        seen = {json.loads(x)["ts"] for x in out.read_text(encoding="utf-8").splitlines() if x}
    new = [r for r in rows if r["ts"] not in seen]
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("a", encoding="utf-8") as f:
        f.writelines(json.dumps(r) + "\n" for r in new)
    return len(new)


def save_stream(lines, out: Path = OUT) -> int:
    """Save each row as soon as its line arrives: `lk agent logs` never ends, so Ctrl+C is the
    normal way out, and nothing read before it may be lost. Returns how many rows were added."""
    added = 0
    for line in lines:
        added += append_new(rows_in([line]), out)
    return added


if __name__ == "__main__":
    print("Reading logs; when the count stops growing, press Ctrl+C.", file=sys.stderr)
    added = 0
    try:
        for line in sys.stdin:
            n = save_stream([line])
            if n:
                added += n
                print(f"{added} new row(s) saved -> {OUT}", file=sys.stderr)
    except KeyboardInterrupt:
        pass
    print(f"done: {added} new row(s) -> {OUT}", file=sys.stderr)
