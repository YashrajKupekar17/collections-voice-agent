"""Voice bot: a browser call with the agent, logging per-stage latency on every turn.

Run:  uv run python -m voice.bot                    (Deepgram STT + TTS)
      VOICE_STACK=openai uv run python -m voice.bot  (OpenAI STT + TTS, the first baseline)

Agent (AGENT): guarded (default, rules enforced in code) or naive (the baseline).

Turn detection (TURN_MODE):
      smartturn-short  Silero VAD + Smart Turn v3, 1.2 s fallback (default)
      smartturn        same, 3 s fallback (Pipecat's default)
      flux             Deepgram Flux decides end of turn (Deepgram stack only)
Then open http://localhost:7860 and click Connect.

Phone (Twilio): expose port 7860 with a tunnel, then
      uv run python -m voice.bot -t twilio -x <tunnel-host>
      uv run python -m voice.dial <tunnel-host> <your-number>

Latency per turn is printed and appended to voice/results/latency.jsonl.
Summarize with: uv run python -m voice.latency_report
"""

import asyncio
import json
import os
import time
import uuid
from pathlib import Path

import yaml
from dotenv import load_dotenv
from loguru import logger
from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.audio.turn.smart_turn.base_smart_turn import SmartTurnParams
from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    EndWorkerFrame,
    FunctionCallResultProperties,
    LLMRunFrame,
    TTSSpeakFrame,
    VADUserStartedSpeakingFrame,
)
from pipecat.observers.base_observer import BaseObserver
from pipecat.observers.user_bot_latency_observer import UserBotLatencyObserver
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.worker import PipelineParams, PipelineTask
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.runner.types import RunnerArguments
from pipecat.runner.utils import create_transport
from pipecat.services.deepgram.flux.stt import DeepgramFluxSTTService
from pipecat.services.deepgram.stt import DeepgramSTTService
from pipecat.services.deepgram.tts import DeepgramTTSService
from openai import AsyncOpenAI
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.services.openai.stt import OpenAIRealtimeSTTService
from pipecat.services.openai.tts import OpenAITTSService
from pipecat.transports.base_transport import TransportParams
from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams
from pipecat.turns.user_start.min_words_user_turn_start_strategy import MinWordsUserTurnStartStrategy
from pipecat.turns.user_stop.turn_analyzer_user_turn_stop_strategy import TurnAnalyzerUserTurnStopStrategy
from pipecat.turns.user_turn_strategies import MergeMode, UserTurnStrategies, UserTurnStrategiesParams

from db.demo import UnknownCall, open_call
from evals.backend import Backend
from evals.runner import AGENTS, TODAY, TODAY_DATE, build_account
from voice.guard import InputGuard, ReplyGuard
from voice.security import signed_by_twilio, stream_url

load_dotenv()

ROOT = Path(__file__).parent
RESULTS = ROOT / "results" / "latency.jsonl"
SCENARIOS = ROOT.parent / "evals" / "scenarios.yaml"
STACK = os.environ.get("VOICE_STACK", "deepgram")
TURN_MODE = os.environ.get("TURN_MODE", "smartturn-short")
AGENT = AGENTS[os.environ.get("AGENT", "guarded")]
CUT_IN_SECS = 1.0  # user speaks this soon after the bot starts: the bot probably answered too early
VOICE_RULES = "\n- Say goodbye before you call end_call; the call hangs up right after it."
MIN_INTERRUPT_WORDS = 2  # echo of the bot's own voice trips VAD but rarely produces two transcribed words
# Words Nova-3 misheard in automated calls ("payment link" -> "Canaan Lake"); keyterms bias recognition toward them.
KEYTERMS = ["payment link", "PIN code", "YK Finance", "auto debit", "branch", "EMI"]
FLUX_EOT_THRESHOLD = 0.7
FLUX_EOT_TIMEOUT_MS = 1500
LLM_TIMEOUT_SECS = 4  # per attempt; Pipecat retries once on timeout, then the call ends with an apology


def demo_account():
    defaults = yaml.safe_load(SCENARIOS.read_text())["default_account"]
    return build_account(defaults, {})


def tool_schemas(tools):
    schemas = []
    for tool in tools:
        fn = tool["function"]
        params = fn["parameters"]
        schemas.append(FunctionSchema(name=fn["name"], description=fn["description"],
                                      properties=params["properties"], required=params["required"]))
    return schemas


