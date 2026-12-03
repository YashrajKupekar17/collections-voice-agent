"""Load test (P13, phase A): many calls at once through the real pipeline in one process, with fake providers.

Everything we own runs for real: Silero VAD and Smart Turn on real caller audio, the input guard with policy
retrieval (local embeddings), the reply guard and the review gate, tool handling, Postgres writes. The
providers are stand-ins with measured latencies: voice/fake_openai.py for the LLM, the reply check and
moderation; voice/fakes.py for TTS; each line's transcript arrives ~0.22 s after the caller stops, as from STT.

  uv run uvicorn voice.fake_openai:app --port 8090        (in another terminal)
  OPENAI_BASE_URL=http://localhost:8090/v1 VOICE_STACK=fake uv run python -m voice.loadtest --calls 25

Each run is one level of concurrency; results go to voice/results/load/<calls>.json.
"""

import argparse
import asyncio
import json
import os
import resource
import sys
import time
from datetime import datetime, timezone

from loguru import logger
from pipecat.frames.frames import TranscriptionFrame, TTSSpeakFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.worker import PipelineParams, PipelineTask

from db.demo import open_call
from evals.backend import Backend
from evals.runner import TODAY_DATE
from voice.autocall import DOB, OUT, RATE, Call, PhoneLine, Recorder, speak
from voice.bot import AGENT, STACK, DeadAirWatchdog, TurnWaitObserver, build_call, demo_account, prewarm
from voice.latency_report import percentile

LINES = ["Yes, this is Rahul.", DOB, "I'll pay the full amount on the twenty seventh, by payment link.",
         "Yes, that's right."]
VOICE = "aura-2-arcas-en"
STT_SECS = 0.22             # P10: final transcript ~0.22 s after the caller stops
MAX_CALL_SECS = 180
AUDIO = OUT.parent / "load_audio"
RESULTS = OUT.parent / "load"


async def caller_audio():
    """The caller's lines as 16 kHz PCM, synthesized once and cached: a load run makes no TTS calls."""
    AUDIO.mkdir(parents=True, exist_ok=True)
    audio = []
    for i, line in enumerate(LINES):
        path = AUDIO / f"{i}.pcm"
        if not path.exists():
            path.write_bytes(await speak(line, VOICE))
        audio.append(path.read_bytes())
    return audio


class LoadCall(Call):
    async def drive_lines(self, task, audio):
        await self.bot_turn_done(0)  # the opening
        for line, pcm in zip(LINES, audio):
            if self.ended:
                return
            self.turns.append({"line": line, "gap": None, "answer": None, "filler": False, "tools": []})
            before = self.replies
            self.audio += pcm
            await asyncio.sleep(len(pcm) / 2 / RATE + STT_SECS)
            await task.queue_frame(TranscriptionFrame(text=line, user_id="caller",
                                                      timestamp=datetime.now(timezone.utc).isoformat()))
            await self.bot_turn_done(before)
        for _ in range(150):  # up to 15 s for the bot to hang up after the promise
            if self.ended:
                return
            await asyncio.sleep(0.1)


async def one_call(i, audio, start_after):
    await asyncio.sleep(start_after)
    call = LoadCall(f"load-{i}", VOICE, LINES)
    backend = Backend(demo_account(), enforce=AGENT.ENFORCE, today=TODAY_DATE)
    close_call = await asyncio.to_thread(open_call, backend)
    backend.prior_failures = 0
    from ops.release import choose, current
    from voice.bot import versions

    backend.agent = choose(backend.case_id, *current())  # the release, as the bot picks it
    if backend.save_versions:
        await asyncio.to_thread(backend.save_versions, versions(backend))
    # In a thread: each call loads its own VAD and Smart Turn models, which froze every other call in the process
    # for up to 2.7 s when done on the event loop (P13 load test).
    p, _ = await asyncio.to_thread(build_call, backend)
    pipeline = Pipeline([p["stt"], *p["input_guard"], p["user"], p["llm"], p["filler"], *p["reply_guard"],
                         Recorder(call, "spoken"), p["tts"], *p["review_gate"], PhoneLine(call), p["assistant"]])
    task = PipelineTask(pipeline, params=PipelineParams(audio_in_sample_rate=RATE),
                        observers=[TurnWaitObserver(backend.turn_waits)])
    error = None

    async def go():
        await asyncio.sleep(0.5)
        await task.queue_frames([TTSSpeakFrame(backend.opening())])
        await call.drive_lines(task, audio)

    watchdog = DeadAirWatchdog(backend, task)
    task.add_observer(watchdog)
    watching = asyncio.create_task(watchdog.watch())
    runner = asyncio.create_task(PipelineRunner(handle_sigint=False).run(task))
    feeder = asyncio.create_task(call.feed(task))
    driver = asyncio.create_task(go())
    try:
        await asyncio.wait_for(asyncio.shield(runner), MAX_CALL_SECS)
    except TimeoutError:
        error = "timed out"
        await task.cancel()
    except Exception as e:  # counted, not raised: one broken call mustn't stop the run
        error = f"{type(e).__name__}: {e}"
    finally:
        call.ended = True
        watching.cancel()
        driver.cancel()
        await asyncio.gather(feeder, driver, return_exceptions=True)
        if close_call:
            await asyncio.to_thread(close_call)
    return {"call": i, "release": backend.agent.name, "outcome": backend.outcome, "waits": backend.turn_waits, "error": error,
            "promises": len(backend.promises), "review_failures": backend.review_failures,
            "last_events": call.events[-3:], "replies": call.replies}


