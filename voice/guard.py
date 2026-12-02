"""Checkpoint 5 on a live call: check each sentence of the LLM's reply before the caller hears it.

ReplyGuard sits between the LLM and TTS and runs the code check (compliance/output.py) on each sentence.
With the model check on (compliance/review.py), a sentence that passes code goes to TTS straight away while
the model reviews it, and ReviewGate, after TTS, holds that sentence's audio until the verdict: the review
and the synthesis run at the same time, so the caller waits for the slower of the two, not both.
"""

import asyncio
import re
from dataclasses import dataclass

from loguru import logger
from pipecat.frames.frames import (
    DataFrame,
    EndWorkerFrame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    SystemFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from compliance.input import distressed_async
from compliance import review
from compliance.output import blocked_note, sentences
from policy.search import with_policy

COMPLETE = re.compile(r"^(.*[.!?])\s+(.*)$", re.S)  # everything up to the last sentence end, and the rest


def split_complete(buffer):
    """Returns (complete sentences, unfinished tail). A sentence is complete once whitespace follows its end."""
    m = COMPLETE.match(buffer)
    return (m.group(1), m.group(2)) if m else ("", buffer)


class InputGuard(FrameProcessor):
    """Checkpoint 3 on a live call: sits after STT and adds a note to the context when the caller
    says something the agent must act on (distress, stop calling). Also fills the policy slot."""

    def __init__(self, backend, context, moderation=None):
        super().__init__()
        self._backend = backend
        self._context = context
        self._moderation = moderation  # AsyncOpenAI client: scores indirect distress beside the regex

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if isinstance(frame, TranscriptionFrame):
            for note in self._backend.hear(frame.text):
                logger.warning(f"caller signal: {note[:60]}")
                self._context.add_message({"role": "system", "content": note})
            if self._moderation and "distress" not in self._backend.signals:
                # Not awaited: the reply isn't held for it (~200 ms). If it flags, the output check blocks money
                # talk from that moment and the note reaches the model's next turn.
                asyncio.create_task(self._moderate(frame.text))
            # Policy retrieval, ~15 ms locally (evals/run_rag.py): run on the final transcript, before the LLM.
            note = self._backend.consult(frame.text)
            self._context.set_messages(with_policy(self._context.get_messages(), note))
            if self._backend.policy:
                logger.info(f"policy clauses: {[c['id'] for c in self._backend.policy]}")
        await self.push_frame(frame, direction)


    async def _moderate(self, text):
        try:
            if await distressed_async(self._moderation, text):
                for note in self._backend.flag("distress"):
                    logger.warning("caller signal (moderation model): distress")
                    self._context.add_message({"role": "system", "content": note})
        except Exception as e:  # the regex still runs; a moderation outage must not break the call
            logger.warning(f"moderation check failed: {e}")


@dataclass
class SentenceStart(DataFrame):
    """Marks where one checked sentence begins on its way through TTS (ReviewGate)."""
    n: int = 0


@dataclass
class SentenceEnd(DataFrame):
    n: int = 0


class ReviewGate(FrameProcessor):
    """After TTS: holds each sentence's audio until its model check passes, and keeps everything in order.

    Each sentence reaches TTS as its own TTSSpeakFrame between SentenceStart and SentenceEnd. TTS finishes one
    speak frame before taking the next, so the markers arrive around exactly that sentence's audio (checked:
    markers around plain LLM text are not kept in place). A sentence plays once it and every sentence before
    it have passed; it streams as soon as it passes, without waiting for its last audio. A blocked sentence
    and every sentence after it are dropped; other frames (code's own lines, end-of-reply frames) keep their
    place in the queue. on_release(text) is called for each sentence that plays, in order."""

    def __init__(self, on_release=None):
        super().__init__()
        self._on_release = on_release or (lambda text: None)
        self._count = 0
        self._texts = {}
        self._verdicts = {}   # n -> None (pending), True (pass), False (blocked)
        self._queue = []      # {"n", "frames", "done"} for a sentence, or {"frame"} for anything else
        self._window = None   # the sentence whose audio is arriving now
        self._lock = asyncio.Lock()

    def open(self, text):
        n = self._count
        self._count += 1
        self._texts[n], self._verdicts[n] = text, None
        return n

    async def resolve(self, n, ok):
        async with self._lock:
            if self._verdicts.get(n, "gone") is not None:
                return  # already settled, or dropped by a block or an interruption
            self._verdicts[n] = ok
            if not ok:  # drop it and every later sentence; other frames stay
                self._queue = [i for i in self._queue if not ("n" in i and i["n"] >= n)]
                for i in list(self._verdicts):
                    if i >= n:
                        self._verdicts.pop(i)
                if self._window and self._window["n"] >= n:
                    self._window = {"n": -1, "frames": [], "done": False, "discard": True}
            await self._release()

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if direction == FrameDirection.UPSTREAM or isinstance(frame, SystemFrame):
            if isinstance(frame, InterruptionFrame):
                async with self._lock:  # the caller spoke over the bot: nothing queued will be played
                    self._queue, self._window, self._verdicts = [], None, {}
            await self.push_frame(frame, direction)
            return
        async with self._lock:
            if isinstance(frame, SentenceStart):
                self._window = {"n": frame.n, "frames": [], "done": False}
                if frame.n in self._verdicts:
                    self._queue.append(self._window)
                else:  # dropped before its audio arrived
                    self._window["discard"] = True
            elif isinstance(frame, SentenceEnd):
                if self._window:
                    self._window["done"] = True
                self._window = None
            elif self._window is not None:
                if not self._window.get("discard"):
                    self._window["frames"].append(frame)
            else:
                self._queue.append({"frame": frame, "direction": direction})
            await self._release()

    async def _release(self):
        """Plays from the front of the queue while it can. Called with the lock held."""
        while self._queue:
            head = self._queue[0]
            if "frame" in head:
                self._queue.pop(0)
                await self.push_frame(head["frame"], head["direction"])
                continue
            if not self._verdicts.get(head["n"]):  # pending
                return
            if not head.get("released"):
                head["released"] = True
                self._on_release(self._texts.pop(head["n"], ""))
            frames, head["frames"] = head["frames"], []
            for f in frames:
                await self.push_frame(f)
            if not head["done"]:
                return  # passed but still arriving: later frames are released as they come
            self._queue.pop(0)


class ReplyGuard(FrameProcessor):
    """After a blocked sentence the rest of that reply is dropped and the safe line is spoken instead.
    With a gate and a client, sentences that pass code are also reviewed by the model (see the module doc)."""

    def __init__(self, backend, context, gate=None, client=None):
        super().__init__()
        self._backend = backend
        self._context = context
        self._gate = gate if (gate and client and review.ENABLED) else None
        self._client = client
        self._buffer = ""
        self._dropping = False

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if direction != FrameDirection.DOWNSTREAM:
            await self.push_frame(frame, direction)
            return
        if isinstance(frame, (InterruptionFrame, LLMFullResponseStartFrame)):
            self._buffer, self._dropping = "", False
        elif isinstance(frame, LLMTextFrame):
            if not self._dropping:
                self._buffer += frame.text
                done, self._buffer = split_complete(self._buffer)
                if done:
                    await self._check(done)
            return
        elif isinstance(frame, LLMFullResponseEndFrame):
            if self._buffer.strip() and not self._dropping:
                await self._check(self._buffer)
            self._buffer = ""
        await self.push_frame(frame, direction)

    async def _check(self, text):
        for sentence in sentences(text):
            broken = self._backend.check(sentence, record=not self._gate)
            if not broken and not self._gate:
                await self.push_frame(LLMTextFrame(sentence + " "))
                continue
            if not broken:  # to TTS now; the gate holds its audio until the model check is back
                n = self._gate.open(sentence)
                await self.push_frame(SentenceStart(n=n))
                await self.push_frame(TTSSpeakFrame(sentence))
                await self.push_frame(SentenceEnd(n=n))
                self.create_task(self._review(n, sentence, self._backend.review_context()), f"review-{n}")
                continue
            await self._block(sentence, broken)
            return

    async def _review(self, n, sentence, context):
        try:
            await self._review_one(n, sentence, context)
        except Exception as e:  # never leave the gate waiting: that would silence the bot
            logger.error(f"model check crashed ({e}); spoken on the code check")
            self._backend.review_failures += 1
            await self._gate.resolve(n, True)

    async def _review_one(self, n, sentence, context):
        broken, secs, error = await review.review_async(self._client, sentence, **context)
        if error:  # failed open: the code check passed it
            self._backend.review_failures += 1
            logger.warning(f"model check failed ({error}) after {secs:.2f}s; spoken on the code check")
        if not broken:
            await self._gate.resolve(n, True)
            return
        await self._gate.resolve(n, False)
        self._dropping = True
        await self._block(sentence, broken)

    async def _block(self, sentence, broken):
        self._dropping = True
        logger.warning(f"blocked before speaking {broken}: {sentence!r}")
        line = self._backend.block(sentence, broken)
        self._context.add_message({"role": "system", "content": blocked_note(broken, line)})
        # With the gate, a block can land after the model's reply has ended: code's line goes as its own speech.
        await self.push_frame(TTSSpeakFrame(line) if self._gate else LLMTextFrame(line))
        if self._backend.ended:
            await self.push_frame(EndWorkerFrame())