def speech_services(stack, turn_mode):
    """STT and TTS for the chosen stack. The LLM stays the same, so stacks compare fairly."""
    if turn_mode == "flux":
        if stack != "deepgram":
            raise ValueError("TURN_MODE=flux needs VOICE_STACK=deepgram")
        key = os.environ["DEEPGRAM_API_KEY"]
        stt = DeepgramFluxSTTService(api_key=key, settings=DeepgramFluxSTTService.Settings(
            eot_threshold=FLUX_EOT_THRESHOLD, eot_timeout_ms=FLUX_EOT_TIMEOUT_MS))
        return stt, DeepgramTTSService(api_key=key)
    if stack == "openai":
        key = os.environ["OPENAI_API_KEY"]
        return OpenAIRealtimeSTTService(api_key=key), OpenAITTSService(api_key=key)
    if stack == "deepgram":
        key = os.environ["DEEPGRAM_API_KEY"]
        stt = DeepgramSTTService(api_key=key, settings=DeepgramSTTService.Settings(
            keyterm=KEYTERMS, numerals=True))  # digits, not words: the model joined spoken digits wrongly
        return stt, DeepgramTTSService(api_key=key)
    raise ValueError(f"unknown VOICE_STACK {stack!r}")


def turn_strategies(turn_mode):
    """Returns (strategies, params) for the user aggregator.

    A turn starts (and interrupts the bot) only once the user has said MIN_INTERRUPT_WORDS words
    while the bot is talking, so the bot doesn't cut itself off when its own audio echoes back.
    """
    start = [MinWordsUserTurnStartStrategy(min_words=MIN_INTERRUPT_WORDS)]
    if turn_mode == "flux":
        # Keep the stop strategy Flux recommends (it decides end of turn).
        return UserTurnStrategies(start=start), UserTurnStrategiesParams(stop_merge_mode=MergeMode.EXTEND)
    stop_secs = {"smartturn": 3.0, "smartturn-short": 1.2}.get(turn_mode)
    if stop_secs is None:
        raise ValueError(f"unknown TURN_MODE {turn_mode!r}")
    analyzer = LocalSmartTurnAnalyzerV3(params=SmartTurnParams(stop_secs=stop_secs))
    stop = [TurnAnalyzerUserTurnStopStrategy(turn_analyzer=analyzer)]
    return UserTurnStrategies(start=start, stop=stop), UserTurnStrategiesParams()


class CutInObserver(BaseObserver):
    """Calls on_cut_in when the user starts speaking within CUT_IN_SECS of the bot starting."""

    def __init__(self, on_cut_in):
        super().__init__(observe_every_push=False)
        self._on_cut_in = on_cut_in
        self._bot_started = None

    async def on_push_frame(self, data):
        if isinstance(data.frame, BotStartedSpeakingFrame):
            self._bot_started = time.time()
        elif isinstance(data.frame, VADUserStartedSpeakingFrame) and self._bot_started:
            gap = time.time() - self._bot_started
            self._bot_started = None
            if gap < CUT_IN_SECS:
                await self._on_cut_in(gap)


def append_result(record):
    RESULTS.parent.mkdir(exist_ok=True)
    with RESULTS.open("a") as f:
        f.write(json.dumps(record, default=str) + "\n")


def save_latency(session, breakdown):
    record = {
        "session": session,
        "stack": STACK,
        "turn_mode": TURN_MODE,
        "at": time.time(),
        "measured_from": breakdown.measured_from,
        "total_secs": breakdown.total_secs,
        "contributions": [{"label": c.label, "owner": c.owner, "secs": c.duration_secs}
                          for c in breakdown.contributions],
        "ttfb": [t.model_dump() for t in breakdown.ttfb],
    }
    append_result(record)


