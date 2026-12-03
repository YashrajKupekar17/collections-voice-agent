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
from dataclasses import dataclass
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
    DataFrame,
    EndWorkerFrame,
    FunctionCallResultProperties,
    LLMContextFrame,
    LLMFullResponseStartFrame,
    LLMRunFrame,
    TTSSpeakFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.observers.base_observer import BaseObserver
from pipecat.observers.user_bot_latency_observer import UserBotLatencyObserver
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.worker import PipelineParams, PipelineTask
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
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
from voice.guard import InputGuard, ReplyGuard, ReviewGate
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
# Extra silence before ending a turn while the caller reads out their DOB or PIN. 0 turns it off (A/B runs).
IDENTITY_HOLD_SECS = float(os.environ.get("IDENTITY_HOLD_SECS", "1.0"))
MIN_INTERRUPT_WORDS = 2  # echo of the bot's own voice trips VAD but rarely produces two transcribed words
# Words Nova-3 misheard in automated calls ("payment link" -> "Canaan Lake"); keyterms bias recognition toward them.
KEYTERMS = ["payment link", "PIN code", "YK Finance", "auto debit", "branch", "EMI"]
FLUX_EOT_THRESHOLD = 0.7
FLUX_EOT_TIMEOUT_MS = 1500
LLM_TIMEOUT_SECS = 4  # per attempt; Pipecat retries once on timeout, then the call ends with an apology
# Said by code while the model writes its reply to a tool result (~1 s). Fixed words, nothing about the account,
# so they are safe before verification. Pre-tool speech: Vapi request-start, ElevenLabs pre_tool_speech.
FILLERS = {"verify_identity": "Thank you. One moment while I check.",
           "recorded": "Thank you, that's noted."}  # only after create_promise has actually recorded it
FILLER = "One moment."
USE_FILLERS = os.environ.get("FILLER", "on") != "off"  # off: the before/after latency comparison
STILL_THERE = "Sorry, just a moment."
TRANSFER_FAILED = "I'm sorry, I couldn't connect you just now. Our team will call you back. Goodbye."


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
    if stack == "fake":  # load tests: measured latencies, no provider calls (voice/fakes.py)
        from voice.fakes import FakeTTS, PassThroughSTT
        return PassThroughSTT(), FakeTTS()
    raise ValueError(f"unknown VOICE_STACK {stack!r}")


class IdentityHold(TurnAnalyzerUserTurnStopStrategy):
    """Smart Turn, but while the caller reads out their date of birth or PIN, a finished-sounding turn waits
    IDENTITY_HOLD_SECS more and is dropped if they speak again. People pause between digit groups ("fifth May
    nineteen ninety two ... four one one ... zero one four"); ending the turn in a pause makes the agent reply
    over them and verify with half the digits. Same idea as Amazon Lex's per-slot audio end timeout; every
    other turn keeps the fast detection."""

    def __init__(self, *, collecting, **kwargs):
        super().__init__(**kwargs)
        self._collecting = collecting
        self._hold = None

    async def report_user_turn_stopped(self, **kwargs):
        if not self._collecting():
            await super().report_user_turn_stopped(**kwargs)
        elif self._hold is None:
            self._hold = asyncio.create_task(self._report_after_hold(kwargs))

    async def _report_after_hold(self, kwargs):
        try:
            await asyncio.sleep(IDENTITY_HOLD_SECS)
            self._hold = None
            await super().report_user_turn_stopped(**kwargs)
        except asyncio.CancelledError:
            pass

    async def _cancel_hold(self):
        if self._hold:
            self._hold.cancel()
            self._hold = None

    async def _handle_vad_user_started_speaking(self, frame):
        await self._cancel_hold()  # they went on: the turn isn't over
        await super()._handle_vad_user_started_speaking(frame)

    async def handle_user_turn_stopped(self):
        await self._cancel_hold()
        await super().handle_user_turn_stopped()

    async def cleanup(self):
        await self._cancel_hold()
        await super().cleanup()


