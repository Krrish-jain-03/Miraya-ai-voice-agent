"""Voice pipeline: Deepgram STT -> Gemma 4 (Groq fallback) -> Deepgram TTS, over LiveKit WebRTC."""

import asyncio
import json
import logging
import os

from dotenv import load_dotenv
from livekit.agents import (
    AgentServer,
    AgentSession,
    APIConnectOptions,
    CloseEvent,
    JobContext,
    JobProcess,
    SessionConnectOptions,
    TurnHandlingOptions,
    cli,
    inference,
    room_io,
)
from livekit.agents.stt import FallbackAdapter
from livekit.plugins import ai_coustics, deepgram, silero

import sim_wiring
from db.seed import SEED_FILE
from metrics_logger import attach_metrics_logger
from receptionist import (
    BASE_INSTRUCTIONS,
    DOWN_SAID,
    OPEN_LIMIT_S,
    CallState,
    Receptionist,
    attach_silence_guard,
    attach_trouble_guard,
    close_call,
    instructions_for,
    make_session_llm,
    open_call,
)
from tts_pool import SpareInferenceTTS, SpareTTS, TwoRoadTTS

logger = logging.getLogger("agent")
# D-065: the turn detector starts only when the VAD declares the speech over, after this much
# silence. Silero's default 0.55 s was the whole 0.58 s end-of-turn wait on every turn; final
# transcripts land ~0.30 s after speech, so going lower would decide on partial words.
VAD_SILENCE_S = 0.30
PREEMPTIVE_DRAFTS = 3  # D-078: early LLM drafts per caller turn (was 1, D-045)
PREEMPTIVE_TTS = True  # D-079: voice the early draft too; only heard once the turn is confirmed
load_dotenv()  # reads .env into os.environ; plugins pick up their API keys from there



def prewarm(proc: JobProcess) -> None:
    """Once per worker process, before any call: the VAD model is read-only, so every call in
    this process shares it instead of loading its own while the caller waits (D-056)."""
    proc.userdata["vad"] = silero.VAD.load(min_silence_duration=VAD_SILENCE_S)
    proc.userdata["greeting"] = make_greeting()


def make_greeting() -> str:
    """D-088: the first words of a call, ready before any database or model is. The clinic's name
    comes from the seed data shipped with the agent (rule 9: data, not code)."""
    clinic = json.loads(SEED_FILE.read_text(encoding="utf-8"))["clinics"][0]["name"]
    return f"Hello, thank you for calling {clinic}. How can I help you today?"


server = AgentServer(setup_fnc=prewarm)
PATHS = ("inference", "plugin")


def _path(var: str, default: str) -> str:
    """Which way to reach a model (D-049, D-055). A typo stops the agent at start: a silent
    default would make an A/B compare the same path twice."""
    path = os.environ.get(var, default).strip().lower()
    if path not in PATHS:
        raise ValueError(f"{var} must be one of {PATHS}, not {path!r}")
    return path


def make_tts():
    """Aura-2 Asteria with our own Deepgram key, then the same voice through LiveKit Inference if
    that fails (D-092: the voice is the costliest part of a call, so it stays off the monthly
    credit). TTS_PATH=inference swaps the two. Returns (tts, the road tried first)."""
    path = _path("TTS_PATH", "plugin")
    direct = SpareTTS(model="aura-2-asteria-en")  # D-082: spare open connections
    livekit = SpareInferenceTTS("deepgram/aura-2", voice="asteria", language="en",
                                sample_rate=direct.sample_rate)  # fmt: skip
    roads = [direct, livekit] if path == "plugin" else [livekit, direct]
    return TwoRoadTTS(roads, max_retry_per_tts=0), path


def make_stt():
    """The same Nova-3 model through LiveKit Inference (default since D-051: final transcript
    0.30 s against 0.49 s at P50 in the D-049 A/B), then Deepgram with our own key if that fails.
    STT_PATH=plugin uses only the second road. Returns (stt, path)."""
    path = _path("STT_PATH", "inference")
    direct = deepgram.STT(model="nova-3", language="en", numerals=True)  # digits, not words
    if path == "plugin":
        return direct, path
    main = inference.STT("deepgram/nova-3", language="en", extra_kwargs={"numerals": True})
    # D-089: the same model by the other road when the first one fails. Without it, a used-up
    # LiveKit credit (429) closed the session about 2 s into every call. No retry: switch at once.
    return FallbackAdapter([main, direct], attempt_timeout=5, max_retry_per_stt=0), path