def build_call(backend):
    """The processors between the transport's input and output, in pipeline order, plus the context.
    Shared by the live bot and the automated calls (voice/autocall.py)."""
    stt, tts = speech_services(STACK, TURN_MODE)
    llm = OpenAILLMService(api_key=os.environ["OPENAI_API_KEY"],
                           settings=OpenAILLMService.Settings(model=AGENT.MODEL),
                           retry_on_timeout=True, retry_timeout_secs=LLM_TIMEOUT_SECS)
    # The OpenAI client otherwise waits up to 600 s and retries twice: minutes of silence on a phone line.
    llm._client = llm._client.with_options(timeout=LLM_TIMEOUT_SECS, max_retries=1)

    @llm.event_handler("on_error")
    async def on_llm_error(processor, error):
        """The LLM failed (no credits, provider down, timeout). Never leave the caller in silence."""
        if backend.ended:
            return
        logger.error(f"LLM failed, ending the call: {error.error}")
        backend.fail(f"LLM error: {error.error}")
        await llm.push_frame(TTSSpeakFrame(backend.closing))
        await llm.push_frame(EndWorkerFrame())

    hung_up = False

    async def run_tool(params):
        nonlocal hung_up
        # A tool can write to Postgres (create_promise): off the event loop, so other calls keep talking.
        result = await asyncio.to_thread(backend.call, params.function_name, dict(params.arguments))
        args = "(verification answers)" if params.function_name == "verify_identity" else dict(params.arguments)
        logger.info(f"tool {params.function_name}{args} -> {result}")  # never log the DOB or PIN
        no_llm = FunctionCallResultProperties(run_llm=False)
        if backend.speak_first:  # the US debt notice: queued before the model's reply, so it is said first
            await params.llm.push_frame(TTSSpeakFrame(backend.speak_first))
            backend.speak_first = None
        if backend.say_now:  # the promise read-back: code says it, then waits for the borrower's answer
            await params.result_callback(result, properties=no_llm)
            await params.llm.push_frame(TTSSpeakFrame(backend.say_now))
            backend.say_now = None
            return
        if not backend.ended:
            await params.result_callback(result)
            return
        # The call is over (end_call, or a tool that failed it). Pipecat lets each result decide on its own
        # whether the LLM runs again, so every result after this says no.
        await params.result_callback(result, properties=no_llm)
        if hung_up:  # e.g. escalate finishing after end_call in the same batch
            return
        hung_up = True
        if backend.closing:  # goodbye, support line or failure line, spoken by code
            await params.llm.push_frame(TTSSpeakFrame(backend.closing))
        await params.llm.push_frame(EndWorkerFrame())  # ends after the queued speech plays

    for tool in AGENT.TOOLS:
        llm.register_function(tool["function"]["name"], run_tool)
    if AGENT.ENFORCE:
        from policy.search import lookup
        lookup("warm up")  # load the embedding model now, not on the borrower's first question

    context = LLMContext(
        messages=[{"role": "system", "content": AGENT.system_prompt(backend.account, TODAY)
                   + ("" if AGENT.ENFORCE else VOICE_RULES)}],  # the guarded agent's goodbye is spoken by code
        tools=tool_schemas(AGENT.TOOLS),
    )
    strategies, strategy_params = turn_strategies(TURN_MODE)
    aggregators = LLMContextAggregatorPair(context, user_params=LLMUserAggregatorParams(
        vad_analyzer=SileroVADAnalyzer(), user_turn_strategies=strategies,
        user_turn_strategies_params=strategy_params))
    parts = {
        "stt": stt,
        "input_guard": [InputGuard(backend, context, AsyncOpenAI(timeout=2, max_retries=0))] if AGENT.ENFORCE else [],
        "user": aggregators.user(),
        "llm": llm,
        "reply_guard": [ReplyGuard(backend, context)] if AGENT.ENFORCE else [],
        "tts": tts,
        "assistant": aggregators.assistant(),
    }
    return parts, context


def versions(backend):
    """What handled the call, stored on the attempt: a complaint can be checked against the exact versions."""
    import hashlib

    from compliance.rules import RULES_VERSION
    from policy.search import corpus_version

    prompt = AGENT.system_prompt(backend.account, TODAY)
    return {"agent": AGENT.VERSION, "model": AGENT.MODEL, "rules": RULES_VERSION, "corpus": corpus_version(),
            "prompt": hashlib.sha256(prompt.encode()).hexdigest()[:12], "stack": STACK, "turns": TURN_MODE}


def voicemail_detector(backend):
    """Holds the opening until a classifier hears a person rather than a voicemail greeting (Pipecat's
    VoicemailDetector and TTSGate). On voicemail: record VOICEMAIL and hang up without a word."""
    from pipecat.classifiers.llm.classifier import LLMClassifier
    from pipecat.extensions.voicemail.voicemail_detector import VoicemailDetector

    classifier = LLMClassifier(llm=OpenAILLMService(api_key=os.environ["OPENAI_API_KEY"],
                                                    settings=OpenAILLMService.Settings(model=AGENT.MODEL)))
    detector = VoicemailDetector(classifier=classifier)
    backend.screening = True

    @detector.event_handler("on_conversation_detected")
    async def on_person(processor):
        backend.screening = False

    @detector.event_handler("on_voicemail_detected")
    async def on_voicemail(processor):
        logger.info("voicemail answered: hanging up without a message")
        backend.voicemail()
        await processor.push_frame(EndWorkerFrame())

    return detector


