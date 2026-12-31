"""Pipecat adapter for the unified PSTN transport (the only call path).

Replaces the legacy brain stage (``LLMBridgeProcessor`` → silent_mode /
fast_brain / bg_task_runner, Slack-keyed threads) with a processor that does
nothing but carry words: final transcripts become body-mode turns in the
caller's own task via ``/api/calls``; Neo's replies in that task are pushed
downstream as ``TTSSpeakFrame``. All of the call logic lives in
``neo.channels.voice.pstn.CallSession`` (pure asyncio, unit-tested); this
class only maps frames onto it.
"""
from __future__ import annotations

import sys
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parent.parent.parent.parent)
if _ROOT not in sys.path:
    sys.path.append(_ROOT)

from pipecat.frames.frames import (  # noqa: E402
    CancelFrame,
    EndFrame,
    Frame,
    StartFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor  # noqa: E402

from neo.channels.voice import pstn  # noqa: E402


class PstnBridgeProcessor(FrameProcessor):
    def __init__(self, session: dict, *, client=None, coalesce_sec: float = 1.0,
                 poll_sec: float = 1.0):
        super().__init__()
        self.call = pstn.CallSession(session, self._speak, client=client,
                                     coalesce_sec=coalesce_sec, poll_sec=poll_sec)

    async def _speak(self, text: str) -> None:
        await self.push_frame(TTSSpeakFrame(text), FrameDirection.DOWNSTREAM)

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, TranscriptionFrame):
            # The caller's words go to the thread, not to TTS.
            self.call.on_transcript(frame.text)
            return
        await self.push_frame(frame, direction)
        if isinstance(frame, StartFrame):
            self.call.start()
        elif isinstance(frame, (EndFrame, CancelFrame)):
            await self.call.close("hangup")
