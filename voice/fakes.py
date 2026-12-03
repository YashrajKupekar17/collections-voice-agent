"""Speech services for load tests (VOICE_STACK=fake): measured latencies, no provider calls.

FakeTTS waits a first-audio time drawn from what P10 measured on Deepgram TTS from India (p50 ~0.44 s,
p95 ~0.78 s), then returns as much audio as the sentence takes to say, faster than real time like a real TTS.
PassThroughSTT does nothing: the load test injects each line's transcript the measured ~0.22 s after the caller
stops (voice/loadtest.py), while the real audio still goes through Silero VAD and Smart Turn.
"""

import asyncio
import math
import os
import random

from pipecat.frames.frames import TTSAudioRawFrame
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.services.settings import TTSSettings
from pipecat.services.tts_service import TTSService
from pipecat.transcriptions.language import Language

RATE = 24000
CHARS_PER_SEC = 15          # ordinary speaking speed
FIRST_AUDIO = (0.44, 0.78)  # p50, p95 seconds


def lognormal(p50, p95):
    return random.lognormvariate(math.log(p50), math.log(p95 / p50) / 1.645)


class FakeTTS(TTSService):
    """FAKE_TTS_FAIL_AFTER=n: after n sentences it goes silent, no audio and no error, as a dropped websocket
    does (P13 chaos)."""

    def __init__(self, **kwargs):
        super().__init__(push_start_frame=True, push_stop_frames=True, sample_rate=RATE,
                         settings=TTSSettings(model=None, voice=None, language=Language.EN), **kwargs)

    def can_generate_metrics(self):
        return True

    async def run_tts(self, text, context_id):
        self._spoken = getattr(self, "_spoken", 0) + 1
        fail_after = os.environ.get("FAKE_TTS_FAIL_AFTER")
        if fail_after and self._spoken > int(fail_after):
            await asyncio.sleep(3600)  # dead: nothing comes back
        await asyncio.sleep(lognormal(*FIRST_AUDIO))
        await self.stop_ttfb_metrics()
        chunk = b"\x01\x00" * (RATE // 50)  # 20 ms of near-silence
        for _ in range(max(1, int(len(text) / CHARS_PER_SEC * 50))):
            yield TTSAudioRawFrame(audio=chunk, sample_rate=RATE, num_channels=1, context_id=context_id)


class PassThroughSTT(FrameProcessor):
    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)