def turn_strategies(turn_mode, collecting=None):
    """Returns (strategies, params) for the user aggregator.

    A turn starts (and interrupts the bot) only once the user has said MIN_INTERRUPT_WORDS words
    while the bot is talking, so the bot doesn't cut itself off when its own audio echoes back.
    collecting: a function that says whether the caller is reading out identity details (IdentityHold).
    """
    start = [MinWordsUserTurnStartStrategy(min_words=MIN_INTERRUPT_WORDS)]
    if turn_mode == "flux":
        # Keep the stop strategy Flux recommends (it decides end of turn).
        return UserTurnStrategies(start=start), UserTurnStrategiesParams(stop_merge_mode=MergeMode.EXTEND)
    stop_secs = {"smartturn": 3.0, "smartturn-short": 1.2}.get(turn_mode)
    if stop_secs is None:
        raise ValueError(f"unknown TURN_MODE {turn_mode!r}")
    analyzer = LocalSmartTurnAnalyzerV3(params=SmartTurnParams(stop_secs=stop_secs))
    stop = [IdentityHold(turn_analyzer=analyzer, collecting=collecting) if collecting
            else TurnAnalyzerUserTurnStopStrategy(turn_analyzer=analyzer)]
    return UserTurnStrategies(start=start, stop=stop), UserTurnStrategiesParams()


class TurnWaitObserver(BaseObserver):
    """What the borrower waited on each turn, for the latency SLO (ops/slo.py): from when they stopped speaking
    (VAD's stop, minus the silence it waited to be sure) to the agent's first audio, a filler included. A turn
    where they start talking again before the agent speaks isn't counted: they weren't waiting."""

    def __init__(self, waits):
        super().__init__(observe_every_push=False)
        self._waits = waits
        self._stopped_at = None

    async def on_push_frame(self, data):
        frame = data.frame
        if isinstance(frame, VADUserStoppedSpeakingFrame):
            self._stopped_at = frame.timestamp - frame.stop_secs
        elif isinstance(frame, VADUserStartedSpeakingFrame):
            self._stopped_at = None
        elif isinstance(frame, BotStartedSpeakingFrame) and self._stopped_at is not None:
            self._waits.append(round(time.time() - self._stopped_at, 3))
            self._stopped_at = None


DEAD_AIR_SECS = 10        # the borrower waits this long with no reply: something is broken (SLO 2's limit)
HANGUP_GRACE_SECS = 5     # then this long for the apology to start; if it can't (TTS is down), hang up
QUIET_SECS = 3            # and only once the borrower has been quiet this long: never over someone still talking
STUCK_AFTER_END_SECS = 20  # the call has ended but the pipeline hasn't stopped: hang up