def make_room_options() -> room_io.RoomOptions:
    """D-075: background-noise suppression (ai-coustics Quail L, included with LiveKit Cloud) on
    the caller's audio, before VAD and speech-to-text. In the noisy-microphone audio simulation
    the agent never noticed the caller speaking (2 of 2 runs). NOISE_CANCELLATION=off for an
    A/B or a console run; a typo stops the agent at start, like the path switches above."""
    mode = os.environ.get("NOISE_CANCELLATION", "on").strip().lower()
    if mode not in ("on", "off"):
        raise ValueError(f"NOISE_CANCELLATION must be 'on' or 'off', not {mode!r}")
    if mode == "off":
        return room_io.RoomOptions()
    enhancer = ai_coustics.audio_enhancement(model=ai_coustics.EnhancerModel.QUAIL_L)
    return room_io.RoomOptions(audio_input=room_io.AudioInputOptions(noise_cancellation=enhancer))


@server.rtc_session(on_simulation_end=sim_wiring.grade)
async def entrypoint(ctx: JobContext) -> None:
    sim = ctx.simulation_context()  # None on every real call: production path is unchanged (D-070)
    opening = sim_wiring.open_simulated_call(sim) if sim else open_call()  # throwaway schema
    state = CallState(ready=asyncio.create_task(opening))  # DB connects while models load
    model = make_session_llm()  # Gemma on LiveKit Inference, then Groq (D-043)
    stt, stt_path = make_stt()
    tts, tts_path = make_tts()

    @model.on("llm_availability_changed")
    def _on_llm_switch(ev) -> None:  # a model name only: no call content
        logger.warning("LLM %s is %s", ev.llm.model, "back" if ev.available else "down")

    session = AgentSession[CallState](
        userdata=state,
        stt=stt,
        llm=model,
        tts=tts,
        vad=ctx.proc.userdata["vad"],
        turn_handling=TurnHandlingOptions(
            turn_detection=inference.TurnDetector(version="v1-mini"),  # local CPU, free
            # D-038: the turn detector holds a doubtful turn open for max_delay (default 2.5 s:
            # 6 of 21 turns in the 12-06 call). Cap it at 1.2 s; fixed so calls compare cleanly.
            # D-052: min_delay 0.3 -> 0.2. With Inference STT the transcript lands at 0.30 s and
            # the turn ended at 0.61 s: the gap was this wait. A doubtful turn still gets 1.2 s.
            endpointing={"mode": "fixed", "min_delay": 0.2, "max_delay": 1.2},
            # barge-in via VAD (no cloud quota); a coughed "uh" or a breath must not cut the
            # agent off, so an interruption needs 0.7 s of sound AND at least 2 transcribed words
            interruption={"enabled": True, "mode": "vad", "min_duration": 0.7, "min_words": 2},
            # D-045: on again (off in D-036 only because Groq's 8K tokens per minute made each
            # discarded attempt expensive). The LLM starts on the early transcript, overlapping
            # the end-of-turn wait. Tools never run early: the SDK executes them only after the
            # turn is confirmed. D-078: 3 drafts per turn (the SDK default), not 1: with one, a
            # draft made stale by the caller's last words was redone only after the turn ended
            # (22 of 68 plain turns, P95 1.92 s against 1.08 s when the draft was kept).
            # D-079: TTS also starts on the draft (0.3-0.6 s of first-byte time hidden in the
            # end-of-turn wait). A discarded draft's audio is never played, only paid for.
            preemptive_generation={"enabled": True, "max_retries": PREEMPTIVE_DRAFTS,
                                   "preemptive_tts": PREEMPTIVE_TTS},  # fmt: skip
        ),
        # D-036: one retry, not three. A daily-limit 429 never succeeds on retry, and a retry
        # after a read timeout pays for the whole prompt again.
        conn_options=SessionConnectOptions(
            llm_conn_options=APIConnectOptions(max_retry=1),
            tts_conn_options=APIConnectOptions(timeout=4),  # D-090: was 10 s before the backup
        ),
    )
    if sim is None:  # simulated turns must not pollute the live-call latency log
        attach_metrics_logger(session, tags={"stt_path": stt_path, "tts_path": tts_path})
    attach_silence_guard(session)
    attach_trouble_guard(session)

    async def delete_room() -> None:  # a closed session must also disconnect the caller
        try:
            await ctx.delete_room()
        except Exception:  # console mode has no real room; the caller may already be gone
            logger.info("room not deleted (already gone or console mode)")

    @session.on("close")
    def _on_close(ev: CloseEvent) -> None:
        ctx.add_shutdown_callback(delete_room)
        ctx.shutdown(reason=ev.reason.value)

    # D-088: answer first, load later. The caller hears the greeting while the database opens.
    facts = asyncio.create_task(instructions_for(state, 90 if sim else OPEN_LIMIT_S))
    ctx.add_shutdown_callback(lambda: close_call(state))
    agent = Receptionist(BASE_INSTRUCTIONS, facts)
    await session.start(room=ctx.room, agent=agent, room_options=make_room_options())
    session.say(ctx.proc.userdata["greeting"])
    instructions, pool = await facts
    await agent.update_instructions(instructions)
    if pool is None:  # database down: say so before the caller spends effort on details
        session.say(DOWN_SAID)


if __name__ == "__main__":
    cli.run_app(server)
