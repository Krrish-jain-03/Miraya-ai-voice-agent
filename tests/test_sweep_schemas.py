"""The schema sweeper must only ever touch the throwaway schemas our runners create."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from sweep_schemas import throwaway_only  # noqa: E402


def test_only_eval_and_sim_hex_schemas_are_selected():
    names = ["public", "eval_ab12", "sim_00ff", "evaluation_1", "sim_xyz", "eval_", "pg_catalog",
             "test_ab12", "sim_ab12; DROP SCHEMA public"]
    assert throwaway_only(names) == ["eval_ab12", "sim_00ff"]
