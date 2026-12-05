"""Phase 1 voice pipeline: Deepgram STT -> Groq LLM -> Deepgram TTS over LiveKit WebRTC."""

import asyncio
import logging

from dotenv import load_dotenv
from livekit.agents import (
    AgentServer,
    AgentSession,
    APIConnectOptions,
    CloseEvent,
    JobContext,
    SessionConnectOptions,
    TurnHandlingOptions,
    cli,
    inference,
)
from livekit.plugins import deepgram, silero

from metrics_logger import attach_metrics_logger
from receptionist import (
    CallState,
    Receptionist,
    attach_silence_guard,
    instructions_for,
    make_llm,
    open_call,
)

logger = logging.getLogger("agent")
load_dotenv()  # reads .env into os.environ; plugins pick up their API keys from there

server = AgentServer()


@server.rtc_session()
async def entrypoint(ctx: JobContext) -> None:
    state = CallState(ready=asyncio.create_task(open_call()))  # DB connects while models load
    session = AgentSession[CallState](
        userdata=state,
        stt=deepgram.STT(model="nova-3", language="en", numerals=True),  # digits, not words
        llm=make_llm(),
        tts=deepgram.TTS(model="aura-2-asteria-en"),
        vad=silero.VAD.load(),
        turn_handling=TurnHandlingOptions(
            turn_detection=inference.TurnDetector(version="v1-mini"),  # local CPU, free
            # barge-in via VAD (no cloud quota); a coughed "uh" or a breath must not cut the
            # agent off, so an interruption needs 0.7 s of sound AND at least 2 transcribed words
            interruption={"enabled": True, "mode": "vad", "min_duration": 0.7, "min_words": 2},
            # D-036: bounded. The default (3 attempts per turn, up to 10 s of speech) started a
            # full-context Groq request on every early transcript and threw it away when the
            # words changed. One attempt, short replies only ("yes", "Tuesday", "5 pm"): those
            # keep the latency win and rarely change. A reused attempt costs nothing extra.
            preemptive_generation={"enabled": True, "max_retries": 1, "max_speech_duration": 5.0},
        ),
        # D-036: one retry, not three. A daily-limit 429 never succeeds on retry, and a retry
        # after a read timeout pays for the whole prompt again.
        conn_options=SessionConnectOptions(llm_conn_options=APIConnectOptions(max_retry=1)),
    )
    attach_metrics_logger(session)
    attach_silence_guard(session)

    async def delete_room() -> None:  # a closed session must also disconnect the caller
        try:
            await ctx.delete_room()
        except Exception:  # console mode has no real room; the caller may already be gone
            logger.info("room not deleted (already gone or console mode)")

    @session.on("close")
    def _on_close(ev: CloseEvent) -> None:
        ctx.add_shutdown_callback(delete_room)
        ctx.shutdown(reason=ev.reason.value)

    instructions, pool = await instructions_for(state)  # normally ready long before this line
    if pool is not None:
        ctx.add_shutdown_callback(pool.close)
    await session.start(room=ctx.room, agent=Receptionist(instructions))
    greeting = "Greet the caller and ask how you can help."
    if pool is None:  # database down: say so before the caller spends effort on details
        greeting = "Greet the caller, then say at once that scheduling is unavailable right now."
    await session.generate_reply(instructions=greeting)


if __name__ == "__main__":
    cli.run_app(server)
