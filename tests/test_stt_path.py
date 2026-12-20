"""D-049: STT_PATH picks how Nova-3 is reached; both paths keep numerals (phone digits)."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from livekit.agents import inference  # noqa: E402
from livekit.plugins import deepgram  # noqa: E402

from agent import make_stt, make_tts  # noqa: E402


@pytest.fixture(autouse=True)
def keys(monkeypatch):  # constructors check for keys; fake ones never leave this process
    for k in ("DEEPGRAM_API_KEY", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"):
        monkeypatch.setenv(k, "test-not-real")


def test_default_is_livekit_inference(monkeypatch):
    """D-051: Inference won the D-049 A/B (final transcript P50 0.30 s against 0.49 s)."""
    monkeypatch.delenv("STT_PATH", raising=False)
    stt, path = make_stt()
    assert path == "inference" and isinstance(stt._stt_instances[0], inference.STT)


def test_a_refused_speech_to_text_has_a_second_road_with_the_same_settings(monkeypatch):
    """D-089: LiveKit answered 429 (credit used up) and the call was dropped after 2 s."""
    monkeypatch.delenv("STT_PATH", raising=False)
    stt, _ = make_stt()
    backup = stt._stt_instances[1]
    assert isinstance(backup, deepgram.STT) and backup.model == "nova-3"
    assert backup._opts.numerals is True and stt._max_retry_per_stt == 0
    assert stt.capabilities.streaming and stt.capabilities.interim_results  # early drafts need it


def test_the_plugin_stays_available_as_the_fallback(monkeypatch):
    monkeypatch.setenv("STT_PATH", "plugin")
    stt, path = make_stt()
    assert path == "plugin" and isinstance(stt, deepgram.STT)


def test_inference_path_uses_the_same_model_with_numerals(monkeypatch):
    monkeypatch.setenv("STT_PATH", " Inference ")
    stt, path = make_stt()
    main = stt._stt_instances[0]
    assert path == "inference" and isinstance(main, inference.STT)
    assert main.model == "deepgram/nova-3"
    assert main._opts.extra_kwargs.get("numerals") is True


def test_a_typo_fails_at_start_instead_of_silently_using_a_default(monkeypatch):
    monkeypatch.setenv("STT_PATH", "inferance")
    with pytest.raises(ValueError, match="STT_PATH must be one of"):
        make_stt()


@pytest.mark.parametrize("setting, first", [(None, "plugin"), ("inference", "inference")])
def test_the_voice_has_two_roads_and_sounds_the_same_on_both(monkeypatch, setting, first):
    """D-092: our own Deepgram key speaks first, LiveKit is the backup; TTS_PATH swaps them."""
    monkeypatch.delenv("TTS_PATH", raising=False)
    if setting:
        monkeypatch.setenv("TTS_PATH", setting)
    tts, path = make_tts()
    roads = tts._tts_instances
    direct, livekit = roads if first == "plugin" else roads[::-1]
    assert path == first and tts._max_retry_per_tts == 0
    assert isinstance(direct, deepgram.TTS) and direct.model == "aura-2-asteria-en"
    assert isinstance(livekit, inference.TTS)
    assert livekit.model == "deepgram/aura-2" and livekit._opts.voice == "asteria"
    assert direct.sample_rate == livekit.sample_rate


def test_a_tts_path_typo_fails_at_start(monkeypatch):
    monkeypatch.setenv("TTS_PATH", "infer")
    with pytest.raises(ValueError, match="TTS_PATH must be one of"):
        make_tts()


def test_the_vad_is_loaded_once_per_worker_process_not_per_call():
    """D-056: prewarm puts the VAD in proc.userdata; the entrypoint reads it from there."""
    import inspect
    from types import SimpleNamespace

    import agent

    proc = SimpleNamespace(userdata={})
    agent.prewarm(proc)
    assert proc.userdata["vad"] is not None
    assert agent.server.setup_fnc is agent.prewarm
    src = inspect.getsource(agent.entrypoint)
    assert 'ctx.proc.userdata["vad"]' in src and "VAD.load(" not in src


def test_the_vad_ends_speech_after_0_30_s_of_silence_not_the_default_0_55():
    """D-065: cloud calls 2026-12-09 waited 0.58 s at the end of every turn: Silero's default."""
    from types import SimpleNamespace

    import agent

    proc = SimpleNamespace(userdata={})
    agent.prewarm(proc)
    assert proc.userdata["vad"]._opts.min_silence_duration == agent.VAD_SILENCE_S == 0.30