class DeadAirWatchdog(BaseObserver):
    """Never leave a borrower on a dead line. When STT or TTS fails (a dropped websocket), a tool hangs or the
    LLM stalls past its own timeout handling, the call goes silent; only LLM errors had a handler (P13 found six
    calls silent for four minutes). This watches the outcome instead of each provider's error style: no agent
    audio within DEAD_AIR_SECS of the borrower finishing, and code says the technical-problem line and ends the
    call as SYSTEM_FAILURE (the journey retries); if even that can't be heard, it hangs up. Voice platforms
    have the same guard (Vapi's silenceTimeoutSeconds)."""

    def __init__(self, backend, task, dead_air=DEAD_AIR_SECS, grace=HANGUP_GRACE_SECS, stuck=STUCK_AFTER_END_SECS):
        super().__init__(observe_every_push=False)
        self._backend, self._task = backend, task
        self._dead_air, self._grace, self._stuck = dead_air, grace, stuck
        self._waiting_since = None   # the borrower's first pause since the agent last spoke
        self._last_stop = None
        self._speaking = False
        self._apologised_at = None
        self._ended_at = None

    async def on_push_frame(self, data):
        frame = data.frame
        if isinstance(frame, VADUserStoppedSpeakingFrame):
            self._speaking, self._last_stop = False, time.time()
            self._waiting_since = self._waiting_since or self._last_stop
        elif isinstance(frame, VADUserStartedSpeakingFrame):
            # Not a reset: on a dead line people say "hello? ... hello?" and the clock must keep running.
            self._speaking = True
        elif isinstance(frame, BotStartedSpeakingFrame):
            self._waiting_since, self._apologised_at = None, None  # the agent (or the apology) was heard

    async def check(self, now=None):
        """One look; returns what it did ("apologised", "hung_up" or None). watch() calls it twice a second."""
        now = now or time.time()
        if self._apologised_at and now - self._apologised_at > self._grace:
            logger.error("dead air: the apology couldn't be heard either; hanging up")
            await self._task.cancel()
            return "hung_up"
        if self._backend.ended:
            self._ended_at = self._ended_at or now
            if now - self._ended_at > self._stuck:
                logger.error("call ended but the line is still open; hanging up")
                await self._task.cancel()
                return "hung_up"
            return None
        quiet = not self._speaking and self._last_stop and now - self._last_stop > QUIET_SECS
        if self._waiting_since and now - self._waiting_since > self._dead_air and quiet:
            logger.error(f"dead air: no reply {now - self._waiting_since:.0f}s after the borrower stopped")
            self._backend.fail("dead air: no reply")
            self._waiting_since, self._apologised_at = None, now
            await self._task.queue_frames([TTSSpeakFrame(self._backend.closing), EndWorkerFrame()])
            return "apologised"
        return None

    async def watch(self):
        while True:
            await asyncio.sleep(0.5)
            if await self.check() == "hung_up":
                return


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


def save_latency(session, breakdown, **extra):
    record = {
        "session": session,
        "stack": STACK,
        "turn_mode": TURN_MODE,
        "model": AGENT.MODEL,
        **extra,
        "at": time.time(),
        "measured_from": breakdown.measured_from,
        "total_secs": breakdown.total_secs,
        "contributions": [{"label": c.label, "owner": c.owner, "secs": c.duration_secs}
                          for c in breakdown.contributions],
        "ttfb": [t.model_dump() for t in breakdown.ttfb],
    }
    append_result(record)


class FillerSlot(FrameProcessor):
    """Sits right after the LLM. Says a queued filler the moment the model starts its reply to a tool result.

    Not earlier: the context frame that starts that reply travels up through the TTS service, which handles
    frames one at a time. A filler queued with the tool result keeps the TTS busy synthesizing and held the
    model back by ~1.6 s (measured). Queued here, the model is already writing while the filler plays."""

    def __init__(self):
        super().__init__()
        self.text = None

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if self.text and direction == FrameDirection.DOWNSTREAM and isinstance(frame, LLMFullResponseStartFrame):
            text, self.text = self.text, None
            await self.push_frame(TTSSpeakFrame(text))
        await self.push_frame(frame, direction)


@dataclass
class TransferNow(DataFrame):
    """Pushed after the handoff line. The output transport passes data frames on in order with the audio, so this
    reaches Transfer only once the line has been heard."""
    escalation_id: int = 0
    team: str = ""


class Transfer(FrameProcessor):
    """After the output transport: hands the phone call to a person (voice/handoff.py) when TransferNow arrives.
    Updating the call's TwiML ends the media stream, which ends this pipeline."""

    def __init__(self, call_sid):
        super().__init__()
        self._call_sid = call_sid

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if isinstance(frame, TransferNow) and self._call_sid:
            from twilio.rest import Client

            from voice.handoff import team_number, transfer_twiml

            def move():
                twiml = transfer_twiml(os.environ["HANDOFF_BASE_URL"], frame.escalation_id, team_number(frame.team),
                                       os.environ["TWILIO_PHONE_NUMBER"])
                Client(os.environ["TWILIO_ACCOUNT_SID"], os.environ["TWILIO_AUTH_TOKEN"]).calls(
                    self._call_sid).update(twiml=twiml)

            try:
                await asyncio.to_thread(move)
                logger.info(f"call {self._call_sid} handed to a person (escalation {frame.escalation_id})")
            except Exception as e:  # the borrower already heard the handoff line: end politely, the case is queued
                logger.error(f"transfer failed ({e}); the team will call back")
                await self.push_frame(TTSSpeakFrame(TRANSFER_FAILED), FrameDirection.UPSTREAM)
                await self.push_frame(EndWorkerFrame(), FrameDirection.UPSTREAM)
            return
        await self.push_frame(frame, direction)


