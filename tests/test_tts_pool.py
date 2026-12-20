"""D-082: spare TTS connections. These also fail if an SDK upgrade changes the pool internals."""

import asyncio
import inspect
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from livekit.plugins import deepgram  # noqa: E402

from tts_pool import (  # noqa: E402
    SPARE_CONNECTIONS,
    SpareInferenceTTS,
    SparePool,
    SpareTTS,
    TwoRoadTTS,
)


def make_pool(fail=False):
    made, closed = [], []

    async def connect(timeout):
        if fail:
            raise ConnectionError("down")
        await asyncio.sleep(0.01)
        made.append(object())
        return made[-1]

    async def close(conn):
        closed.append(conn)

    return SparePool(connect_cb=connect, close_cb=close), made, closed


async def cancelled_stream(pool):
    with pytest.raises(asyncio.CancelledError):
        async with pool.connection(timeout=1):
            raise asyncio.CancelledError


def test_a_reply_after_two_discarded_drafts_gets_an_open_connection():
    async def run():
        pool, made, closed = make_pool()
        pool.prewarm()
        await pool._refill_task
        assert len(made) == SPARE_CONNECTIONS
        for _ in range(2):  # before any refill could finish
            await cancelled_stream(pool)
        dropped = set(made) - pool._available
        assert len(dropped) == 2
        async with pool.connection(timeout=1) as conn:
            assert pool.last_connection_reused and conn not in dropped  # never a cut-off socket
        await pool._refill_task
        assert set(closed) == dropped
        await pool.aclose()
        assert set(closed) == set(made)  # nothing left open after the call

    asyncio.run(run())


def test_a_provider_outage_is_one_warning_not_a_retry_loop(caplog):
    async def run():
        pool, _, _ = make_pool(fail=True)
        pool.prewarm()
        await pool._refill_task
        await pool.aclose()

    asyncio.run(run())
    assert caplog.text.count("could not open a spare TTS connection") == 1


def test_hanging_up_while_a_spare_is_connecting_leaves_nothing_open():
    async def run():
        pool, made, closed = make_pool()
        pool.prewarm()
        await asyncio.sleep(0.005)  # the spares are still connecting
        await pool.aclose()
        assert pool._refill_task.done() and set(closed) == set(made)

    asyncio.run(run())


def test_the_plugin_still_speaks_through_the_pool_we_replace():
    tts = SpareTTS(model="aura-2-asteria-en", api_key="test-not-real")
    assert isinstance(tts._pool, SparePool)
    assert "self._tts._pool.connection(" in inspect.getsource(deepgram.tts.SynthesizeStream._run_ws)
    assert "self._pool.prewarm()" in inspect.getsource(deepgram.TTS.prewarm)


def test_both_roads_to_the_voice_are_ready_when_the_call_starts():
    """D-090: the backup must not need a new connection at the moment it is needed."""
    from livekit.agents import inference

    main = SpareInferenceTTS("deepgram/aura-2", voice="asteria", api_key="k", api_secret="s" * 32)
    backup = SpareTTS(model="aura-2-asteria-en", api_key="test-not-real")
    warmed = []
    for road in (main, backup):
        assert isinstance(road._pool, SparePool)
        road._pool.prewarm = lambda road=road: warmed.append(road)
    TwoRoadTTS([main, backup]).prewarm()
    assert warmed == [main, backup]
    assert "self._tts._pool.connection(" in inspect.getsource(inference.tts.SynthesizeStream._run)


def test_there_is_a_spare_for_every_draft_a_turn_may_discard():
    from agent import PREEMPTIVE_DRAFTS

    assert SPARE_CONNECTIONS >= PREEMPTIVE_DRAFTS
