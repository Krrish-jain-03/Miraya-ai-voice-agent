"""D-049: STT_PATH picks how Nova-3 is reached; both paths keep numerals (phone digits)."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from livekit.agents import inference  # noqa: E402
from livekit.plugins import deepgram  # noqa: E402

from agent import make_stt  # noqa: E402


@pytest.fixture(autouse=True)
def keys(monkeypatch):  # constructors check for keys; fake ones never leave this process
    for k in ("DEEPGRAM_API_KEY", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"):
        monkeypatch.setenv(k, "test-not-real")


def test_default_is_livekit_inference(monkeypatch):
    """D-051: Inference won the D-049 A/B (final transcript P50 0.30 s against 0.49 s)."""
    monkeypatch.delenv("STT_PATH", raising=False)
    stt, path = make_stt()
    assert path == "inference" and isinstance(stt, inference.STT)


def test_the_plugin_stays_available_as_the_fallback(monkeypatch):
    monkeypatch.setenv("STT_PATH", "plugin")
    stt, path = make_stt()
    assert path == "plugin" and isinstance(stt, deepgram.STT)


def test_inference_path_uses_the_same_model_with_numerals(monkeypatch):
    monkeypatch.setenv("STT_PATH", " Inference ")
    stt, path = make_stt()
    assert path == "inference" and isinstance(stt, inference.STT)
    assert stt.model == "deepgram/nova-3"
    assert stt._opts.extra_kwargs.get("numerals") is True


def test_a_typo_fails_at_start_instead_of_silently_using_a_default(monkeypatch):
    monkeypatch.setenv("STT_PATH", "inferance")
    with pytest.raises(ValueError, match="STT_PATH must be one of"):
        make_stt()