def filler(names, result):
    if isinstance(result, dict) and result.get("status") == "recorded":
        return FILLERS["recorded"]
    return next((FILLERS[n] for n in names if n in FILLERS), FILLER)


class Slots:
    """Calls this process will carry at once (CALLS_PER_BOT). The dialer is the real limit (journey/worker.py:
    DIAL_LIMIT); this is the safety net if that is ever set too high: past ~25-30 calls a process stops ending
    turns at all (P13), so one call refused beats every call in the process stalling."""

    def __init__(self, size):
        self.size, self.used = size, 0

    def take(self):
        if self.used >= self.size:
            return False
        self.used += 1
        return True

    def give_back(self):
        self.used = max(0, self.used - 1)


SLOTS = Slots(int(os.environ.get("CALLS_PER_BOT", "20")))


def prewarm():
    """Loads the policy-retrieval embedding model (~210 MB) once per process, before any call. Loaded by the
    first call instead, it froze every call already running in the process for ~2.7 s (P13 load test). LiveKit's
    agent workers have a prewarm step for the same reason."""
    from policy.search import lookup

    lookup("warm up")


def build_call(backend):
    """The processors between the transport's input and output, in pipeline order, plus the context.
    Shared by the live bot and the automated calls (voice/autocall.py)."""
    agent = backend.agent or AGENT  # the release this call got (ops/release.py: stable or canary)
    stt, tts = speech_services(STACK, TURN_MODE)
    llm = OpenAILLMService(api_key=os.environ["OPENAI_API_KEY"],
                           settings=OpenAILLMService.Settings(model=agent.MODEL,
                                                              extra=getattr(agent, "MODEL_OPTIONS", {})),
                           retry_on_timeout=False)
    # One try of LLM_TIMEOUT_SECS, no hidden retries: the OpenAI client otherwise waits up to 600 s, and its own
    # retry stacked on Pipecat's left a borrower 13 s in silence when the model was slow (P13 chaos test).
    llm._client = llm._client.with_options(timeout=LLM_TIMEOUT_SECS, max_retries=0)
    rescue = {"used": False}  # one "just a moment" and retry per call; a second failure ends the call

    @llm.event_handler("on_error")
    async def on_llm_error(processor, error):
        """The LLM failed (no credits, provider down, timeout). Never leave the caller in silence."""
        if backend.ended:
            return
        text = str(error.error).lower()  # OpenAI's client says "Request timed out."; Pipecat's own "timeout"
        if ("timed out" in text or "timeout" in text) and not rescue["used"]:
            rescue["used"] = True
            logger.warning("LLM timed out; saying a holding line and trying once more")
            await llm.push_frame(TTSSpeakFrame(STILL_THERE))
            await llm.queue_frame(LLMContextFrame(context))
            return
        logger.error(f"LLM failed, ending the call: {error.error}")
        backend.fail(f"LLM error: {error.error}")
        await llm.push_frame(TTSSpeakFrame(backend.closing))
        await llm.push_frame(EndWorkerFrame())

    hung_up = False
    batch = {"left": 0, "spoke": False, "names": []}  # the tool calls from one model response
    slot = FillerSlot()

    @llm.event_handler("on_function_calls_started")
    async def on_calls(service, calls):
        batch.update(left=len(calls), spoke=False, names=[c.function_name for c in calls])

    async def run_tool(params):
        nonlocal hung_up
        # A tool can write to Postgres (create_promise): off the event loop, so other calls keep talking.
        if backend.transfer_id:  # already handing the call to a person: nothing else runs (e.g. end_call after escalate)
            await params.result_callback({"status": "transferring"}, properties=FunctionCallResultProperties(run_llm=False))
            return
        result = await asyncio.to_thread(backend.call, params.function_name, dict(params.arguments))
        batch["left"] -= 1
        args = "(verification answers)" if params.function_name == "verify_identity" else dict(params.arguments)
        logger.info(f"tool {params.function_name}{args} -> {result}")  # never log the DOB or PIN
        no_llm = FunctionCallResultProperties(run_llm=False)
        if params.function_name == "escalate" and backend.escalations and backend.escalations[-1].get("id"):
            from datetime import datetime, timezone

            from compliance.escalation import route
            from voice.handoff import handoff_line, should_transfer

            escalation = backend.escalations[-1]
            if should_transfer(escalation["reason"], datetime.now(timezone.utc), backend.call_sid):
                line = handoff_line(escalation["reason"], backend.account.get("jurisdiction", "IN"))
                backend.transferring(escalation["id"], line)
                hung_up = True
                await params.result_callback(result, properties=no_llm)
                await params.llm.push_frame(TTSSpeakFrame(line))
                await params.llm.push_frame(TransferNow(escalation_id=escalation["id"],
                                                        team=route(escalation["reason"])[1]))
                return
        if backend.speak_first:  # the US debt notice: queued before the model's reply, so it is said first
            await params.llm.push_frame(TTSSpeakFrame(backend.speak_first))
            backend.speak_first = None
            batch["spoke"] = True
        if backend.say_now:  # the promise read-back: code says it, then waits for the borrower's answer
            await params.result_callback(result, properties=no_llm)
            await params.llm.push_frame(TTSSpeakFrame(backend.say_now))
            backend.say_now = None
            batch["spoke"] = True
            return
        if not backend.ended:
            # The last result of the batch starts the model's reply: fill the wait unless code already spoke.
            # Never pushed before the result: Pipecat holds the model's next run while the bot is speaking.
            # No filler after an escalation or once distress is heard: "One moment." to someone who just said they
            # don't want to live is the wrong first words. The model's reply (or code's care line) comes next.
            caring = "escalate" in batch["names"] or "distress" in backend.signals
            if USE_FILLERS and batch["left"] <= 0 and not batch["spoke"] and not backend.screening and not caring:
                slot.text = filler(batch["names"], result)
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

    for tool in agent.TOOLS:
        llm.register_function(tool["function"]["name"], run_tool)
    if agent.ENFORCE:
        prewarm()  # a no-op after the first call: the process loads the model at start (see __main__)

    context = LLMContext(
        messages=[{"role": "system", "content": agent.system_prompt(backend.account, TODAY)
                   + ("" if agent.ENFORCE else VOICE_RULES)}],  # the guarded agent's goodbye is spoken by code
        tools=tool_schemas(agent.TOOLS),
    )
    hold = agent.ENFORCE and IDENTITY_HOLD_SECS > 0
    strategies, strategy_params = turn_strategies(TURN_MODE, backend.collecting_identity if hold else None)
    aggregators = LLMContextAggregatorPair(context, user_params=LLMUserAggregatorParams(
        vad_analyzer=SileroVADAnalyzer(), user_turn_strategies=strategies,
        user_turn_strategies_params=strategy_params))
    # The model check on each reply sentence, overlapped with its synthesis; the gate plays only what passed.
    gate = ReviewGate(on_release=backend.said) if agent.ENFORCE else None
    reviewer = AsyncOpenAI(api_key=os.environ["OPENAI_API_KEY"]) if agent.ENFORCE else None
    parts = {
        "stt": stt,
        "input_guard": [InputGuard(backend, context, AsyncOpenAI(timeout=2, max_retries=0))] if agent.ENFORCE else [],
        "user": aggregators.user(),
        "llm": llm,
        "filler": slot,
        "reply_guard": [ReplyGuard(backend, context, gate, reviewer)] if agent.ENFORCE else [],
        "tts": tts,
        "review_gate": [gate] if gate else [],
        "assistant": aggregators.assistant(),
    }
    return parts, context


