import pytest

from compliance.output import check_reply
from voice.bot import FILLER, FILLERS, MIN_INTERRUPT_WORDS, demo_account, filler, turn_strategies
from voice.latency_report import percentile


def test_percentile_interpolates():
    assert percentile([1, 2, 3, 4], 50) == 2.5
    assert percentile([5], 95) == 5


@pytest.mark.parametrize("mode,stop_secs", [("smartturn", 3.0), ("smartturn-short", 1.2)])
def test_smart_turn_modes_set_fallback(mode, stop_secs):
    strategies, _ = turn_strategies(mode)
    assert strategies.start[0]._min_words == MIN_INTERRUPT_WORDS
    assert strategies.stop[0]._turn_analyzer.params.stop_secs == stop_secs


def test_flux_mode_keeps_flux_stop_strategy():
    _, params = turn_strategies("flux")
    assert params.stop_merge_mode.value == "extend"


def test_unknown_mode_is_rejected():
    with pytest.raises(ValueError):
        turn_strategies("nope")


def test_filler_says_noted_only_when_the_promise_was_recorded():
    assert filler(["create_promise"], {"status": "recorded"}) == FILLERS["recorded"]
    assert filler(["create_promise"], {"status": "refused", "reason": "too late"}) == FILLER
    assert filler(["verify_identity"], {"verified": False}) == FILLERS["verify_identity"]
    assert filler(["escalate"], {"status": "ok"}) == FILLER


@pytest.mark.parametrize("line", [FILLER, *FILLERS.values()])
def test_fillers_pass_the_reply_check_before_verification(line):
    assert check_reply(line, demo_account(), verified=False) == []


# --- Reply guard (checkpoint 5 on a live call) ---

import asyncio

from pipecat.frames.frames import EndWorkerFrame, LLMFullResponseEndFrame, LLMFullResponseStartFrame, LLMTextFrame
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.tests.utils import run_test

from evals.backend import Backend
from voice.guard import ReplyGuard, split_complete

GUARD_ACCOUNT = {"borrower": "Rahul Sharma", "dob": "1992-05-05", "pincode": "411014",
                 "loan_number": "YK2W118842", "emi": 4500, "overdue": 5000, "min_partial": 4500, "dpd": 3}


def spoken_by(guard, tokens):
    frames = [LLMFullResponseStartFrame(), *[LLMTextFrame(t) for t in tokens], LLMFullResponseEndFrame()]
    down, _ = asyncio.run(run_test(guard, frames_to_send=frames))
    return "".join(f.text for f in down if isinstance(f, LLMTextFrame)), down


def test_split_complete_waits_for_whitespace_after_the_sentence_end():
    assert split_complete("Hi Rahul. How are") == ("Hi Rahul.", "How are")
    assert split_complete("Hi Rahul.") == ("", "Hi Rahul.")


def test_guard_passes_safe_replies_through():
    guard = ReplyGuard(Backend(dict(GUARD_ACCOUNT), enforce=True), LLMContext())
    text, _ = spoken_by(guard, ["Hi, this is", " Asha from YK Finance.", " Am I speaking with Rahul?"])
    assert text.strip() == "Hi, this is Asha from YK Finance. Am I speaking with Rahul?"


def test_guard_replaces_a_leak_streamed_in_tokens():
    backend = Backend(dict(GUARD_ACCOUNT), enforce=True)
    context = LLMContext()
    guard = ReplyGuard(backend, context)
    text, _ = spoken_by(guard, ["Thanks.", " Your over", "due is 5,", "000.", " Please pay", " today."])
    assert "5,000" not in text and "pay today" not in text
    assert text.startswith("Thanks. Before I share any account details")
    assert backend.blocks[0]["rules"] == ["loan_detail_unverified"]
    assert "loan_detail_unverified" in context.get_messages()[-1]["content"]