async def allowed(runner_args):
    """Phone streams must be signed by our Twilio account. The browser route is for development only."""
    ws = getattr(runner_args, "websocket", None)
    if ws is None:
        return os.environ.get("APP_ENV") != "production"
    if os.environ.get("TWILIO_VALIDATE") == "off":  # local tests without Twilio
        return True
    url = stream_url(ws.headers, ws.url.path, ws.url.query)
    if signed_by_twilio(ws.headers, url, os.environ["TWILIO_AUTH_TOKEN"]):
        return True
    logger.warning(f"refused a media stream to {url}: no valid Twilio signature")
    await ws.close(code=1008)
    return False


async def bot(runner_args: RunnerArguments):
    if not await allowed(runner_args):
        return
    session = uuid.uuid4().hex[:8]
    backend = Backend(demo_account(), enforce=AGENT.ENFORCE, today=TODAY_DATE)
    transport = await create_transport(runner_args, {
        "webrtc": lambda: TransportParams(audio_in_enabled=True, audio_out_enabled=True),
        "twilio": lambda: FastAPIWebsocketParams(audio_in_enabled=True, audio_out_enabled=True),
    })
    call_data = getattr(runner_args, "call_data", None)  # a phone call: Twilio's stream parameters
    try:
        close_call = await asyncio.to_thread(
            open_call, backend, attempt_id=call_data["body"].get("attempt_id") if call_data else None,
            call_sid=call_data.get("call_id") if call_data else None, versions=versions(backend))
    except UnknownCall as e:
        logger.warning(f"session {session}: {e}; hanging up without speaking")
        return
    p, _ = build_call(backend)
    voicemail = voicemail_detector(backend) if call_data and AGENT.ENFORCE else None  # placed calls only
    logger.info(f"session {session}: agent={AGENT.VERSION}, stack={STACK}, turn_mode={TURN_MODE}, "
                f"llm={AGENT.MODEL}")

    latency = UserBotLatencyObserver()

    @latency.event_handler("on_latency_breakdown")
    async def on_breakdown(observer, breakdown):
        logger.info(f"latency ({breakdown.measured_from}):")
        for line in breakdown.turn_contribution_lines():
            logger.info(f"  {line}")
        save_latency(session, breakdown)

    async def on_cut_in(gap):
        logger.warning(f"cut-in: user spoke {gap:.2f}s after the bot started")
        append_result({"kind": "cut_in", "session": session, "stack": STACK,
                       "turn_mode": TURN_MODE, "at": time.time(), "gap_secs": gap})

    pipeline = Pipeline([
        transport.input(),
        p["stt"],
        *([voicemail.detector()] if voicemail else []),
        *p["input_guard"],
        p["user"],
        p["llm"],
        *p["reply_guard"],
        p["tts"],
        *([voicemail.gate()] if voicemail else []),
        transport.output(),
        p["assistant"],
    ])
    task = PipelineTask(
        pipeline,
        params=PipelineParams(enable_metrics=True, enable_usage_metrics=True),
        observers=[latency, CutInObserver(on_cut_in)],
    )

    @transport.event_handler("on_client_connected")
    async def on_connected(transport, client):
        if AGENT.ENFORCE:  # code says the opening; phone calls are recorded (journey/telephony.py)
            await task.queue_frames([TTSSpeakFrame(backend.opening(recorded=call_data is not None))])
        else:
            await task.queue_frames([LLMRunFrame()])  # the naive agent speaks first

    @transport.event_handler("on_client_disconnected")
    async def on_disconnected(transport, client):
        logger.info(f"session {session} ended, state: {backend.snapshot()}")
        await task.cancel()

    try:
        await PipelineRunner(handle_sigint=runner_args.handle_sigint).run(task)
    finally:
        if close_call:
            await asyncio.to_thread(close_call)


if __name__ == "__main__":
    from pipecat.runner.run import main

    from db.migrate import connect, migrate

    try:  # once per deploy, not per call
        with connect() as conn:
            migrate(conn)
    except Exception as e:
        logger.warning(f"migrations not applied ({e}); calls run unsaved if Postgres is down")

    main()