def versions(backend):
    """What handled the call, stored on the attempt: a complaint can be checked against the exact versions."""
    import hashlib

    from compliance.rules import RULES_VERSION
    from policy.search import corpus_version

    agent = backend.agent or AGENT
    prompt = agent.system_prompt(backend.account, TODAY)
    return {"release": getattr(agent, "id", None), "release_name": getattr(agent, "name", None),
            "agent": agent.VERSION, "model": agent.MODEL, "rules": RULES_VERSION, "corpus": corpus_version(),
            "prompt": hashlib.sha256(prompt.encode()).hexdigest()[:12], "stack": STACK, "turns": TURN_MODE}


def voicemail_detector(backend):
    """Holds the opening until a classifier hears a person rather than a voicemail greeting (Pipecat's
    VoicemailDetector and TTSGate). On voicemail: record VOICEMAIL and hang up without a word."""
    from pipecat.classifiers.llm.classifier import LLMClassifier
    from pipecat.extensions.voicemail.voicemail_detector import VoicemailDetector

    classifier = LLMClassifier(llm=OpenAILLMService(api_key=os.environ["OPENAI_API_KEY"],
                                                    settings=OpenAILLMService.Settings(
                                                        model=(backend.agent or AGENT).MODEL)))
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
    if not SLOTS.take():
        logger.error(f"refused a call: this process already carries {SLOTS.size} (raise BOT_PROCESSES, not this)")
        ws = getattr(runner_args, "websocket", None)
        if ws is not None:
            await ws.close(code=1013)  # try again later
        return
    try:
        await run_bot(runner_args)
    finally:
        SLOTS.give_back()