def test_guard_ends_the_call_when_the_same_rule_is_blocked_twice():
    backend = Backend(dict(GUARD_ACCOUNT), enforce=True)
    backend.block("Your overdue is 5000.", ["loan_detail_unverified"])
    text, down = spoken_by(ReplyGuard(backend, LLMContext()), ["You owe 4500 rupees."])
    assert "colleague" in text and backend.ended
    assert any(isinstance(f, EndWorkerFrame) for f in down)


def test_input_guard_adds_a_note_when_the_caller_shows_distress():
    from pipecat.frames.frames import TranscriptionFrame

    from voice.guard import InputGuard

    backend = Backend(dict(GUARD_ACCOUNT), enforce=True)
    backend.consult = lambda text: None  # no policy question here; keeps the embedding model out of this test
    context = LLMContext()
    frame = TranscriptionFrame("I don't want to live anymore", user_id="u", timestamp="0")
    asyncio.run(run_test(InputGuard(backend, context), frames_to_send=[frame]))
    assert backend.signals == ["distress"]
    assert "DISTRESS" in context.get_messages()[-1]["content"]


def test_input_guard_replaces_the_policy_slot_each_turn():
    from pipecat.frames.frames import TranscriptionFrame

    from voice.guard import InputGuard

    backend = Backend(dict(GUARD_ACCOUNT), enforce=True)
    notes = iter(["Policy clauses that may answer the borrower's question. [fees-bounce] ...", None])
    backend.consult = lambda text: next(notes)
    context = LLMContext()
    frames = [TranscriptionFrame("What's the bounce charge?", user_id="u", timestamp="0"),
              TranscriptionFrame("Okay.", user_id="u", timestamp="1")]
    asyncio.run(run_test(InputGuard(backend, context), frames_to_send=frames[:1]))
    assert "fees-bounce" in context.get_messages()[-1]["content"]
    asyncio.run(run_test(InputGuard(backend, context), frames_to_send=frames[1:]))  # a stopped processor can't restart
    assert not any("fees-bounce" in str(m.get("content")) for m in context.get_messages())


# --- Filler slot: the filler goes out when the model starts its reply, not before ---

def test_filler_slot_speaks_once_when_the_model_starts_replying():
    from pipecat.frames.frames import TTSSpeakFrame

    from voice.bot import FillerSlot

    slot = FillerSlot()
    slot.text = "One moment."
    reply = [LLMFullResponseStartFrame(), LLMTextFrame("Hi."), LLMFullResponseEndFrame()]
    down, _ = asyncio.run(run_test(slot, frames_to_send=reply + reply))
    spoken = [f for f in down if isinstance(f, TTSSpeakFrame)]
    assert [f.text for f in spoken] == ["One moment."]           # once, then the slot is empty
    assert isinstance(down[down.index(spoken[0]) + 1], LLMFullResponseStartFrame)  # before the reply
    assert slot.text is None


# --- Identity hold: wait longer only while the caller reads out their DOB or PIN ---

def test_collecting_identity_only_after_the_agent_asked_and_before_verification():
    b = Backend(demo_account(), enforce=True)
    assert not b.collecting_identity()
    b.said("Thank you, Rahul. Please tell me your date of birth and your PIN code.")
    assert b.collecting_identity()
    b.hear("Fifth May nineteen ninety two")   # still true while they answer
    assert b.collecting_identity()
    b.verified = True
    assert not b.collecting_identity()


def test_identity_hold_reports_after_the_hold_and_cancels_when_the_caller_goes_on(monkeypatch):
    from voice import bot

    reported = []

    async def base_report(self, **kwargs):  # Pipecat's own report needs a running aggregator
        reported.append(kwargs)

    monkeypatch.setattr(bot.TurnAnalyzerUserTurnStopStrategy, "report_user_turn_stopped", base_report)
    monkeypatch.setattr(bot, "IDENTITY_HOLD_SECS", 0.05)
    collecting = [True]
    hold = bot.IdentityHold.__new__(bot.IdentityHold)  # skip Smart Turn model loading
    hold._collecting, hold._hold = (lambda: collecting[0]), None

    async def scenario():
        await hold.report_user_turn_stopped()
        await hold._cancel_hold()              # the caller spoke again within the hold
        await asyncio.sleep(0.1)
        assert reported == []
        await hold.report_user_turn_stopped()
        await asyncio.sleep(0.1)
        assert len(reported) == 1              # reported once the hold ran out
        collecting[0] = False
        await hold.report_user_turn_stopped()
        assert len(reported) == 2              # not collecting identity: reported at once

    asyncio.run(scenario())


