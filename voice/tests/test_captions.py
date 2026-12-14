"""Exercise the worker's caption and interruption paths with the pinned SDK."""

import importlib.util
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

if importlib.util.find_spec("livekit") is None:
    raise unittest.SkipTest("Run just test-voice for the pinned LiveKit SDK")

from livekit import rtc
from livekit.agents.voice import io

from agent import FrontAgent, enable_early_captions


class Speaker(io.AudioOutput):
    def __init__(self):
        super().__init__(label="speaker", capabilities=io.AudioOutputCapabilities(pause=False))

    async def capture_frame(self, frame):
        await super().capture_frame(frame)

    def flush(self):
        super().flush()

    def clear_buffer(self):
        self.on_playback_finished(playback_position=0, interrupted=True)


class CaptionTest(unittest.IsolatedAsyncioTestCase):
    async def test_interruption_without_a_history_item_is_reported_once(self):
        agent = SimpleNamespace(
            _last_speech=SimpleNamespace(interrupted=True, chat_items=[]),
            _sms_consent=False,
            _voice_card="card",
        )
        context = SimpleNamespace(items=[])
        with patch("agent.consult_envelope", side_effect=RuntimeError("stop before HTTP")) as build:
            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError, "stop before HTTP"):
                    await anext(FrontAgent._backend_text(agent, "go on", "id", context))
        self.assertIn("interrupted", build.call_args_list[0].kwargs["summary"])
        self.assertEqual(build.call_args_list[1].kwargs["summary"], "")

    async def test_preview_precedes_audio_and_does_not_count_as_played(self):
        output = io.AgentOutput(Mock(), Mock(), Mock())
        speaker = Speaker()
        room = Mock(spec=io.TextOutput)
        output.audio = speaker
        output.transcription = room
        playback = enable_early_captions(output)
        self.addAsyncCleanup(playback.aclose)

        await output.transcription.capture_text("Hello")
        room.capture_text.assert_awaited_once_with("Hello")
        await output.transcription.capture_text(" there.")
        output.transcription.flush()
        self.assertEqual(room.capture_text.await_args_list, [call("Hello"), call(" there.")])
        room.flush.assert_called_once()
        self.assertEqual(speaker.captured_playout_segments, 0)

        frame = rtc.AudioFrame.create(24000, 1, 480)
        await output.audio.capture_frame(frame)
        output.audio.flush()
        speaker.on_playback_started(created_at=time.time())
        output.audio.clear_buffer()
        cutoff = await output.audio.wait_for_playout()
        self.assertTrue(cutoff.interrupted)
        self.assertEqual(cutoff.synchronized_transcript, "")

        # The next utterance completes normally, with no text from the interruption.
        await output.transcription.capture_text("Next reply.")
        output.transcription.flush()
        await output.audio.capture_frame(frame)
        output.audio.flush()
        speaker.on_playback_started(created_at=time.time())
        speaker.on_playback_finished(playback_position=frame.duration, interrupted=False)
        completed = await output.audio.wait_for_playout()
        self.assertEqual(completed.synchronized_transcript, "Next reply.")
        self.assertEqual(room.capture_text.await_count, 3)
