"""What a caller really hears: call the deployed agent and time its replies from outside (D-089).

    uv run python scripts/caller_latency.py --calls 3

The agent's own figure stops when it starts producing sound. This script is the other end of the
line. It joins a fresh LiveKit room as a caller, plays recorded questions, and times the silence
between the last sound it sent and the first sound that came back, network and buffering included.
It only asks questions, so it never reaches a booking tool's confirmation and writes nothing.

Numbers only: no audio and no words are saved. Rows go to logs/caller_latency.jsonl.
"""

import argparse
import asyncio
import contextlib
import json
import os
import statistics
import sys
import time
import uuid
from array import array
from pathlib import Path

from dotenv import load_dotenv
from livekit import api, rtc
from livekit.agents import utils
from livekit.plugins import deepgram

OUT = Path("logs/caller_latency.jsonl")
RATE, STEP = 24000, 240  # 10 ms of samples
LOUD = 300  # of 32768: above line noise, below any speech
WORD_FRAMES = 10  # 0.1 s of sound is a word; the voice's faint opening click is shorter
PAUSE_S = 2.0  # the agent has finished when it has been quiet this long
QUESTIONS = (  # (kind, words): "plain" needs no database, "tool" does
    ("plain", "Which doctors do you have at the clinic?"),
    ("tool", "I have a toothache. Which doctor should I see?"),
    ("plain", "How much is a skin consultation?"),
    ("tool", "Is there any free time with a dentist this Friday morning?"),
    ("plain", "What days is the clinic open?"),
)


def is_loud(samples) -> bool:
    return max((abs(s) for s in samples), default=0) > LOUD


def trim(samples: list[int]) -> list[int]:
    """Cut the silence a voice model leaves around the words: the clock starts at the last sound."""
    steps = [i for i in range(0, len(samples), STEP) if is_loud(samples[i : i + STEP])]
    return samples[steps[0] : steps[-1] + STEP] if steps else []


class Line:
    """One call: a microphone that is always on, and an ear that notes when sound arrives."""

    def __init__(self):
        self.room, self.source = rtc.Room(), rtc.AudioSource(RATE, 1, queue_size_ms=50)
        self.to_say: list[int] = []
        self.said_at = self.first = None  # monotonic seconds
        self.last = self.run_start = self.run = 0
        self.tasks: list[asyncio.Task] = []

    async def join(self, name: str) -> None:
        @self.room.on("track_subscribed")
        def _on_track(track, *_):
            if track.kind == rtc.TrackKind.KIND_AUDIO:
                self.tasks.append(asyncio.create_task(self._listen(track)))

        token = (api.AccessToken().with_identity("latency-check")
                 .with_grants(api.VideoGrants(room_join=True, room=name)))  # fmt: skip
        await self.room.connect(os.environ["LIVEKIT_URL"], token.to_jwt())
        mic = rtc.LocalAudioTrack.create_audio_track("mic", self.source)
        options = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
        await self.room.local_participant.publish_track(mic, options)
        self.tasks.append(asyncio.create_task(self._speak()))

    async def _speak(self) -> None:
        while True:
            chunk, self.to_say = self.to_say[:STEP], self.to_say[STEP:]
            frame = rtc.AudioFrame.create(RATE, 1, STEP)
            frame.data[: len(chunk)] = memoryview(array("h", chunk))
            await self.source.capture_frame(frame)  # paced: waits while 50 ms are queued
            if chunk and not self.to_say:  # this sound leaves once the queue before it has played
                self.said_at = time.monotonic() + self.source.queued_duration

    async def _listen(self, track) -> None:
        async for event in rtc.AudioStream(track, sample_rate=RATE, num_channels=1):
            now = time.monotonic()
            if is_loud(event.frame.data):
                if now - self.last > 0.05:  # sound after quiet: maybe a word, maybe a click
                    self.run_start, self.run = now, 0
                self.last, self.run = now, self.run + 1
                if self.run >= WORD_FRAMES and self.first is None:
                    self.first = self.run_start

    async def ask(self, samples: list[int], timeout: float = 20) -> float | None:
        """Say it, then seconds from our last sound to the first sound back. None: no answer."""
        self.said_at, self.to_say = None, list(samples)
        while self.said_at is None:
            await asyncio.sleep(0.005)
        self.first = None
        if not await self.wait_for_sound(timeout):
            return None
        return self.first - self.said_at

    async def wait_for_sound(self, timeout: float) -> bool:
        end = time.monotonic() + timeout
        while self.first is None and time.monotonic() < end:
            await asyncio.sleep(0.005)
        return self.first is not None

    async def wait_for_quiet(self) -> None:
        while time.monotonic() - self.last < PAUSE_S:
            await asyncio.sleep(0.02)

    async def hang_up(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.room.disconnect()


async def one_call(voices: list[tuple[str, list[int]]]) -> list[dict]:
    line, rows, name = Line(), [], f"latency-{uuid.uuid4().hex[:8]}"
    started = time.monotonic()

    def note(kind: str, seconds: float | None) -> None:
        wait = None if seconds is None else round(seconds, 3)
        rows.append({"ts": round(time.time(), 3), "room": name, "kind": kind, "caller_wait": wait})
        print(f"  {kind:9} {'no answer' if wait is None else f'{wait:.2f} s'}", flush=True)

    try:
        await line.join(name)
        heard = await line.wait_for_sound(45)
        note("greeting", line.first - started if heard else None)
        for kind, samples in voices if heard else ():
            await line.wait_for_quiet()
            note(kind, await line.ask(samples))
            if rows[-1]["caller_wait"] is None:
                break
        return rows
    finally:
        await line.hang_up()
        async with api.LiveKitAPI() as lk:  # end the agent's side now, not after its timeout
            with contextlib.suppress(api.ServerError):  # the agent may have ended it first
                await lk.room.delete_room(api.DeleteRoomRequest(room=name))


async def record_questions() -> list[tuple[str, list[int]]]:
    tts, voices = deepgram.TTS(model="aura-2-thalia-en", sample_rate=RATE), []
    for kind, words in QUESTIONS:
        frame = await tts.synthesize(words).collect()
        voices.append((kind, trim(list(frame.data))))
    await tts.aclose()
    return voices


def summary(rows: list[dict]) -> str:
    lines = []
    for kind in ("greeting", "plain", "tool"):
        waits = [r["caller_wait"] for r in rows if r["kind"] == kind and r["caller_wait"]]
        if waits:
            lines.append(f"{kind:9} n={len(waits):<3} median {statistics.median(waits):.2f} s   "
                         f"slowest {max(waits):.2f} s")  # fmt: skip
    return "\n".join(lines)


async def main(calls: int) -> int:
    async with utils.http_context.open():
        voices = await record_questions()
        rows = []
        for n in range(calls):
            print(f"call {n + 1}")
            rows += await one_call(voices)
            await asyncio.sleep(2)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("a", encoding="utf-8") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)
    print(summary(rows))
    return 0 if all(r["caller_wait"] is not None for r in rows) else 1


if __name__ == "__main__":
    load_dotenv()
    parser = argparse.ArgumentParser(description="Time the deployed agent's replies as a caller")
    parser.add_argument("--calls", type=int, default=1)
    sys.exit(asyncio.run(main(parser.parse_args().calls)))