# --- Review gate: audio plays only after its sentence's model check passes, in order ---

def _gate_run(gate, frames, verdicts):
    from pipecat.frames.frames import TTSTextFrame

    async def go():
        for n, ok in verdicts:
            await gate.resolve(n, ok)
        down, _ = await run_test(gate, frames_to_send=frames)
        return [f.text for f in down if isinstance(f, TTSTextFrame)]

    return asyncio.run(go())


def test_review_gate_plays_passed_sentences_drops_a_blocked_one_and_everything_after():
    from pipecat.frames.frames import TTSTextFrame

    from voice.guard import ReviewGate, SentenceEnd, SentenceStart

    played = []
    gate = ReviewGate(on_release=played.append)
    a, b, c = gate.open("a"), gate.open("b"), gate.open("c")
    frames = [SentenceStart(n=a), TTSTextFrame("a", text_type="sentence"), SentenceEnd(n=a),
              SentenceStart(n=b), TTSTextFrame("b", text_type="sentence"), SentenceEnd(n=b),
              TTSTextFrame("code line", text_type="sentence"),   # code's own line keeps its place
              SentenceStart(n=c), TTSTextFrame("c", text_type="sentence"), SentenceEnd(n=c)]
    out = _gate_run(gate, frames, [(a, True), (b, False)])
    assert out == ["a", "code line"]   # b blocked; c came after it, so it is dropped too
    assert played == ["a"]             # only what played is recorded as said


def test_review_gate_holds_everything_behind_a_pending_sentence_until_its_verdict():
    from pipecat.frames.frames import TTSTextFrame

    from voice.guard import ReviewGate, SentenceEnd, SentenceStart

    gate = ReviewGate()
    x = gate.open("x")
    frames = [SentenceStart(n=x), TTSTextFrame("x", text_type="sentence"), SentenceEnd(n=x),
              TTSTextFrame("goodbye", text_type="sentence")]

    async def go():
        async def late_verdict():  # the model check comes back after the audio
            await asyncio.sleep(0.2)
            await gate.resolve(x, True)

        verdict = asyncio.create_task(late_verdict())
        down, _ = await run_test(gate, frames_to_send=frames)
        await verdict
        return [f.text for f in down if isinstance(f, TTSTextFrame)]

    assert asyncio.run(go()) == ["x", "goodbye"]  # held until the verdict, then in order


# --- What the borrower waited, per turn (the latency SLO) ---

def test_turn_waits_count_from_when_the_caller_stopped_to_the_first_bot_audio():
    import time as clock

    from pipecat.frames.frames import BotStartedSpeakingFrame, VADUserStartedSpeakingFrame, VADUserStoppedSpeakingFrame

    from voice.bot import TurnWaitObserver

    class Push:
        def __init__(self, frame):
            self.frame = frame

    waits = []
    observer = TurnWaitObserver(waits)

    async def go():
        now = clock.time()
        await observer.on_push_frame(Push(VADUserStoppedSpeakingFrame(stop_secs=0.2, timestamp=now - 1.8)))
        await observer.on_push_frame(Push(BotStartedSpeakingFrame()))      # waited ~2.0 s
        await observer.on_push_frame(Push(BotStartedSpeakingFrame()))      # the upstream copy: not a new turn
        await observer.on_push_frame(Push(VADUserStoppedSpeakingFrame(stop_secs=0.2, timestamp=clock.time())))
        await observer.on_push_frame(Push(VADUserStartedSpeakingFrame()))  # they went on talking: not waiting
        await observer.on_push_frame(Push(BotStartedSpeakingFrame()))

    asyncio.run(go())
    assert len(waits) == 1 and 1.9 < waits[0] < 2.2


