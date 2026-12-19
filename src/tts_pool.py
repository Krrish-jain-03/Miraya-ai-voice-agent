"""Deepgram TTS that keeps spare open connections (D-082).

The SDK drops a WebSocket whose stream is cancelled: a discarded voiced draft (D-079) or a caller
cutting in. The next reply then waited about 0.85 s for a new connection before its first audio.
"""

import asyncio
import logging

from livekit.agents import utils
from livekit.plugins import deepgram

logger = logging.getLogger("tts_pool")
SPARE_CONNECTIONS = 3  # one per early draft a turn may discard (PREEMPTIVE_DRAFTS)
MAX_CONNECTION_AGE_S = 3600  # the plugin's own limit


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
