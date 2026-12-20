"""The voice: spare open connections (D-082), a backup road (D-090), no silent start (D-089).

The SDK drops a WebSocket whose stream is cancelled: a discarded voiced draft (D-079) or a caller
cutting in. The next reply then waited about 0.85 s for a new connection before its first audio.
"""

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import aclosing

from livekit import rtc
from livekit.agents import inference, tts, utils
from livekit.plugins import deepgram

logger = logging.getLogger("tts_pool")
SPARE_CONNECTIONS = 3  # one per early draft a turn may discard (PREEMPTIVE_DRAFTS)
MAX_CONNECTION_AGE_S = 3600  # the plugin's own limit
QUIET = 250  # of 32768: Aura's lead-in stays under 190, its words go into the thousands
CLICK_S, KEEP_S, MAX_LEAD_S = 0.07, 0.06, 1.0  # see skip_lead_in


class SparePool(utils.ConnectionPool):
    """The SDK's pool, refilled in the background instead of on the caller's time."""

    _refill_task: asyncio.Task | None = None

    def prewarm(self) -> None:  # the SDK calls this when the session starts
        self._refill()

    def remove(self, conn) -> None:  # the SDK calls this when a stream was cancelled or failed
        super().remove(conn)
        self._refill()

    def _refill(self) -> None:
        if self._refill_task is None or self._refill_task.done():
            self._refill_task = asyncio.create_task(self._fill())

    async def _fill(self) -> None:
        """Runs without the pool's lock: a reply may take a ready spare while this connects."""
        try:
            # in parallel: one at a time, a second discarded draft outran the refill
            while (missing := SPARE_CONNECTIONS - len(self._available)) > 0:
                new = [self._connect(self._connect_timeout) for _ in range(missing)]
                results = await asyncio.gather(*new, return_exceptions=True)
                failed = [r for r in results if isinstance(r, BaseException)]
                self._available.update(r for r in results if not isinstance(r, BaseException))
                if failed:
                    raise failed[0]
            await self._drain_to_close()  # else the next reply closes the old socket first
        except Exception as e:  # no retry loop: a reply without a spare connects on its own
            logger.warning("could not open a spare TTS connection: %s", type(e).__name__)

    async def aclose(self) -> None:
        if self._refill_task is not None:
            await utils.aio.gracefully_cancel(self._refill_task)
        await super().aclose()


class SpareTTS(deepgram.TTS):
    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._pool = SparePool(
            connect_cb=self._connect_ws,
            close_cb=self._close_ws,
            max_session_duration=MAX_CONNECTION_AGE_S,
        )


class SpareInferenceTTS(inference.TTS):
    """The same spare connections for the same voice reached through LiveKit Inference."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._pool = SparePool(
            connect_cb=self._connect_ws,
            close_cb=self._close_ws,
            max_session_duration=300,  # the SDK's own settings for this service
            mark_refreshed_on_get=True,
        )


class TwoRoadTTS(tts.FallbackAdapter):
    """D-090: both roads are connected when the call starts. The SDK warms only the first one, so
    the caller would wait for a new connection exactly when the first one fails."""

    def prewarm(self) -> None:
        for road in self._tts_instances:
            road.prewarm()


async def skip_lead_in(frames) -> AsyncGenerator[rtc.AudioFrame, None]:
    """Start a reply at its first word (D-089). Aura puts about 0.3 s of near-silence first: the
    caller waited through it, and our own figure already counted it as the agent speaking.

    The first 70 ms are not judged (some clips open with a faint click), and 60 ms before the
    word are kept so a soft first letter is not cut. Only the start of a reply is touched."""
    held, data, started = None, bytearray(), False
    async with aclosing(frames):
        async for frame in frames:
            if started:
                yield frame
                continue
            held, at = frame, len(data) // 2 // frame.num_channels
            data += frame.data.cast("b")
            rate, seconds = frame.sample_rate, (at + frame.samples_per_channel) / frame.sample_rate
            loud = max(map(abs, frame.data), default=0) > QUIET
            if seconds <= CLICK_S or not (loud or seconds > MAX_LEAD_S):
                continue
            started = True
            skip = max(0, at - int(KEEP_S * rate)) if at > CLICK_S * rate else 0
            yield _audio(data[skip * 2 * frame.num_channels :], frame)
        if held is not None and not started:  # nothing but quiet: pass it on unchanged
            yield _audio(data, held)


def _audio(data: bytearray, like: rtc.AudioFrame) -> rtc.AudioFrame:
    samples = len(data) // 2 // like.num_channels
    return rtc.AudioFrame(bytes(data), like.sample_rate, like.num_channels, samples)