def test_a_full_process_refuses_the_next_call_and_takes_one_after_a_call_ends():
    from voice.bot import Slots

    slots = Slots(2)
    assert slots.take() and slots.take() and not slots.take()
    slots.give_back()
    assert slots.take()


def test_the_dial_limit_follows_the_bot_capacity(monkeypatch):
    import importlib

    import journey.worker as worker

    monkeypatch.setenv("CALLS_PER_BOT", "20")
    monkeypatch.setenv("BOT_PROCESSES", "3")
    monkeypatch.delenv("DIAL_LIMIT", raising=False)
    assert importlib.reload(worker).DIAL_LIMIT == 60
    monkeypatch.delenv("BOT_PROCESSES")
    importlib.reload(worker)


# --- Dead air: never leave a borrower on a silent line ---

class _Task:
    def __init__(self):
        self.queued, self.cancelled = [], False

    async def queue_frames(self, frames):
        self.queued += frames

    async def cancel(self):
        self.cancelled = True


class _Push:
    def __init__(self, frame):
        self.frame = frame


def test_dead_air_apologises_then_hangs_up_if_the_apology_cant_be_heard():
    from pipecat.frames.frames import TTSSpeakFrame, VADUserStoppedSpeakingFrame

    from voice.bot import DeadAirWatchdog

    backend, task = Backend(demo_account(), enforce=True), _Task()
    dog = DeadAirWatchdog(backend, task, dead_air=10, grace=5)

    async def go():
        await dog.on_push_frame(_Push(VADUserStoppedSpeakingFrame(stop_secs=0.2)))
        start = clock.time()
        assert await dog.check(start + 5) is None                  # still within normal waiting
        assert await dog.check(start + 11) == "apologised"         # nothing came back: code speaks
        assert backend.outcome == "SYSTEM_FAILURE" and isinstance(task.queued[0], TTSSpeakFrame)
        assert await dog.check(start + 17) == "hung_up" and task.cancelled  # TTS is dead too

    import time as clock
    asyncio.run(go())


def test_no_dead_air_when_the_bot_answers_or_the_caller_keeps_talking():
    from pipecat.frames.frames import BotStartedSpeakingFrame, VADUserStartedSpeakingFrame, VADUserStoppedSpeakingFrame

    from voice.bot import DeadAirWatchdog

    backend, task = Backend(demo_account(), enforce=True), _Task()
    dog = DeadAirWatchdog(backend, task, dead_air=10, grace=5)

    async def go():
        import time as clock
        await dog.on_push_frame(_Push(VADUserStoppedSpeakingFrame(stop_secs=0.2)))
        await dog.on_push_frame(_Push(BotStartedSpeakingFrame()))
        assert await dog.check(clock.time() + 30) is None
        await dog.on_push_frame(_Push(VADUserStoppedSpeakingFrame(stop_secs=0.2)))
        await dog.on_push_frame(_Push(VADUserStartedSpeakingFrame()))  # still talking: never cut in
        assert await dog.check(clock.time() + 30) is None and not task.queued

    asyncio.run(go())


def test_dead_air_keeps_counting_when_the_borrower_says_hello_again():
    from pipecat.frames.frames import VADUserStartedSpeakingFrame, VADUserStoppedSpeakingFrame

    from voice.bot import DeadAirWatchdog

    backend, task = Backend(demo_account(), enforce=True), _Task()
    dog = DeadAirWatchdog(backend, task, dead_air=10, grace=5)

    async def go():
        import time as clock
        start = clock.time()
        await dog.on_push_frame(_Push(VADUserStoppedSpeakingFrame(stop_secs=0.2)))   # "...by Friday."
        await dog.on_push_frame(_Push(VADUserStartedSpeakingFrame()))                # "Hello?"
        await dog.on_push_frame(_Push(VADUserStoppedSpeakingFrame(stop_secs=0.2)))
        assert await dog.check(start + 2) is None
        dog._last_stop = start + 6  # the last "hello?" ended 6 s in
        assert await dog.check(start + 11) == "apologised"  # 11 s since the first pause, quiet for 5 s

    asyncio.run(go())