async def run_bot(runner_args: RunnerArguments):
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
            call_sid=call_data.get("call_id") if call_data else None)
        backend.call_sid = call_data.get("call_id") if call_data else None  # needed to transfer the call
    except UnknownCall as e:
        logger.warning(f"session {session}: {e}; hanging up without speaking")
        return
    from ops.release import choose, current

    stable, canary, percent = current()  # re-read when releases.yaml changes: a rollback applies to this call
    backend.agent = choose(backend.case_id, stable, canary, percent)
    if backend.save_versions:
        await asyncio.to_thread(backend.save_versions, versions(backend))
    # In a thread: each call loads its own VAD and Smart Turn models, which froze every other call in the process
    # for up to 2.7 s when done on the event loop (P13 load test).
    p, _ = await asyncio.to_thread(build_call, backend)
    voicemail = voicemail_detector(backend) if call_data and AGENT.ENFORCE else None  # placed calls only
    logger.info(f"session {session}: release={backend.agent.name} {backend.agent.id}, agent={backend.agent.VERSION}, "
                f"stack={STACK}, turn_mode={TURN_MODE}, llm={backend.agent.MODEL}")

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
        p["filler"],
        *p["reply_guard"],
        p["tts"],
        *([voicemail.gate()] if voicemail else []),
        *p["review_gate"],
        transport.output(),
        Transfer(backend.call_sid),
        p["assistant"],
    ])
    from voice import tracing

    task = PipelineTask(
        pipeline,
        params=PipelineParams(enable_metrics=True, enable_usage_metrics=True),
        observers=[latency, CutInObserver(on_cut_in), TurnWaitObserver(backend.turn_waits)],
        enable_tracing=tracing.setup(), conversation_id=str(backend.attempt_id or session),
        additional_span_attributes=tracing.call_attributes(backend.attempt_id, backend.call_sid, versions(backend)),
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

    watchdog = DeadAirWatchdog(backend, task)
    task.add_observer(watchdog)
    watching = asyncio.create_task(watchdog.watch())
    try:
        await PipelineRunner(handle_sigint=runner_args.handle_sigint).run(task)
    finally:
        watching.cancel()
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
    if AGENT.ENFORCE:
        prewarm()
    main()
