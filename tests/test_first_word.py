"""D-089: a reply starts at its first word, and no word is ever cut."""

import asyncio

import pytest
from livekit import rtc

from tts_pool import skip_lead_in

RATE = 24000
CLICK, QUIET, WORD = [400] * 240, [80] * 240, [5000] * 240  # 10 ms each


def play(*chunks):
    closed = []

    async def voice():
        try:
            for c in chunks:
                yield rtc.AudioFrame(
                    b"".join(s.to_bytes(2, "little", signed=True) for s in c), RATE, 1, len(c)
                )
        finally:
            closed.append(True)

    async def go():
        return [s async for f in skip_lead_in(voice()) for s in f.data]

    out = asyncio.run(go())
    assert closed == [True]  # the voice request is always released
    return out


def test_the_silence_before_the_first_word_is_cut_and_the_word_is_whole():
    out = play(CLICK, *[QUIET] * 30, *[WORD] * 5, *[QUIET] * 20, *[WORD] * 5)
    assert out == QUIET * 6 + WORD * 5 + QUIET * 20 + WORD * 5  # later pauses are untouched


@pytest.mark.parametrize("chunks", [
    [WORD] * 12,  # the voice starts speaking at once
    [QUIET] * 2 + [WORD] * 12,  # or almost at once
    [QUIET] * 30,  # a clip with no words in it
    [CLICK + QUIET * 20 + WORD * 5],  # one big piece: cannot tell, so leave it alone
    [],
])  # fmt: skip
def test_nothing_is_cut_when_there_is_no_clear_silence(chunks):
    assert play(*chunks) == [s for c in chunks for s in c]


def test_a_very_quiet_voice_is_passed_on_after_a_second():
    out = play(*[QUIET] * 200)
    assert len(out) >= 200 * 240 - int(1.0 * RATE)


def test_every_spoken_reply_goes_through_it():
    import inspect

    import receptionist

    assert "skip_lead_in(" in inspect.getsource(receptionist.Receptionist.tts_node)
