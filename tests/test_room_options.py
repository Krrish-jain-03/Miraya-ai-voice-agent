"""D-075: noise suppression is on by default, can be switched off, and a typo stops the agent."""

import pytest
from livekit.agents import NOT_GIVEN

from agent import make_room_options


def test_noise_suppression_is_on_by_default(monkeypatch):
    monkeypatch.delenv("NOISE_CANCELLATION", raising=False)
    monkeypatch.setenv("LIVEKIT_URL", "wss://x.livekit.cloud")
    monkeypatch.setenv("LIVEKIT_API_KEY", "key")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "secret" * 6)
    assert make_room_options().audio_input.noise_cancellation is not None


def test_it_can_be_switched_off_for_an_ab_or_console_run(monkeypatch):
    monkeypatch.setenv("NOISE_CANCELLATION", "off")
    assert make_room_options().audio_input is NOT_GIVEN  # the SDK's own defaults


def test_a_typo_stops_the_agent_instead_of_silently_comparing_the_same_thing(monkeypatch):
    monkeypatch.setenv("NOISE_CANCELLATION", "of")
    with pytest.raises(ValueError, match="NOISE_CANCELLATION"):
        make_room_options()


def test_three_early_drafts_per_turn():
    """D-078: one draft left 22 of 68 plain turns waiting for a redo after the turn ended."""
    from agent import PREEMPTIVE_DRAFTS

    assert PREEMPTIVE_DRAFTS == 3


def test_the_early_draft_is_voiced_too():
    """D-079: TTS first byte (0.3-0.6 s) overlaps the end-of-turn wait on kept drafts."""
    from agent import PREEMPTIVE_TTS

    assert PREEMPTIVE_TTS is True