async def loop_lag(samples, stop, busy):
    """How late the event loop wakes a 50 ms sleep (CPU-heavy work in one call delays every other call), and
    how busy the loop's own thread is: asyncio runs on one thread, so it saturates at one core."""
    cpu0, wall0 = time.thread_time(), time.perf_counter()
    while not stop.is_set():
        start = time.perf_counter()
        await asyncio.sleep(0.05)
        samples.append(time.perf_counter() - start - 0.05)
    busy.append((time.thread_time() - cpu0) / (time.perf_counter() - wall0))


async def main(calls, ramp_secs):
    audio = await caller_audio()
    prewarm()  # as the bot does at start, before any call
    lag, stop, busy = [], asyncio.Event(), []
    monitor = asyncio.create_task(loop_lag(lag, stop, busy))
    cpu0, wall0 = resource.getrusage(resource.RUSAGE_SELF), time.perf_counter()
    results = await asyncio.gather(*(one_call(i, audio, ramp_secs * i / calls) for i in range(calls)))
    cpu1, wall = resource.getrusage(resource.RUSAGE_SELF), time.perf_counter() - wall0
    stop.set()
    await monitor
    cpu = (cpu1.ru_utime - cpu0.ru_utime + cpu1.ru_stime - cpu0.ru_stime) / wall
    waits = [w for r in results for w in r["waits"]]
    summary = {
        "calls": calls, "stack": STACK, "ramp_secs": ramp_secs, "wall_secs": round(wall, 1),
        "turns": len(waits),
        "wait_p50": round(percentile(waits, 50), 3) if waits else None,
        "wait_p95": round(percentile(waits, 95), 3) if waits else None,
        "within_3s": round(sum(w <= 3.0 for w in waits) / len(waits), 3) if waits else None,
        "outcomes": {o: sum(r["outcome"] == o for r in results) for o in {r["outcome"] for r in results}},
        "errors": [r["error"] for r in results if r["error"]],
        "review_failures": sum(r["review_failures"] for r in results),
        "loop_lag_p50_ms": round(percentile(lag, 50) * 1000, 1), "loop_lag_p95_ms": round(percentile(lag, 95) * 1000, 1),
        "loop_lag_max_ms": round(max(lag) * 1000, 1), "cpu_cores_busy": round(cpu, 2),
        "loop_thread_busy": round(busy[0], 2),
    }
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / f"{calls}{os.environ.get('RUN_TAG', '')}.json").write_text(json.dumps({"summary": summary, "calls": results}, indent=1, default=str))
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--calls", type=int, default=10)
    parser.add_argument("--ramp", type=float, default=20, help="seconds over which the calls start")
    args = parser.parse_args()
    if STACK != "fake" or "localhost" not in os.environ.get("OPENAI_BASE_URL", ""):
        sys.exit("set VOICE_STACK=fake and OPENAI_BASE_URL=http://localhost:8090/v1: this must not call providers")
    logger.remove()
    logger.add(sys.stderr, level=os.environ.get("LOAD_LOG", "ERROR"))
    asyncio.run(main(args.calls, args.ramp))
