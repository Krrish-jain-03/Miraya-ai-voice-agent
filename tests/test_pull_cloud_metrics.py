import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))

from pull_cloud_metrics import append_new, rows_in, save_stream  # noqa: E402

ROW = {"ts": 1.5, "heard_after": 1.9, "stt_path": "inference"}
LOGS = [
    "2026-12-07T10:00:00Z INFO livekit.agents connected",
    f'2026-12-07T10:00:01Z INFO turn_metrics turn_metrics {json.dumps(ROW)} {{"pid": 7}}',
    "2026-12-07T10:00:02Z INFO turn_metrics turn_metrics {broken",
    'INFO receptionist turn_metrics {"no_ts": 1}',
]


def test_only_valid_rows_are_taken_even_with_logger_extras_after_them():
    assert rows_in(LOGS) == [ROW]


def test_pulling_the_same_logs_twice_never_double_counts(tmp_path):
    out = tmp_path / "m.jsonl"
    assert append_new(rows_in(LOGS), out) == 1
    assert append_new(rows_in(LOGS), out) == 0
    assert [json.loads(x) for x in out.read_text().splitlines()] == [ROW]


def test_rows_inside_cloud_json_log_records_are_found():
    record = json.dumps({"message": f"turn_metrics {json.dumps(ROW)}", "level": "INFO"})
    assert rows_in([record, '{"message": "starting worker"}', "[1, 2]"]) == [ROW]


def test_rows_are_saved_before_the_stream_ends(tmp_path):
    out = tmp_path / "m.jsonl"

    def endless_tail():  # like `lk agent logs`: rows arrive, then the stream is cut by Ctrl+C
        yield LOGS[1]
        assert out.read_text(encoding="utf-8").count("\n") == 1  # already on disk
        raise KeyboardInterrupt

    try:
        save_stream(endless_tail(), out)
    except KeyboardInterrupt:
        pass
    assert [json.loads(x) for x in out.read_text(encoding="utf-8").splitlines()] == [ROW]
