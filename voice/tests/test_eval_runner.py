"""Offline tests for remote scripted caller capture."""

import asyncio
import hashlib
import json
import os
import struct
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evals import runner
from evals.runner import CaptureDependencies, capture_script
from evals.scenarios import QuestionSpec, SCENARIOS, TurnExpectation


TEST_VOICE_ENV = {
    "LIVEKIT_API_KEY": "key",
    "LIVEKIT_API_SECRET": "secret",
    "MENTAT_VOICE_TOKEN": "test-issued.header.signature",
    "LIVEKIT_URL": "wss://test-livekit.invalid",
}


def pcm_windows(*levels, sample_rate=24000, channels=1):
    """Encode PCM levels as 20 ms signed Int16 windows."""
    samples_per_window = sample_rate // 50 * channels
    values = [level for level in levels for _ in range(samples_per_window)]
    return struct.pack(f"<{len(values)}h", *values)


RENDERED_PCM_TEXT = {}


def scripted_yes_judge():
    from evals.judge import ScriptedJudge

    return ScriptedJudge({
        question_id: 1.0
        for question_id in (
            "action_completed", "timer_duration", "alarm_time", "place_named",
            "sms_recipient", "sms_body", "sms_confirmation", "sms_sent",
            "required_1", "rejected_1", "alice_donor", "alice_father",
            "alice_wealth", "spanish_switch", "interpreter_turn",
        )
    })


@contextmanager
def _run_context(stack):
    yield stack


def _batch_for(stack):
    class Batch:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def run(self, _run_id):
            return _run_context(stack)

    return Batch()


def rendered_pcm(text, seconds_per_character=0.2):
    """Return deterministic mono PCM with a realistic duration for a scripted line."""
    samples = int(len(text) * seconds_per_character * runner.RATE)
    marker = int.from_bytes(hashlib.sha256(text.encode()).digest()[:2], "little") % 30000 + 1
    pcm = struct.pack("<h", marker) * samples
    RENDERED_PCM_TEXT[pcm] = text
    return pcm


def rendered_aware_transcriber(transcribe):
    async def wrapped(http, pcm, sample_rate, channels, **options):
        if pcm in RENDERED_PCM_TEXT:
            return [{"start": 0.0, "end": 1.0, "text": RENDERED_PCM_TEXT[pcm]}]
        return await transcribe(http, pcm, sample_rate, channels, **options)

    return wrapped


class ScriptedSequenceJudge:
    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    def evaluate(self, reply, questions, *, context=""):
        from evals.judge import Verdict

        self.calls.append((reply, dict(questions), context))
        return {
            question_id: Verdict(question, float(self.answer(question_id, reply)))
            for question_id, question in questions.items()
        }


class Clock:
    def __init__(self):
        self.now = 10.0
        self.epoch = 1_700_000_000.0

    def monotonic(self):
        return self.now

    def wall_time(self):
        return self.epoch + (self.now - 10.0)

    async def sleep(self, seconds):
        self.now += seconds


class RunnerTests(unittest.IsolatedAsyncioTestCase):
    async def test_fake_phone_start_failure_is_named_capacity_evidence(self):
        with patch.object(runner.subprocess, "Popen", side_effect=OSError("process table full")):
            with self.assertRaises(runner.NamedCapacityFailure) as raised:
                await runner._run_remote_capture_with_fake_phone(
                    "private-room", ["Question"], room_close_after=None
                )
        self.assertEqual(
            raised.exception.capacity_failure,
            {"source": "fake phone start", "cause": "OSError: process table full"},
        )

    async def test_fake_phone_finishes_inside_the_caller_process_group(self):
        events = []

        class PhoneProcess:
            def __init__(self):
                self.returncode = None

            def poll(self):
                return self.returncode

            def terminate(self):
                events.append("terminate-phone")
                self.returncode = 0

            def kill(self):
                events.append("kill-phone")
                self.returncode = -9

            def wait(self, timeout=None):
                events.append(("wait-phone", timeout))
                return self.returncode

        process = PhoneProcess()

        async def capture(*_args, **_kwargs):
            events.append("capture-complete")
            return [{"turn": 1}]

        async def sleep(_seconds):
            events.append("phone-started")

        with (
            patch.object(runner.subprocess, "Popen", return_value=process) as popen,
            patch.object(runner, "run_remote_capture", capture),
            patch.object(runner.asyncio, "sleep", sleep),
        ):
            result = await runner._run_remote_capture_with_fake_phone(
                "private-room", ["Question"], room_close_after=None
            )

        self.assertEqual(result, [{"turn": 1}])
        self.assertNotIn("start_new_session", popen.call_args.kwargs)
        self.assertLess(events.index("capture-complete"), events.index("terminate-phone"))
        self.assertIn(("wait-phone", 5), events)

    async def test_capture_deadline_covers_extended_answer_window(self):
        self.assertGreaterEqual(
            runner.ANSWER_CAPTURE_DEADLINE_SECONDS,
            runner.caller.MAX_CAPTURE_SECONDS + 30.0,
        )

    async def test_multi_turn_trace_captures_before_speech_and_observes_room_deletion(self):
        clock = Clock()
        events = []
        room_presence = [True, False]

        class Source:
            async def capture_frame(self, frame):
                events.append("speech-frame")
                clock.now += 0.1

            async def wait_for_playout(self):
                events.append("playout")
                clock.now += 0.2

        class Room:
            remote_participants = {
                "agent": SimpleNamespace()
            }
            local_participant = SimpleNamespace(
                publish_track=lambda *_args, **_kwargs: asyncio.sleep(
                    0,
                    result=SimpleNamespace(wait_for_subscription=lambda: asyncio.sleep(0)),
                )
            )

            def on(self, event):
                self.callback_event = event
                return lambda callback: callback

            async def connect(self, *_args, **_kwargs):
                events.append("connect")

            async def disconnect(self):
                events.append("disconnect")

        class AccessToken:
            def __init__(self, *_args):
                pass

            def with_identity(self, _identity):
                return self

            def with_grants(self, _grants):
                return self

            def to_jwt(self):
                return "fake-token"

        class LiveKitAPI:
            def __init__(self, *_args, **_kwargs):
                self.room = self
                self.calls = 0

            async def list_rooms(self, _request):
                clock.now += 0.2
                present = room_presence[min(self.calls, len(room_presence) - 1)]
                self.calls += 1
                return SimpleNamespace(rooms=[SimpleNamespace(name="android-selected-room")] if present else [])

            async def aclose(self):
                pass

        class ContinuousCapture:
            def __init__(self, _queue, _ended=None):
                pass

            async def start(self):
                events.append("capture-start")

            async def result(self):
                events.append("capture-result")
                clock.now += 0.05
                return pcm_windows(0, 0, 0, 0, 0, 600, 600, *([0] * 18)), 24000, 1, clock.monotonic() + 0.1

        class AudioSource(Source):
            def __init__(self, *_args):
                pass

        class AudioFrame:
            def __init__(self, *_args):
                pass

        class LocalAudioTrack:
            @staticmethod
            def create_audio_track(*_args):
                return object()

        class RoomServiceRequest:
            def __init__(self, **kwargs):
                self.names = kwargs["names"]

        api = SimpleNamespace(
            AccessToken=AccessToken,
            VideoGrants=lambda **_kwargs: object(),
            LiveKitAPI=LiveKitAPI,
            ListRoomsRequest=RoomServiceRequest,
        )
        rtc = SimpleNamespace(
            Room=Room,
            AudioSource=AudioSource,
            AudioFrame=AudioFrame,
            LocalAudioTrack=LocalAudioTrack,
            TrackPublishOptions=lambda **_kwargs: object(),
            TrackSource=SimpleNamespace(SOURCE_MICROPHONE=1),
            ParticipantKind=SimpleNamespace(PARTICIPANT_KIND_AGENT=1),
        )

        async def tts(_http, text):
            events.append(f"tts:{text}")
            return rendered_pcm(text)

        async def transcribe(_http, pcm, _rate, _channels):
            self.assertTrue(pcm == pcm_windows(0, 0, 0, 0, 0, 600, 600, *([0] * 18)))
            return [{"start": 0.1, "end": 0.14, "text": "answer"}]

        dependencies = CaptureDependencies(
            api=api,
            rtc=rtc,
            http=object(),
            tts=tts,
            transcribe=rendered_aware_transcriber(transcribe),
            capture_factory=ContinuousCapture,
            monotonic=clock.monotonic,
            wall_time=clock.wall_time,
            sleep=clock.sleep,
        )

        async def speech_end(source):
            await source.wait_for_playout()
            return clock.monotonic()

        with (
            patch.dict(os.environ, TEST_VOICE_ENV),
            patch.object(runner.caller, "_speech_end_after_playout", speech_end),
        ):
            traces = await capture_script(
                "android-selected-room",
                ["First question@0::answer", "Second question@0::answer"],
                dependencies=dependencies,
                room_delete_deadline=1,
                poll_interval=0.1,
                room_close_after=2,
            )

        self.assertEqual(len(traces), 2)
        self.assertEqual([item["transcript"] for item in traces], ["answer", "answer"])
        for item in traces:
            self.assertAlmostEqual(
                item["speech_end_wall"],
                clock.epoch + (item["speech_end"] - 10.0),
            )
        self.assertTrue(all(item["speech_end"] < item["first_audio"] for item in traces))
        self.assertIsNone(traces[0]["room_deleted"])
        self.assertGreaterEqual(traces[1]["room_deleted"], traces[1]["speech_end"])
        self.assertEqual(traces[1]["room"], "android-selected-room")
        self.assertLess(events.index("capture-start"), events.index("speech-frame"))
        self.assertLess(events.index("playout"), events.index("capture-result"))
        self.assertEqual(events[-1], "disconnect")

    async def test_first_line_waits_for_subscription_and_fixed_settle_without_agent_metadata(self):
        dependencies = self.dependencies_for_failure("other")
        subscribed = asyncio.Event()
        wait_started = asyncio.Event()
        settle_started = asyncio.Event()
        release_settle = asyncio.Event()
        settle_durations = []
        events = []
        dependencies.rtc.Room.remote_participants = {"agent": SimpleNamespace()}

        class Publication:
            async def wait_for_subscription(self):
                wait_started.set()
                await subscribed.wait()
                events.append("subscription-ready")

        class Source:
            async def capture_frame(self, _frame):
                events.append("speech-frame")

            async def wait_for_playout(self):
                pass

        publication = Publication()
        dependencies.rtc.Room.local_participant = SimpleNamespace(
            publish_track=lambda *_args, **_kwargs: asyncio.sleep(0, result=publication)
        )
        dependencies.rtc.AudioSource = lambda *_args: Source()

        async def settle_sleep(seconds):
            settle_durations.append(seconds)
            settle_started.set()
            await release_settle.wait()

        dependencies = CaptureDependencies(**{
            **dependencies.__dict__, "sleep": settle_sleep,
        })

        async def speech_end(source):
            await source.wait_for_playout()
            return time.monotonic()

        with (
            patch.dict(os.environ, TEST_VOICE_ENV),
            patch.object(runner.caller, "_speech_end_after_playout", speech_end),
        ):
            task = asyncio.create_task(
                capture_script(
                    "android-selected-room",
                    ["First question@0::answer"],
                    dependencies=dependencies,
                    room_close_after=None,
                )
            )
            try:
                await asyncio.wait_for(wait_started.wait(), timeout=0.05)
                self.assertFalse(task.done())
                self.assertEqual(events, [])
                subscribed.set()
                await asyncio.wait_for(settle_started.wait(), timeout=0.05)
                self.assertEqual(events, ["subscription-ready"])
                self.assertEqual(settle_durations, [3.0])
                self.assertFalse(task.done())
                release_settle.set()
                await task
            finally:
                release_settle.set()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

        samples = len(rendered_pcm("First question")) // 2
        self.assertEqual(events[0], "subscription-ready")
        self.assertEqual(events[1:], ["speech-frame"] * (
            (samples + runner.FRAME_SAMPLES - 1) // runner.FRAME_SAMPLES
        ))

    @staticmethod
    def ramp_pcm(text, seconds):
        """Return mono PCM whose every sample differs, so offsets are observable."""
        samples = int(seconds * runner.RATE)
        pcm = struct.pack(f"<{samples}h", *(1 + index % 30000 for index in range(samples)))
        RENDERED_PCM_TEXT[pcm] = text
        return pcm

    @staticmethod
    def frames_in(pcm):
        samples = len(pcm) // 2
        return (samples + runner.FRAME_SAMPLES - 1) // runner.FRAME_SAMPLES

    def preconnect_dependencies(
        self, first_line_pcm, *, agent_after_sleeps=0, slow_io=False,
        buffer_error=None, live_error=None,
    ):
        """Fake rtc and clock whose room records the publish options, byte stream and live frames.

        The clock advances only by the caller's sleeps. Each sleep yields once per 10 ms
        live frame it spans, and each live frame yields once, so the live stream and the
        sleeps move in step the way real I/O does. slow_io also yields on each buffer write.
        buffer_error fails the first buffer write; live_error fails the first live frame
        sent after the buffer stream opens.
        """
        dependencies = self.dependencies_for_failure("other")
        clock = Clock()
        recorded = SimpleNamespace(
            events=[], options=[], streams=[], frames=[], sleeps=[], playout_ends=[],
            subscribed_at=None, stream_opened_at=None,
        )
        agent = SimpleNamespace(kind=1, identity="agent-worker-1")

        class Writer:
            def __init__(self, stream):
                self.stream = stream

            async def write(self, data):
                if buffer_error is not None:
                    raise buffer_error
                if slow_io:
                    await asyncio.sleep(0)
                self.stream["data"].extend(data)

            async def aclose(self):
                self.stream["closed"] = True
                recorded.events.append("stream-closed")

        async def stream_bytes(name, **kwargs):
            stream = {"name": name, "kwargs": kwargs, "data": bytearray(), "closed": False}
            recorded.streams.append(stream)
            recorded.stream_opened_at = clock.now
            recorded.events.append("stream-opened")
            return Writer(stream)

        async def wait_for_subscription():
            recorded.subscribed_at = clock.now
            recorded.events.append("subscribed")

        publication = SimpleNamespace(sid="TR_caller_mic", wait_for_subscription=wait_for_subscription)

        async def publish_track(_track, options):
            recorded.options.append(options)
            return publication

        participants = {} if agent_after_sleeps else {agent.identity: agent}
        dependencies.rtc.Room.remote_participants = participants
        dependencies.rtc.Room.local_participant = SimpleNamespace(
            publish_track=publish_track, stream_bytes=stream_bytes,
        )
        dependencies.rtc.TrackPublishOptions = lambda **kwargs: SimpleNamespace(**kwargs)
        dependencies.rtc.AudioFrame = lambda data, *_rest: SimpleNamespace(data=data)

        class Source:
            async def capture_frame(self, frame):
                if live_error is not None and "stream-opened" in recorded.events:
                    raise live_error
                recorded.events.append("frame")
                recorded.frames.append(frame.data)
                await asyncio.sleep(0)

            async def wait_for_playout(self):
                pass

        dependencies.rtc.AudioSource = lambda *_args: Source()

        async def sleep(seconds):
            recorded.sleeps.append(seconds)
            recorded.events.append(f"sleep {seconds}")
            clock.now += seconds
            if len(recorded.sleeps) == agent_after_sleeps:
                participants[agent.identity] = agent
                recorded.events.append("agent-joined")
            for _ in range(round(seconds * runner.RATE / runner.FRAME_SAMPLES)):
                await asyncio.sleep(0)

        async def tts(_http, text):
            if text.startswith("First"):
                return first_line_pcm
            return rendered_pcm(text)

        dependencies = CaptureDependencies(**{
            **dependencies.__dict__, "sleep": sleep, "tts": tts,
            "monotonic": clock.monotonic, "wall_time": clock.wall_time,
        })
        return dependencies, recorded

    @staticmethod
    def upsample_2x(pcm):
        """Double 24 kHz mono PCM to 48 kHz by repeating each sample."""
        return b"".join(pcm[index : index + 2] * 2 for index in range(0, len(pcm), 2))

    @staticmethod
    async def run_preconnect_capture(
        dependencies, recorded, *, preconnect_first_line, timing=(0.8, 0.2, 0.0),
    ):
        async def speech_end(source):
            recorded.playout_ends.append(len(recorded.frames))
            await source.wait_for_playout()
            return dependencies.monotonic()

        with (
            patch.dict(os.environ, TEST_VOICE_ENV),
            patch.object(runner.caller, "_speech_end_after_playout", speech_end),
        ):
            return await capture_script(
                "android-selected-room",
                ["First question@0::answer", "Second question@0::answer"],
                dependencies=dependencies,
                room_close_after=None,
                **({"preconnect_timing": timing} if preconnect_first_line else {}),
            )

    async def test_preconnect_first_line_streams_live_from_its_first_sample_before_the_agent_joins(self):
        first = self.ramp_pcm("First question", 2.0)
        dependencies, recorded = self.preconnect_dependencies(first, agent_after_sleeps=3)

        await self.run_preconnect_capture(dependencies, recorded, preconnect_first_line=True)

        self.assertLess(recorded.events.index("frame"), recorded.events.index("agent-joined"))
        self.assertEqual(recorded.frames[0], first[: runner.FRAME_SAMPLES * 2])
        first_frames = recorded.frames[: -self.frames_in(rendered_pcm("Second question"))]
        self.assertEqual(b"".join(first_frames)[: len(first)], first)

    async def test_preconnect_buffer_is_sent_after_agent_subscription_and_the_send_delay(self):
        first = self.ramp_pcm("First question", 2.0)
        dependencies, recorded = self.preconnect_dependencies(first, agent_after_sleeps=3)

        traces = await self.run_preconnect_capture(dependencies, recorded, preconnect_first_line=True)

        self.assertTrue(recorded.options[0].preconnect_buffer)
        self.assertEqual(len(recorded.streams), 1)
        stream = recorded.streams[0]
        self.assertEqual(stream["kwargs"], {
            "mime_type": "audio/pcm",
            "topic": "lk.agent.pre-connect-audio-buffer",
            "destination_identities": ["agent-worker-1"],
            "attributes": {"trackId": "TR_caller_mic", "sampleRate": "48000", "channels": "1"},
        })
        # Three 0.2 s polls bring the agent in 0.6 s after the first sample.
        # The buffer records 0.8 s past subscription, 1.4 s from the first sample, and its
        # stream opens 0.2 s after recording stops.
        send_samples = round(1.4 * runner.RATE)
        self.assertEqual(bytes(stream["data"]), self.upsample_2x(first[: send_samples * 2]))
        self.assertEqual(len(stream["data"]), 4 * send_samples)
        self.assertTrue(stream["closed"])
        self.assertLess(recorded.events.index("agent-joined"), recorded.events.index("subscribed"))
        self.assertLess(recorded.events.index("subscribed"), recorded.events.index("stream-opened"))
        self.assertEqual(recorded.sleeps[-2:], [0.8, 0.2])
        self.assertAlmostEqual(recorded.subscribed_at, 10.6)
        self.assertAlmostEqual(recorded.stream_opened_at - recorded.subscribed_at, 1.0)
        self.assertAlmostEqual(
            traces[0]["preconnect"]["buffer_seconds"],
            len(stream["data"]) / (runner.PRECONNECT_SAMPLE_RATE * 2),
        )
        self.assertAlmostEqual(traces[0]["preconnect"]["buffer_seconds"], 1.4)
        self.assertAlmostEqual(traces[0]["preconnect"]["repeat_seconds"], 0.8)
        self.assertAlmostEqual(traces[0]["preconnect"]["send_lag_seconds"], 0.2)
        self.assertAlmostEqual(traces[0]["preconnect"]["lead_seconds"], 0.0)
        self.assertEqual(
            set(traces[0]["preconnect"]),
            {"buffer_seconds", "repeat_seconds", "send_lag_seconds", "lead_seconds"},
        )
        self.assertNotIn("preconnect", traces[1])
        second = b"".join(recorded.frames[-self.frames_in(rendered_pcm("Second question")):])
        self.assertEqual(second, rendered_pcm("Second question"))

    async def test_slow_send_opens_the_buffer_stream_after_its_send_lag_and_keeps_live_audio(self):
        first = self.ramp_pcm("First question", 2.0)
        dependencies, recorded = self.preconnect_dependencies(first, agent_after_sleeps=3)

        traces = await self.run_preconnect_capture(
            dependencies, recorded, preconnect_first_line=True, timing=(0.8, 1.5, 0.0),
        )

        self.assertEqual(recorded.sleeps[-2:], [0.8, 1.5])
        self.assertAlmostEqual(recorded.stream_opened_at - recorded.subscribed_at, 2.3)
        self.assertAlmostEqual(traces[0]["preconnect"]["buffer_seconds"], 1.4)
        self.assertAlmostEqual(traces[0]["preconnect"]["send_lag_seconds"], 1.5)
        send_samples = round(1.4 * runner.RATE)
        self.assertEqual(
            bytes(recorded.streams[0]["data"]), self.upsample_2x(first[: send_samples * 2]),
        )
        first_frames = recorded.frames[: -self.frames_in(rendered_pcm("Second question"))]
        self.assertEqual(b"".join(first_frames)[: len(first)], first)

    async def test_preconnect_lead_buffer_starts_at_the_line_and_runs_lead_plus_live_time(self):
        first = self.ramp_pcm("First question", 2.0)
        dependencies, recorded = self.preconnect_dependencies(first, agent_after_sleeps=3)

        traces = await self.run_preconnect_capture(
            dependencies, recorded, preconnect_first_line=True, timing=(0.8, 0.2, 0.15),
        )

        # The buffer starts at the line's first sample and records the 0.15 s lead, then the
        # 1.4 s of live time from the first sample to recording stop.
        send_samples = round(0.15 * runner.RATE) + round(1.4 * runner.RATE)
        self.assertEqual(
            bytes(recorded.streams[0]["data"]), self.upsample_2x(first[: send_samples * 2]),
        )
        self.assertAlmostEqual(traces[0]["preconnect"]["buffer_seconds"], 1.55)
        self.assertAlmostEqual(traces[0]["preconnect"]["lead_seconds"], 0.15)
        self.assertAlmostEqual(traces[0]["preconnect"]["repeat_seconds"], 0.8)
        self.assertAlmostEqual(traces[0]["preconnect"]["send_lag_seconds"], 0.2)

    async def test_preconnect_lead_live_track_starts_the_line_at_the_lead_offset(self):
        first = self.ramp_pcm("First question", 2.0)
        dependencies, recorded = self.preconnect_dependencies(first, agent_after_sleeps=3)

        traces = await self.run_preconnect_capture(
            dependencies, recorded, preconnect_first_line=True, timing=(0.8, 0.2, 0.15),
        )

        lead = first[round(0.15 * runner.RATE) * 2 :]
        self.assertEqual(recorded.frames[0], lead[: runner.FRAME_SAMPLES * 2])
        first_frames = recorded.frames[: -self.frames_in(rendered_pcm("Second question"))]
        self.assertEqual(b"".join(first_frames)[: len(lead)], lead)
        self.assertEqual(recorded.playout_ends[0], self.frames_in(lead))
        self.assertAlmostEqual(traces[0]["preconnect"]["buffer_seconds"], 1.55)

    async def test_preconnect_lead_slow_send_keeps_the_send_lag_and_the_lead_in_the_buffer(self):
        first = self.ramp_pcm("First question", 2.0)
        dependencies, recorded = self.preconnect_dependencies(first, agent_after_sleeps=3)

        traces = await self.run_preconnect_capture(
            dependencies, recorded, preconnect_first_line=True, timing=(0.8, 1.5, 0.7),
        )

        self.assertEqual(recorded.sleeps[-2:], [0.8, 1.5])
        self.assertAlmostEqual(recorded.stream_opened_at - recorded.subscribed_at, 2.3)
        self.assertAlmostEqual(traces[0]["preconnect"]["buffer_seconds"], 2.1)
        self.assertAlmostEqual(traces[0]["preconnect"]["lead_seconds"], 0.7)
        # The 2.1 s buffer runs past the 2.0 s line, so its tail is silence.
        send_samples = round(0.7 * runner.RATE) + round(1.4 * runner.RATE)
        mic = first + bytes(send_samples * 2 - len(first))
        self.assertEqual(bytes(recorded.streams[0]["data"]), self.upsample_2x(mic))
        lead = first[round(0.7 * runner.RATE) * 2 :]
        first_frames = recorded.frames[: -self.frames_in(rendered_pcm("Second question"))]
        self.assertEqual(b"".join(first_frames)[: len(lead)], lead)

    async def test_preconnect_live_track_holds_silence_after_the_line_until_the_buffer_is_sent(self):
        first = self.ramp_pcm("First question", 2.0)
        dependencies, recorded = self.preconnect_dependencies(first, agent_after_sleeps=15)

        traces = await self.run_preconnect_capture(dependencies, recorded, preconnect_first_line=True)

        # Fifteen 0.2 s polls put the agent in at 3.0 s, and the buffer records 0.8 s more:
        # 3.8 s of mic audio, 1.8 s past the line.
        send_samples = round(3.8 * runner.RATE)
        mic = first + bytes(send_samples * 2 - len(first))
        self.assertEqual(bytes(recorded.streams[0]["data"]), self.upsample_2x(mic))
        self.assertAlmostEqual(traces[0]["preconnect"]["buffer_seconds"], 3.8)
        first_frames = recorded.frames[: -self.frames_in(rendered_pcm("Second question"))]
        live = b"".join(first_frames)
        self.assertEqual(live[: len(first)], first)
        self.assertGreater(len(live), len(first))
        self.assertEqual(live[len(first) :], bytes(len(live) - len(first)))

    async def test_preconnect_buffer_shorter_than_the_send_time_is_the_line_then_silence(self):
        first = self.ramp_pcm("First question", 0.8)
        dependencies, recorded = self.preconnect_dependencies(first, agent_after_sleeps=3)

        traces = await self.run_preconnect_capture(dependencies, recorded, preconnect_first_line=True)

        send_samples = round(1.4 * runner.RATE)
        mic = first + bytes(send_samples * 2 - len(first))
        self.assertEqual(bytes(recorded.streams[0]["data"]), self.upsample_2x(mic))
        self.assertAlmostEqual(traces[0]["preconnect"]["buffer_seconds"], 1.4)

    async def test_preconnect_speech_end_is_the_end_of_line_one_playout_before_any_silence(self):
        first = self.ramp_pcm("First question", 2.0)
        dependencies, recorded = self.preconnect_dependencies(first, agent_after_sleeps=3)

        await self.run_preconnect_capture(dependencies, recorded, preconnect_first_line=True)

        self.assertEqual(recorded.playout_ends[0], self.frames_in(first))

    async def test_preconnect_live_head_streams_while_the_buffer_writes_are_in_flight(self):
        first = self.ramp_pcm("First question", 2.0)
        dependencies, recorded = self.preconnect_dependencies(
            first, agent_after_sleeps=3, slow_io=True,
        )

        await self.run_preconnect_capture(dependencies, recorded, preconnect_first_line=True)

        opened = recorded.events.index("stream-opened")
        closed = recorded.events.index("stream-closed")
        self.assertIn("frame", recorded.events[opened:closed])
        send_samples = round(1.4 * runner.RATE)
        self.assertEqual(
            bytes(recorded.streams[0]["data"]), self.upsample_2x(first[: send_samples * 2]),
        )

    async def test_preconnect_buffer_failure_fails_the_capture_and_leaves_no_task_running(self):
        first = self.ramp_pcm("First question", 2.0)
        dependencies, recorded = self.preconnect_dependencies(
            first, slow_io=True, buffer_error=RuntimeError("buffer write broke"),
        )

        with self.assertRaisesRegex(RuntimeError, "buffer write broke"):
            await self.run_preconnect_capture(dependencies, recorded, preconnect_first_line=True)

        self.assertEqual(self.other_tasks(), [])

    async def test_preconnect_live_push_failure_fails_the_capture_and_leaves_no_task_running(self):
        first = self.ramp_pcm("First question", 2.0)
        dependencies, recorded = self.preconnect_dependencies(
            first, slow_io=True, live_error=RuntimeError("live frame broke"),
        )

        with self.assertRaisesRegex(RuntimeError, "live frame broke"):
            await self.run_preconnect_capture(dependencies, recorded, preconnect_first_line=True)

        self.assertEqual(self.other_tasks(), [])

    @staticmethod
    def other_tasks():
        current = asyncio.current_task()
        return [task for task in asyncio.all_tasks() if task is not current and not task.done()]

    async def test_preconnect_first_line_waits_for_the_agent_participant(self):
        first = self.ramp_pcm("First question", 2.0)
        dependencies, recorded = self.preconnect_dependencies(first, agent_after_sleeps=2)

        await self.run_preconnect_capture(dependencies, recorded, preconnect_first_line=True)

        self.assertEqual(len(recorded.streams), 1)
        self.assertEqual(
            recorded.streams[0]["kwargs"]["destination_identities"], ["agent-worker-1"]
        )
        self.assertNotIn(runner.caller.MICROPHONE_SETTLE_SECONDS, recorded.sleeps)

    async def test_without_preconnect_first_line_the_whole_line_streams_live_after_the_settle(self):
        first = self.ramp_pcm("First question", 2.0)
        dependencies, recorded = self.preconnect_dependencies(first)

        traces = await self.run_preconnect_capture(dependencies, recorded, preconnect_first_line=False)

        self.assertFalse(getattr(recorded.options[0], "preconnect_buffer", False))
        self.assertEqual(recorded.streams, [])
        self.assertIn(runner.caller.MICROPHONE_SETTLE_SECONDS, recorded.sleeps)
        first_frames = recorded.frames[: -self.frames_in(rendered_pcm("Second question"))]
        self.assertEqual(b"".join(first_frames), first)
        self.assertTrue(all("preconnect" not in trace for trace in traces))

    async def test_cli_flag_reaches_capture_script_through_every_capture_entry(self):
        self.assertEqual(
            runner._parse_arguments(
                [
                    "--preconnect-first-line", "0.8:0.2:0.15",
                    "android-selected-room", "First@0::answer",
                ]
            ),
            ("android-selected-room", ["First@0::answer"], 1, {}, (0.8, 0.2, 0.15), None),
        )
        self.assertIsNone(
            runner._parse_arguments(["android-selected-room", "First@0::answer"])[4],
        )
        for value in (
            "0.8", "0.8:0.2", "x:0.2:0.15", "0.8:x:0.15", "0.8:0.2:x", "-0.1:0.2:0.15",
            "0.8:-1:0.15", "0.8:0.2:-0.1", "nan:0.2:0.15", "0.8:inf:0.15", "0.8:0.2:nan",
            "0.8:0.2:inf", "0.8:0.2:0.15:0.3",
        ):
            with (
                self.subTest(value=value),
                patch("sys.stderr"),
                self.assertRaises(SystemExit) as raised,
            ):
                runner._parse_arguments(
                    ["--preconnect-first-line", value, "android-selected-room", "First@0::answer"]
                )
            self.assertEqual(raised.exception.code, 2)
        calls = []

        async def capture(room, steps, **options):
            calls.append((room, steps, options))
            return []

        for arguments, expected in (
            (
                ["--preconnect-first-line", "0.8:1.5:0.7"],
                {"room_close_after": 1, "preconnect_timing": (0.8, 1.5, 0.7)},
            ),
            ([], {"room_close_after": 1}),
        ):
            with (
                self.subTest(arguments=arguments),
                patch.object(runner, "run_remote_capture", capture),
                patch("sys.stdout"),
            ):
                result = await asyncio.to_thread(
                    runner.main, [*arguments, "android-selected-room", "First@0::answer"]
                )
                self.assertEqual(result, 0)
                self.assertEqual(calls[-1], ("android-selected-room", ["First@0::answer"], expected))

        script_calls = []

        async def capture_script_spy(room, steps, **options):
            script_calls.append(options)
            return []

        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

        with (
            patch.dict(sys.modules, {"aiohttp": SimpleNamespace(ClientSession=Session)}),
            patch.object(runner, "capture_script", capture_script_spy),
            patch.object(runner, "_dependencies", lambda _http: object()),
        ):
            await runner.run_remote_capture(
                "android-selected-room", ["First@0::answer"], preconnect_timing=(0.8, 0.2, 0.15),
            )
        self.assertEqual(script_calls[0]["preconnect_timing"], (0.8, 0.2, 0.15))

        class PhoneProcess:
            returncode = None

            def poll(self):
                return self.returncode

            def terminate(self):
                self.returncode = 0

            def wait(self, timeout=None):
                return self.returncode

        remote_calls = []

        async def remote_capture(*_args, **options):
            remote_calls.append(options)
            return []

        async def no_sleep(_seconds):
            pass

        with (
            patch.object(runner.subprocess, "Popen", return_value=PhoneProcess()),
            patch.object(runner, "run_remote_capture", remote_capture),
            patch.object(runner.asyncio, "sleep", no_sleep),
        ):
            await runner._run_remote_capture_with_fake_phone(
                "android-selected-room", ["First@0::answer"],
                room_close_after=None, preconnect_timing=(0.8, 0.2, 0.15),
            )
        self.assertEqual(remote_calls[0]["preconnect_timing"], (0.8, 0.2, 0.15))

    BARGE_ONSET = 25.0
    BARGE_REPLY_END = 45.0

    def barge_in_harness(
        self, *, hold_first_transcription=False, second_answer=None, playout_words=(),
        capture_failures=None,
    ):
        """Fake room on a fake clock whose first capture hears a reply from 25.0 to 45.0.

        SECOND_ANSWER, when given, is (pcm, words, lead): the second capture hears that audio
        and starts LEAD seconds before the second line's speech end. WORDS is what transcribing
        the whole second capture returns; PLAYOUT_WORDS is what transcribing the audio from its
        playout end onward returns, timed from that start.
        CAPTURE_FAILURES maps a capture number to the error its wait_for_voice and result raise.
        """
        failures = capture_failures or {}
        clock = Clock()
        dependencies = self.dependencies_for_failure("other")
        record = SimpleNamespace(
            events=[], pushes={}, silent_frames=0, stopped=[], transcribed=[], speech_ends=[],
            hold_first_transcription=hold_first_transcription,
            line_two_pushing=asyncio.Event(), mic=[], answer_clips=[],
        )
        pushed_samples = []
        voiced_replies = pcm_windows(0, 0, 0, 0, 0, 600, 600, *([0] * 18))
        onset = self.BARGE_ONSET
        reply_end = self.BARGE_REPLY_END

        class Source:
            async def capture_frame(self, frame):
                record.mic.append((clock.now, bytes(frame.data)))
                if any(frame.data):
                    if not pushed_samples:
                        record.pushes[len(record.pushes) + 1] = clock.now
                        if len(record.pushes) == 2:
                            record.line_two_pushing.set()
                    pushed_samples.append(len(frame.data) // 2)
                else:
                    record.silent_frames += 1

            async def wait_for_playout(self):
                clock.now += sum(pushed_samples) / runner.RATE
                pushed_samples.clear()
                record.speech_ends.append(clock.now)

        captures = []

        class Capture:
            def __init__(self, _queue, ended=None):
                self.number = len(captures) + 1
                self.is_stopped = False
                captures.append(self)

            async def start(self):
                record.events.append(f"start-{self.number}")

            async def wait_for_voice(self):
                if self.number in failures:
                    raise failures[self.number]
                while clock.now < onset:
                    await asyncio.sleep(0)
                return onset

            def stop(self):
                self.is_stopped = True
                record.stopped.append((self.number, clock.now))
                record.events.append(f"stop-{self.number}")

            async def result(self):
                record.events.append(f"result-{self.number}")
                if self.number in failures:
                    raise failures[self.number]
                if self.number == 1 and not self.is_stopped:
                    clock.now = max(clock.now, reply_end)
                if self.number == 2 and second_answer is not None:
                    pcm, _words, lead = second_answer
                    return pcm, 24000, 1, record.speech_ends[1] - lead
                return voiced_replies, 24000, 1, clock.monotonic() + 0.1

        async def sleep(seconds):
            await clock.sleep(seconds)
            await asyncio.sleep(0)

        dependencies.rtc.TrackPublishOptions = lambda **kwargs: SimpleNamespace(**kwargs)
        dependencies.rtc.AudioFrame = lambda data, *_rest: SimpleNamespace(data=data)
        dependencies.rtc.AudioSource = lambda *_args: Source()
        base_transcribe = dependencies.transcribe

        async def transcribe(http, pcm, rate, channels):
            if second_answer is not None and pcm == second_answer[0]:
                record.answer_clips.append("whole")
                return second_answer[1]
            if second_answer is not None and second_answer[0].endswith(pcm):
                record.answer_clips.append("from playout end")
                return list(playout_words)
            if pcm == voiced_replies:
                record.transcribed.append(clock.now)
                if len(record.transcribed) == 1 and record.hold_first_transcription:
                    await record.line_two_pushing.wait()
                return [{"start": 0.1, "end": 0.14, "text": "answer"}]
            return await base_transcribe(http, pcm, rate, channels)

        dependencies = CaptureDependencies(**{
            **dependencies.__dict__,
            "capture_factory": Capture,
            "transcribe": transcribe,
            "monotonic": clock.monotonic,
            "wall_time": clock.wall_time,
            "sleep": sleep,
        })
        return dependencies, record, captures, clock

    @staticmethod
    async def run_barge_in_capture(dependencies, steps, **options):
        async def speech_end(source):
            await source.wait_for_playout()
            return dependencies.monotonic()

        with (
            patch.dict(os.environ, TEST_VOICE_ENV),
            patch.object(runner.caller, "_speech_end_after_playout", speech_end),
        ):
            return await asyncio.wait_for(
                capture_script(
                    "android-selected-room",
                    steps,
                    dependencies=dependencies,
                    room_close_after=None,
                    **options,
                ),
                timeout=5,
            )

    async def test_barge_in_pushes_the_line_over_the_reply_and_traces_both_turns(self):
        dependencies, record, _captures, _clock = self.barge_in_harness()

        traces = await self.run_barge_in_capture(
            dependencies,
            ["First question@0::answer", "Second question@30::answer"],
            barge_in={2: 9.0},
        )

        self.assertAlmostEqual(record.pushes[2], self.BARGE_ONSET + 9.0, places=6)
        self.assertLess(record.pushes[2], self.BARGE_REPLY_END)
        self.assertEqual([number for number, _at in record.stopped], [1])
        self.assertAlmostEqual(record.stopped[0][1], self.BARGE_ONSET + 9.0, places=6)
        self.assertEqual(
            record.events,
            ["start-1", "stop-1", "result-1", "start-2", "result-2"],
        )
        self.assertGreater(record.silent_frames, 0)
        self.assertEqual([trace["turn"] for trace in traces], [1, 2])
        self.assertEqual([trace["transcript"] for trace in traces], ["answer", "answer"])
        self.assertEqual([trace["line"] for trace in traces], ["First question", "Second question"])
        self.assertNotIn("barge_in_after", traces[0])
        self.assertEqual(traces[1]["barge_in_after"], 9.0)

    @staticmethod
    def story_tail_then_answer():
        """A capture opening 3.0 s before speech end: a story tail at 0.10 s, an answer at 3.0 s."""
        pcm = pcm_windows(*([0] * 5), 600, 600, *([0] * 143), 600, 600, *([0] * 20))
        words = [
            {"start": 0.10, "end": 0.14, "text": "story"},
            {"start": 3.00, "end": 3.04, "text": "answer"},
        ]
        return pcm, words, 3.0

    async def test_barge_in_turn_scores_only_what_the_voice_said_after_the_line(self):
        dependencies, _record, _captures, _clock = self.barge_in_harness(
            second_answer=self.story_tail_then_answer()
        )

        traces = await self.run_barge_in_capture(
            dependencies,
            ["First question@0::answer", "Second question@30::answer"],
            barge_in={2: 9.0},
        )

        barged = traces[1]
        self.assertEqual([segment["text"] for segment in barged["segments"]], ["answer"])
        self.assertEqual(barged["transcript"], "answer")
        self.assertEqual(
            [segment["text"] for segment in barged["raw_segments"]], ["story", "answer"]
        )

    @staticmethod
    def tail_straddling_the_line_then_answer():
        """A capture opening 3.0 s before speech end: a story tail from 2.0 s to 3.4 s, an answer at 4.6 s.

        The tail starts before speech end and runs past it, so only the answer may count.
        """
        pcm = pcm_windows(*([0] * 100), *([600] * 70), *([0] * 60), *([600] * 20), *([0] * 20))
        words = [
            {"start": 2.50, "end": 3.20, "text": "story"},
            {"start": 4.70, "end": 4.90, "text": "answer"},
        ]
        return pcm, words, 3.0

    async def test_barge_in_turn_drops_a_tail_that_straddles_the_line(self):
        dependencies, _record, _captures, _clock = self.barge_in_harness(
            second_answer=self.tail_straddling_the_line_then_answer()
        )

        traces = await self.run_barge_in_capture(
            dependencies,
            ["First question@0::answer", "Second question@30::answer"],
            barge_in={2: 9.0},
        )

        barged = traces[1]
        self.assertEqual([segment["text"] for segment in barged["segments"]], ["answer"])
        self.assertEqual(barged["transcript"], "answer")
        self.assertEqual(
            [segment["text"] for segment in barged["raw_segments"]], ["story", "answer"]
        )

    async def test_turn_without_barge_in_keeps_every_window_of_the_same_audio(self):
        dependencies, _record, _captures, _clock = self.barge_in_harness(
            second_answer=self.story_tail_then_answer()
        )

        traces = await self.run_barge_in_capture(
            dependencies,
            ["First question@0::answer", "Second question@4::answer"],
        )

        plain = traces[1]
        self.assertEqual([segment["text"] for segment in plain["segments"]], ["story", "answer"])
        self.assertEqual(plain["transcript"], "story answer")
        self.assertEqual(
            [segment["text"] for segment in plain["raw_segments"]], ["story", "answer"]
        )

    async def test_barge_in_turn_with_only_the_interrupted_tail_fails_as_no_answer(self):
        pcm, words, lead = self.story_tail_then_answer()
        dependencies, _record, _captures, _clock = self.barge_in_harness(
            second_answer=(pcm, words[:1], lead)
        )

        with self.assertRaises(runner.PartialCaptureFailure) as raised:
            await self.run_barge_in_capture(
                dependencies,
                ["First question@0::answer", "Second question@30::answer"],
                barge_in={2: 9.0},
            )

        self.assertIn(runner.NO_ANSWER_FAILURE, str(raised.exception))

    @staticmethod
    def tail_then_late_reply():
        """A capture opening 3.0 s before speech end: a story tail at 0.10 s, a reply at 5.20 s.

        The reply follows the tail after about 5 s of silence and sits 2.20 s past speech end.
        """
        pcm = pcm_windows(*([0] * 5), 600, 600, *([0] * 253), 600, 600, *([0] * 20))
        words = [{"start": 0.10, "end": 0.14, "text": "story"}]
        return pcm, words, 3.0

    async def test_barge_in_turn_whose_whole_clip_misses_the_reply_transcribes_from_playout_end(self):
        dependencies, record, _captures, _clock = self.barge_in_harness(
            second_answer=self.tail_then_late_reply(),
            playout_words=[{"start": 2.20, "end": 2.24, "text": "answer"}],
        )

        traces = await self.run_barge_in_capture(
            dependencies,
            ["First question@0::answer", "Second question@30::answer"],
            barge_in={2: 9.0},
        )

        barged = traces[1]
        self.assertEqual(record.answer_clips, ["whole", "from playout end"])
        self.assertEqual([segment["text"] for segment in barged["raw_segments"]], ["story", "answer"])
        self.assertAlmostEqual(barged["raw_segments"][1]["start"], 5.2, places=6)
        self.assertEqual(barged["transcript"], "answer")
        self.assertEqual([segment["text"] for segment in barged["segments"]], ["answer"])
        self.assertAlmostEqual(barged["segments"][0]["start"], 5.2, places=6)

    async def test_barge_in_turn_with_words_after_the_line_transcribes_once(self):
        dependencies, record, _captures, _clock = self.barge_in_harness(
            second_answer=self.story_tail_then_answer()
        )

        await self.run_barge_in_capture(
            dependencies,
            ["First question@0::answer", "Second question@30::answer"],
            barge_in={2: 9.0},
        )

        self.assertEqual(record.answer_clips, ["whole"])

    async def test_barge_in_turn_whose_playout_clip_also_misses_fails_as_no_answer(self):
        dependencies, record, _captures, _clock = self.barge_in_harness(
            second_answer=self.tail_then_late_reply()
        )

        with self.assertRaises(runner.PartialCaptureFailure) as raised:
            await self.run_barge_in_capture(
                dependencies,
                ["First question@0::answer", "Second question@30::answer"],
                barge_in={2: 9.0},
            )

        self.assertIn(runner.NO_ANSWER_FAILURE, str(raised.exception))
        self.assertEqual(record.answer_clips, ["whole", "from playout end"])

    async def test_turn_without_barge_in_transcribes_once_even_when_the_reply_is_late(self):
        dependencies, record, _captures, _clock = self.barge_in_harness(
            second_answer=self.tail_then_late_reply()
        )

        traces = await self.run_barge_in_capture(
            dependencies,
            ["First question@0::answer", "Second question@4::answer"],
        )

        self.assertEqual(record.answer_clips, ["whole"])
        self.assertEqual(traces[1]["transcript"], "story")

    # voice/caller.py's message when the agent's reply never starts before its deadline.
    CALLER_REPLY_NOT_STARTED = "agent audio response did not start before its deadline"
    # voice/caller.py's messages when the agent's audio track ends before any speech.
    CALLER_NO_SPEECH = "agent audio track produced no speech"
    CALLER_NO_FRAMES = "agent audio track produced no frames"

    def assert_reply_not_started(self, failure, turn, started_before, started_after):
        """The failed turn names its speech start, which capture_script read between the bounds."""
        self.assertEqual(set(failure), {"turn", "message", "speech_started_at"})
        self.assertEqual(failure["turn"], turn)
        self.assertEqual(failure["message"], self.CALLER_REPLY_NOT_STARTED)
        self.assertLessEqual(started_before, failure["speech_started_at"])
        self.assertLessEqual(failure["speech_started_at"], started_after)

    async def test_barge_in_hold_for_a_reply_that_never_starts_fails_that_turn(self):
        dependencies, record, _captures, _clock = self.barge_in_harness(
            capture_failures={1: RuntimeError(self.CALLER_REPLY_NOT_STARTED)}
        )

        started_before = time.time()
        with self.assertRaises(runner.PartialCaptureFailure) as raised:
            await self.run_barge_in_capture(
                dependencies,
                ["First question@0::answer", "Second question@30::answer"],
                barge_in={2: 9.0},
            )
        started_after = time.time()

        self.assertEqual(raised.exception.turns, [])
        self.assert_reply_not_started(
            raised.exception.failure, 1, started_before, started_after
        )
        self.assertIsInstance(raised.exception.__cause__, RuntimeError)
        self.assertNotIn(2, record.pushes)

    async def test_barge_in_turn_whose_reply_never_starts_keeps_the_turn_before_it(self):
        dependencies, _record, _captures, _clock = self.barge_in_harness(
            capture_failures={2: RuntimeError(self.CALLER_REPLY_NOT_STARTED)}
        )

        started_before = time.time()
        with self.assertRaises(runner.PartialCaptureFailure) as raised:
            await self.run_barge_in_capture(
                dependencies,
                ["First question@0::answer", "Second question@30::answer"],
                barge_in={2: 9.0},
            )
        started_after = time.time()

        self.assertEqual([trace["turn"] for trace in raised.exception.turns], [1])
        self.assertEqual(raised.exception.turns[0]["transcript"], "answer")
        self.assert_reply_not_started(
            raised.exception.failure, 2, started_before, started_after
        )

    async def test_barge_in_reply_track_without_speech_or_frames_fails_that_turn(self):
        for message in (self.CALLER_NO_SPEECH, self.CALLER_NO_FRAMES):
            with self.subTest(message=message):
                dependencies, record, _captures, _clock = self.barge_in_harness(
                    capture_failures={1: RuntimeError(message)}
                )

                started_before = time.time()
                with self.assertRaises(runner.PartialCaptureFailure) as raised:
                    await self.run_barge_in_capture(
                        dependencies,
                        ["First question@0::answer", "Second question@30::answer"],
                        barge_in={2: 9.0},
                    )
                started_after = time.time()

                self.assertEqual(raised.exception.turns, [])
                self.assert_reply_not_started(
                    raised.exception.failure, 1, started_before, started_after
                )
                self.assertIsInstance(raised.exception.__cause__, RuntimeError)
                self.assertNotIn(2, record.pushes)

    async def test_barge_in_reply_track_without_speech_or_frames_keeps_the_turn_before_it(self):
        for message in (self.CALLER_NO_SPEECH, self.CALLER_NO_FRAMES):
            with self.subTest(message=message):
                dependencies, _record, _captures, _clock = self.barge_in_harness(
                    capture_failures={2: RuntimeError(message)}
                )

                started_before = time.time()
                with self.assertRaises(runner.PartialCaptureFailure) as raised:
                    await self.run_barge_in_capture(
                        dependencies,
                        ["First question@0::answer", "Second question@30::answer"],
                        barge_in={2: 9.0},
                    )
                started_after = time.time()

                self.assertEqual([trace["turn"] for trace in raised.exception.turns], [1])
                self.assertEqual(raised.exception.turns[0]["transcript"], "answer")
                self.assert_reply_not_started(
                    raised.exception.failure, 2, started_before, started_after
                )

    async def test_barge_in_reply_failure_other_than_missing_audio_still_propagates(self):
        dependencies, _record, _captures, _clock = self.barge_in_harness(
            capture_failures={1: RuntimeError("agent audio capture lost its room")}
        )

        with self.assertRaises(RuntimeError) as raised:
            await self.run_barge_in_capture(
                dependencies,
                ["First question@0::answer", "Second question@30::answer"],
                barge_in={2: 9.0},
            )

        self.assertNotIsInstance(raised.exception, runner.PartialCaptureFailure)
        self.assertEqual(str(raised.exception), "agent audio capture lost its room")

    async def test_turn_whose_reply_never_starts_after_a_plain_turn_is_a_partial_failure(self):
        dependencies, _record, _captures, _clock = self.barge_in_harness(
            capture_failures={2: RuntimeError(self.CALLER_REPLY_NOT_STARTED)}
        )

        started_before = time.time()
        with self.assertRaises(runner.PartialCaptureFailure) as raised:
            await self.run_barge_in_capture(
                dependencies,
                ["First question@0::answer", "Second question@4::answer"],
            )
        started_after = time.time()

        self.assertEqual([trace["turn"] for trace in raised.exception.turns], [1])
        self.assert_reply_not_started(
            raised.exception.failure, 2, started_before, started_after
        )

    async def test_first_turn_reply_that_never_starts_is_observed_and_scored_without_aborting(self):
        for message in (self.CALLER_REPLY_NOT_STARTED, self.CALLER_NO_SPEECH, self.CALLER_NO_FRAMES):
            with self.subTest(message=message):
                from subprocess import CompletedProcess

                dependencies, _record, _captures, _clock = self.barge_in_harness(
                    capture_failures={1: RuntimeError(message)}
                )
                room = "android-selected-room"
                scenario = SCENARIOS[0]

                with self.assertRaises(runner.PartialCaptureFailure) as raised:
                    await self.run_barge_in_capture(
                        dependencies,
                        ["First question@0::answer", "Second question@30::answer"],
                        barge_in={2: 9.0},
                    )
                # The delegation starts after the line's speech start, which capture_script recorded.
                delegation_at = time.time()
                envelope = json.dumps({
                    "turns": raised.exception.turns,
                    "failure": raised.exception.failure,
                })
                delegation_markers = json.dumps({"room": room, "id": "d1", "created_at": delegation_at}) + "\n"
                record = "".join(json.dumps(entry) + "\n" for entry in (
                    {"type": "stream_event", "event": {"type": "message_start", "message": {"id": "m1", "model": "claude-opus-5"}}},
                    {"type": "result", "session_id": "voice-" + room},
                ))
                grant = {"token": "header.payload.signature", "room": room, "url": "wss://livekit.invalid"}

                class Stack:
                    base_url = "http://127.0.0.1:8485"

                    def start_worker(self, _room):
                        pass

                    def run_voice(self, command, *, token, livekit_url):
                        return CompletedProcess(command, 0, envelope, "")

                    def run_remote(self, command):
                        if command == ["sudo", "cat", "voice/evals/phone.jsonl"]:
                            output = ""
                        elif command == ["sudo", "cat", "voice/evals/delegations.jsonl"]:
                            output = delegation_markers
                        elif command == ["sudo", "cat", f"records/voice-{room}.jsonl"]:
                            output = record
                        else:
                            raise AssertionError(f"unexpected remote command {command!r}")
                        return CompletedProcess(command, 0, output, "")

                with patch.object(runner, "_voice_token", return_value=grant):
                    observation = runner.observe_scenario(
                        scenario, Stack(), judge=scripted_yes_judge()
                    )

                self.assertEqual(observation["turns"], [])
                self.assertEqual(observation["failure"], raised.exception.failure)
                from evals.report import score_observations

                report = score_observations({"cases": [{"name": scenario.name, "runs": [observation]}]}, required_runs=1)
                self.assertFalse(report["passed"])

    @staticmethod
    def with_room_gone(dependencies):
        """The same dependencies with LiveKit listing no rooms, as after the voice ends the call."""

        class EmptyRoomsAPI:
            def __init__(self, *_args, **_kwargs):
                self.room = self

            async def list_rooms(self, _request):
                return SimpleNamespace(rooms=[])

            async def aclose(self):
                pass

        api = SimpleNamespace(**{**dependencies.api.__dict__, "LiveKitAPI": EmptyRoomsAPI})
        return CaptureDependencies(**{**dependencies.__dict__, "api": api})

    async def test_room_deleted_after_the_final_line_fails_the_run_and_keeps_every_turn(self):
        dependencies, _record, _captures, _clock = self.barge_in_harness()

        with self.assertRaises(runner.PartialCaptureFailure) as raised:
            await self.run_barge_in_capture(
                self.with_room_gone(dependencies), ["First question@0::answer"]
            )

        self.assertEqual([trace["transcript"] for trace in raised.exception.turns], ["answer"])
        self.assertEqual(raised.exception.failure, {
            "turn": 1,
            "message": "room was deleted after the final scripted line was captured",
        })

    async def test_room_deleted_before_a_later_line_still_fails_at_that_line(self):
        dependencies, _record, _captures, _clock = self.barge_in_harness()

        with self.assertRaises(runner.PartialCaptureFailure) as raised:
            await self.run_barge_in_capture(
                self.with_room_gone(dependencies),
                ["First question@0::answer", "Second question@0::answer"],
            )

        self.assertEqual([trace["turn"] for trace in raised.exception.turns], [1])
        self.assertEqual(raised.exception.failure, {
            "turn": 2,
            "message": "room was deleted before all scripted lines were captured",
        })

    @staticmethod
    def observe_envelope(scenario, envelope):
        """Observe SCENARIO's one run in room android-selected-room, whose voice returns ENVELOPE.

        The remote serves each caller line's input STT as the line itself, a delegation marker for
        the voice's one SDK turn (which ran after the caller's line started), and that turn's record.
        """
        from subprocess import CompletedProcess

        room = "android-selected-room"
        delegation_markers = json.dumps({
            "room": room,
            "id": "d1",
            "created_at": envelope["turns"][0]["speech_started_at"] + 1.0,
        }) + "\n"
        record = "".join(json.dumps(message) + "\n" for message in (
            {"type": "stream_event", "event": {"type": "message_start", "message": {"id": "m1", "model": "claude-opus-5"}}},
            {"type": "result", "session_id": "voice-" + room},
        ))
        grant = {"token": "header.payload.signature", "room": room, "url": "wss://livekit.invalid"}
        outputs = {
            "voice/evals/phone.jsonl": "",
            "voice/evals/delegations.jsonl": delegation_markers,
            f"records/voice-{room}.jsonl": record,
        }
        for index, line in enumerate(scenario.caller_lines, 1):
            outputs[f"voice/evals/retained-evidence/input-audio/{room}-turn-{index:03d}.txt"] = line

        class Stack:
            base_url = "http://127.0.0.1:8485"

            def start_worker(self, _room):
                pass

            def run_voice(self, command, *, token, livekit_url):
                return CompletedProcess(command, 0, json.dumps(envelope), "")

            def run_remote(self, command):
                import subprocess

                path = command[-1]
                if path.startswith("voice/evals/retained-evidence/input-audio/") and path not in outputs:
                    raise subprocess.CalledProcessError(
                        1, command, output="", stderr=f"cat: {path}: No such file or directory\n"
                    )
                return CompletedProcess(command, 0, outputs[path], "")

        with patch.object(runner, "_voice_token", return_value=grant):
            return runner.observe_scenario(scenario, Stack(), judge=scripted_yes_judge())

    @staticmethod
    def fast_reply_turn(scenario, transcript):
        """The turn trace the remote returns for scenario's first line, answered promptly."""
        started = 100.0
        return {
            "turn": 1,
            "room": "android-selected-room",
            "line": scenario.caller_lines[0],
            "transcript": transcript,
            "speech_started_at": started,
            "speech_end": started + 1.0,
            "speech_end_wall": started + 1.0,
            "first_audio": started + 2.0,
            "overlap": False,
            "capture_started": started + 1.5,
            "segments": [{"start": 0.2, "end": 0.6, "text": transcript}],
            "room_deleted": None,
        }

    async def test_room_deleted_after_the_final_line_without_the_flag_is_the_runs_failure(self):
        import dataclasses

        from evals.report import score_observations

        scenario = dataclasses.replace(
            next(item for item in SCENARIOS if item.name == "phone-first-line"),
            exact_caller_stt=False,
            close_after_final_line_optional=False,
        )
        dependencies, _record, _captures, _clock = self.barge_in_harness()
        with self.assertRaises(runner.PartialCaptureFailure) as raised:
            await self.run_barge_in_capture(
                self.with_room_gone(dependencies), ["First question@0::answer"]
            )

        observation = self.observe_envelope(scenario, {
            "turns": raised.exception.turns,
            "failure": raised.exception.failure,
        })

        self.assertEqual(len(observation["turns"]), 1)
        self.assertNotIn("failure", observation)
        self.assertEqual(observation["room_closed_after"], 1)
        self.assertIn(
            {"turn": 1, "message": "call ended after turn 1 with 0 follow-ups remaining"},
            observation["product_failures"],
        )
        report = score_observations(
            {"cases": [{"name": scenario.name, "runs": [observation]}]},
            required_runs=1,
        )
        self.assertFalse(report["passed"])
        failures = " ".join(report["failures"])
        self.assertIn(
            "run 1 turn 1: product failure: call ended after turn 1 with 0 follow-ups remaining",
            failures,
        )
        self.assertNotIn("invalid partial capture failure metadata", failures)
        self.assertNotIn("capture failed", failures)
        self.assertEqual(len(report["cases"][0]["turns"]), 1)

    async def test_room_deleted_after_the_final_line_passes_when_the_scenario_allows_it(self):
        from evals.report import score_observations

        scenario = next(item for item in SCENARIOS if item.name == "phone-first-line")
        observation = self.observe_envelope(scenario, {
            "turns": [self.fast_reply_turn(scenario, "answer")],
            "failure": {
                "turn": 1,
                "message": "room was deleted after the final scripted line was captured",
            },
        })

        self.assertEqual(len(observation["turns"]), 1)
        self.assertNotIn("failure", observation)
        self.assertNotIn("product_failures", observation)
        self.assertEqual(observation["room_closed_after"], 1)
        report = score_observations(
            {"cases": [{"name": scenario.name, "runs": [observation]}]},
            required_runs=1,
        )
        self.assertTrue(report["passed"], report["failures"])

    async def test_room_left_open_after_the_final_line_passes_when_the_scenario_allows_it(self):
        from evals.report import score_observations

        scenario = next(item for item in SCENARIOS if item.name == "phone-first-line")
        observation = self.observe_envelope(scenario, {
            "turns": [self.fast_reply_turn(scenario, "answer")],
        })

        self.assertEqual(len(observation["turns"]), 1)
        self.assertNotIn("failure", observation)
        self.assertNotIn("product_failures", observation)
        self.assertIsNone(observation["room_closed_after"])
        report = score_observations(
            {"cases": [{"name": scenario.name, "runs": [observation]}]},
            required_runs=1,
        )
        self.assertTrue(report["passed"], report["failures"])

    async def test_room_closed_before_the_final_line_still_fails_when_the_scenario_allows_it(self):
        import dataclasses

        from evals.report import score_observations

        phone = next(item for item in SCENARIOS if item.name == "phone-first-line")
        scenario = dataclasses.replace(
            phone,
            caller_lines=("First question", "Second question"),
            turns=phone.turns * 2,
        )
        self.assertTrue(scenario.close_after_final_line_optional)
        dependencies, _record, _captures, _clock = self.barge_in_harness()
        with self.assertRaises(runner.PartialCaptureFailure) as raised:
            await self.run_barge_in_capture(
                self.with_room_gone(dependencies),
                ["First question@0::answer", "Second question@0::answer"],
            )

        observation = self.observe_envelope(scenario, {
            "turns": raised.exception.turns,
            "failure": raised.exception.failure,
        })

        self.assertEqual(len(observation["turns"]), 1)
        self.assertNotIn("failure", observation)
        self.assertEqual(observation["room_closed_after"], 1)
        self.assertIn(
            {"turn": 1, "message": "call ended after turn 1 with 1 follow-ups remaining"},
            observation["product_failures"],
        )
        report = score_observations(
            {"cases": [{"name": scenario.name, "runs": [observation]}]},
            required_runs=1,
        )
        self.assertFalse(report["passed"])

    async def test_other_capture_errors_still_raise_as_they_did(self):
        for failing_capture in (1, 2):
            with self.subTest(capture=failing_capture):
                other = RuntimeError("agent audio capture exceeded its deadline")
                dependencies, _record, _captures, _clock = self.barge_in_harness(
                    capture_failures={failing_capture: other}
                )

                with self.assertRaises(RuntimeError) as raised:
                    await self.run_barge_in_capture(
                        dependencies,
                        ["First question@0::answer", "Second question@30::answer"],
                        barge_in={2: 9.0},
                    )

                self.assertNotIsInstance(raised.exception, runner.PartialCaptureFailure)
                self.assertIs(raised.exception, other)

    async def test_barge_in_push_is_not_delayed_by_the_interrupted_turns_transcription(self):
        dependencies, record, _captures, _clock = self.barge_in_harness(
            hold_first_transcription=True
        )

        traces = await self.run_barge_in_capture(
            dependencies,
            ["First question@0::answer", "Second question@0::answer"],
            barge_in={2: 9.0},
        )

        self.assertEqual([trace["turn"] for trace in traces], [1, 2])
        self.assertAlmostEqual(record.pushes[2], self.BARGE_ONSET + 9.0, places=6)

    async def test_without_barge_in_the_second_line_waits_for_the_reply_to_finish(self):
        dependencies, record, _captures, _clock = self.barge_in_harness()

        traces = await self.run_barge_in_capture(
            dependencies,
            ["First question@0::answer", "Second question@4::answer"],
        )

        self.assertEqual(record.stopped, [])
        self.assertEqual(record.events, ["start-1", "result-1", "start-2", "result-2"])
        self.assertGreaterEqual(record.pushes[2], self.BARGE_REPLY_END + 4.0)
        self.assertTrue(all("barge_in_after" not in trace for trace in traces))

    async def test_barge_in_values_are_validated_before_connecting(self):
        two_lines = ["First question@0::answer", "Second question@0::answer"]
        for barge_in in (
            {1: 5.0}, {0: 5.0}, {3: 5.0}, {2: 0}, {2: -1.0}, {2: float("nan")},
            {2: float("inf")}, {2: "9"}, {2: True}, {"2": 5.0}, {True: 5.0},
        ):
            with self.subTest(barge_in=barge_in):
                dependencies, record, _captures, _clock = self.barge_in_harness()
                with self.assertRaises(ValueError):
                    await self.run_barge_in_capture(dependencies, two_lines, barge_in=barge_in)
                self.assertEqual(record.events, [])

    async def test_barge_in_cli_flag_is_parsed_and_validated(self):
        steps = ["First@0::answer", "Second@0::answer", "Third@0::answer"]
        self.assertEqual(
            runner._parse_arguments(
                ["--barge-in", "2:9", "--barge-in", "3:1.5", "android-selected-room", *steps]
            ),
            ("android-selected-room", steps, 3, {2: 9.0, 3: 1.5}, None, None),
        )
        for flags in (
            ["--barge-in", "2"], ["--barge-in", "x:1"], ["--barge-in", "2:x"],
            ["--barge-in", "2:0"], ["--barge-in", "2:-1"], ["--barge-in", "2:nan"],
            ["--barge-in", "2:inf"], ["--barge-in", "1:5"], ["--barge-in", "4:5"],
            ["--barge-in", "2:1", "--barge-in", "2:2"],
        ):
            with (
                self.subTest(flags=flags),
                patch("sys.stderr"),
                self.assertRaises(SystemExit) as raised,
            ):
                runner._parse_arguments([*flags, "android-selected-room", *steps])
            self.assertEqual(raised.exception.code, 2)

    async def test_barge_in_cli_flag_reaches_capture_script_through_every_capture_entry(self):
        calls = []

        async def capture(room, steps, **options):
            calls.append(options)
            return []

        for entry in ("run_remote_capture", "_run_remote_capture_with_fake_phone"):
            arguments = ["--barge-in", "2:9", "android-selected-room", "First@0::a", "Second@0::a"]
            if entry != "run_remote_capture":
                arguments.insert(0, "--fake-phone")
            with patch.object(runner, entry, capture), patch("sys.stdout"):
                self.assertEqual(await asyncio.to_thread(runner.main, arguments), 0)
            self.assertEqual(calls[-1]["barge_in"], {2: 9.0})

        script_calls = []

        async def capture_script_spy(room, steps, **options):
            script_calls.append(options)
            return []

        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

        with (
            patch.dict(sys.modules, {"aiohttp": SimpleNamespace(ClientSession=Session)}),
            patch.object(runner, "capture_script", capture_script_spy),
            patch.object(runner, "_dependencies", lambda _http: object()),
        ):
            await runner.run_remote_capture(
                "android-selected-room", ["First@0::a", "Second@0::a"], barge_in={2: 9.0}
            )
        self.assertEqual(script_calls[0]["barge_in"], {2: 9.0})

        class PhoneProcess:
            returncode = None

            def poll(self):
                return self.returncode

            def terminate(self):
                self.returncode = 0

            def wait(self, timeout=None):
                return self.returncode

        remote_calls = []

        async def remote_capture(*_args, **options):
            remote_calls.append(options)
            return []

        async def no_sleep(_seconds):
            pass

        with (
            patch.object(runner.subprocess, "Popen", return_value=PhoneProcess()),
            patch.object(runner, "run_remote_capture", remote_capture),
            patch.object(runner.asyncio, "sleep", no_sleep),
        ):
            await runner._run_remote_capture_with_fake_phone(
                "android-selected-room", ["First@0::a", "Second@0::a"],
                room_close_after=None, barge_in={2: 9.0},
            )
        self.assertEqual(remote_calls[0]["barge_in"], {2: 9.0})

    async def test_reply_clips_are_transcribed_in_the_reply_language_only_when_one_is_set(self):
        windows = [0] * (23 * 50)
        for onset, level in ((50, 400), (500, 500), (1000, 600)):
            windows[onset : onset + 15] = [level] * 15
        pcm = pcm_windows(*windows)

        class LongCapture:
            async def start(self):
                pass

            async def result(self):
                return pcm, 24000, 1, 100.0

        async def speech_end(_source):
            return 110.0

        for reply_language, expected_options in (("en", {"language_code": "en"}), (None, {})):
            with self.subTest(reply_language=reply_language):
                dependencies = self.dependencies_for_failure("other")
                options_seen = []

                async def transcribe(_http, _audio, _rate, _channels, **options):
                    options_seen.append(options)
                    return [
                        {"start": 1.0, "end": 1.25, "text": "Got"},
                        {"start": 1.25, "end": 1.3, "text": "it."},
                        {"start": 9.8, "end": 9.9, "text": "Timer"},
                        {"start": 10.0, "end": 10.1, "text": "set"},
                        {"start": 20.0, "end": 20.1, "text": "OK."},
                    ]

                dependencies = CaptureDependencies(
                    **{
                        **dependencies.__dict__,
                        "capture_factory": lambda *_args: LongCapture(),
                        "transcribe": rendered_aware_transcriber(transcribe),
                    }
                )
                with (
                    patch.dict(os.environ, TEST_VOICE_ENV),
                    patch.object(runner.caller, "_speech_end_after_playout", speech_end),
                ):
                    await capture_script(
                        "android-selected-room",
                        [r"Set a timer@0::timer set for 5 minutes"],
                        dependencies=dependencies,
                        room_close_after=None,
                        reply_language=reply_language,
                    )
                self.assertEqual(options_seen, [expected_options])

    async def test_reply_language_cli_flag_reaches_capture_script_through_every_capture_entry(self):
        self.assertEqual(
            runner._parse_arguments(
                ["--reply-language", "en", "android-selected-room", "First@0::a", "Second@0::a"]
            ),
            ("android-selected-room", ["First@0::a", "Second@0::a"], 2, {}, None, "en"),
        )
        for flags in (["--reply-language", "fr"], ["--reply-language"]):
            with (
                self.subTest(flags=flags),
                patch("sys.stderr"),
                self.assertRaises(SystemExit) as raised,
            ):
                runner._parse_arguments([*flags, "android-selected-room", "First@0::a"])
            self.assertEqual(raised.exception.code, 2)

        script_calls = []

        async def capture_script_spy(room, steps, **options):
            script_calls.append(options)
            return []

        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

        class PhoneProcess:
            returncode = None

            def poll(self):
                return self.returncode

            def terminate(self):
                self.returncode = 0

            def wait(self, timeout=None):
                return self.returncode

        async def no_sleep(_seconds):
            pass

        with (
            patch.dict(sys.modules, {"aiohttp": SimpleNamespace(ClientSession=Session)}),
            patch.object(runner, "capture_script", capture_script_spy),
            patch.object(runner, "_dependencies", lambda _http: object()),
            patch.object(runner.subprocess, "Popen", return_value=PhoneProcess()),
            patch.object(runner.asyncio, "sleep", no_sleep),
            patch("sys.stdout"),
        ):
            for fake_phone in (False, True):
                arguments = [
                    "--reply-language", "en", "android-selected-room", "First@0::a", "Second@0::a",
                ]
                if fake_phone:
                    arguments.insert(0, "--fake-phone")
                with self.subTest(fake_phone=fake_phone):
                    self.assertEqual(await asyncio.to_thread(runner.main, arguments), 0)
                    self.assertEqual(script_calls[-1]["reply_language"], "en")

    async def test_line_frames_are_pushed_exactly_as_rendered(self):
        dependencies, record, _captures, _clock = self.barge_in_harness()
        first = rendered_pcm("First question")

        await self.run_barge_in_capture(
            dependencies,
            ["First question@0::answer", "Second question@30::answer"],
            barge_in={2: 9.0},
        )

        opening = [frame for _at, frame in record.mic[: self.frames_in(first)]]
        self.assertEqual(b"".join(opening), first)

    async def test_missing_worker_subscription_fails_within_participant_deadline(self):
        dependencies = self.dependencies_for_failure("other")

        class Publication:
            async def wait_for_subscription(self):
                await asyncio.Event().wait()

        publication = Publication()
        dependencies.rtc.Room.local_participant = SimpleNamespace(
            publish_track=lambda *_args, **_kwargs: asyncio.sleep(0, result=publication)
        )

        with (
            patch.dict(os.environ, TEST_VOICE_ENV),
            patch.object(runner, "PARTICIPANT_DEADLINE_SECONDS", 0.01),
            self.assertRaisesRegex(
                runner.DeadlineExceeded,
                "caller microphone subscription exceeded its deadline",
            ),
        ):
            await capture_script(
                "android-selected-room",
                ["First question@0::answer"],
                dependencies=dependencies,
                room_close_after=None,
            )

    async def test_settle_deadline_fails_by_name_before_scripted_frames_without_agent_metadata(self):
        dependencies = self.dependencies_for_failure("other")
        dependencies.rtc.Room.remote_participants = {"agent": SimpleNamespace()}
        events = []

        class Source:
            async def capture_frame(self, _frame):
                events.append("scripted-frame")

            async def wait_for_playout(self):
                pass

        dependencies.rtc.AudioSource = lambda *_args: Source()
        with (
            patch.dict(os.environ, TEST_VOICE_ENV),
            patch.object(runner, "PARTICIPANT_DEADLINE_SECONDS", 0.2),
            self.assertRaisesRegex(
                runner.DeadlineExceeded,
                "caller microphone subscription settle exceeded its deadline",
            ),
        ):
            await capture_script(
                "android-selected-room",
                ["First question@0::answer"],
                dependencies=dependencies,
                room_close_after=None,
            )
        self.assertEqual(events, [])

    async def test_injected_endpoint_token_and_url_reach_room_connect_without_local_mint(self):
        dependencies = self.dependencies_for_failure("other")
        token = "endpoint-issued.header.signature"
        livekit_url = "wss://issued-livekit.invalid"
        connections = []

        async def connect(room, url, issued_token):
            connections.append((url, issued_token))

        with (
            patch.object(dependencies.rtc.Room, "connect", connect),
            patch.object(
                dependencies.api,
                "AccessToken",
                side_effect=AssertionError("caller must not mint a replacement token"),
            ),
            patch.dict(
                os.environ,
                {
                    "LIVEKIT_API_KEY": "key",
                    "LIVEKIT_API_SECRET": "secret",
                    "MENTAT_VOICE_TOKEN": token,
                    "LIVEKIT_URL": livekit_url,
                },
            ),
        ):
            await capture_script(
                "android-selected-room",
                ["Question@0::answer"],
                dependencies=dependencies,
                room_close_after=None,
            )

        self.assertEqual(connections, [(livekit_url, token)])

    async def test_three_turn_chain_keeps_open_room_without_deletion_wait(self):
        dependencies = self.dependencies_for_failure("alice")
        steps = [
            r"Why is this garden named for Alice Keck?@0::\bAlice Keck Park\b",
            r"Okay, who was she?@0::W\. M\. Keck",
            r"Okay, what was the source of her wealth?@0::Superior Oil",
        ]
        with patch.dict(os.environ, TEST_VOICE_ENV):
            traces = await capture_script(
                "android-selected-room",
                steps,
                dependencies=dependencies,
                room_delete_deadline=0.05,
                poll_interval=0.01,
                room_close_after=None,
            )

        self.assertEqual(len(traces), 3)
        self.assertEqual([trace["turn"] for trace in traces], [1, 2, 3])
        self.assertTrue(all(trace["room_deleted"] is None for trace in traces))
        self.assertEqual(dependencies.api.LiveKitAPI.listings, 3)

    async def test_cli_parses_open_room_expectation(self):
        self.assertEqual(
            runner._parse_arguments(
                [
                    "android-selected-room",
                    "--room-close-after",
                    "none",
                    "First@0::answer",
                    "Second@0::answer",
                ]
            ),
            (
                "android-selected-room",
                ["First@0::answer", "Second@0::answer"],
                None,
                {},
                None,
                None,
            ),
        )

    async def test_playout_and_room_listing_deadlines_fail_closed(self):
        dependencies = self.dependencies_for_failure("answer")

        async def stuck_playout(_source):
            await asyncio.sleep(1)
            return time.monotonic()

        with (
            patch.dict(os.environ, TEST_VOICE_ENV),
            patch.object(runner, "REMOTE_OPERATION_DEADLINE_SECONDS", 0.01),
            patch.object(runner.caller, "_speech_end_after_playout", stuck_playout),
            self.assertRaisesRegex(RuntimeError, "speech playout completion exceeded its deadline"),
        ):
            await capture_script(
                "android-selected-room",
                ["Question@0::wrong"],
                dependencies=dependencies,
                room_close_after=1,
            )

        dependencies = self.dependencies_for_failure("room-list")
        with (
            patch.dict(os.environ, TEST_VOICE_ENV),
            patch.object(runner, "REMOTE_OPERATION_DEADLINE_SECONDS", 0.01),
            self.assertRaisesRegex(RuntimeError, "LiveKit room listing exceeded its deadline"),
        ):
            await capture_script(
                "android-selected-room",
                ["Question@0::answer"],
                dependencies=dependencies,
                room_close_after=1,
                room_delete_deadline=0.05,
            )

    async def test_room_disconnect_ends_the_active_capture_window(self):
        dependencies = self.dependencies_for_failure("room-disconnect")
        with patch.dict(os.environ, TEST_VOICE_ENV):
            traces = await capture_script(
                "android-selected-room",
                ["Question@0::answer"],
                dependencies=dependencies,
                room_close_after=None,
            )
        self.assertEqual(len(traces), 1)

    def test_pcm_onset_uses_sustained_post_playout_windows_and_preserves_overlap(self):
        post_playout = pcm_windows(0, 0, 600, 600, 600, 600)
        self.assertEqual(
            runner._first_audio_after(post_playout, 24000, 1, 10.0, 10.04),
            (10.04, False),
        )
        self.assertEqual(
            runner._first_audio_after(pcm_windows(0, 0, 200, 200), 24000, 1, 10.0, 10.04),
            (10.04, False),
        )

        overlapping = pcm_windows(0, 600, 600, 600, 600, 0)
        self.assertEqual(
            runner._first_audio_after(overlapping, 24000, 1, 10.0, 10.06),
            (10.06, True),
        )

    async def test_capture_transcribes_each_reply_clip_once_and_maps_words_to_windows(self):
        dependencies = self.dependencies_for_failure("other")
        windows = [0] * (23 * 50)
        for onset, level in ((50, 400), (500, 500), (1000, 600)):
            windows[onset : onset + 15] = [level] * 15
        pcm = pcm_windows(*windows)
        calls = []

        class LongCapture:
            async def start(self):
                pass

            async def result(self):
                return pcm, 24000, 1, 100.0

        async def transcribe(_http, audio, _rate, _channels):
            calls.append(audio)
            return [
                {"start": 1.0, "end": 1.25, "text": "Got"},
                {"start": 1.25, "end": 1.3, "text": "it."},
                {"start": 9.8, "end": 9.9, "text": "Timer"},
                {"start": 10.0, "end": 10.1, "text": "set"},
                {"start": 20.0, "end": 20.1, "text": "OK."},
            ]

        dependencies = CaptureDependencies(
            **{
                **dependencies.__dict__,
                "capture_factory": lambda *_args: LongCapture(),
                "transcribe": rendered_aware_transcriber(transcribe),
            }
        )

        async def speech_end(_source):
            return 110.0

        with (
            patch.dict(os.environ, TEST_VOICE_ENV),
            patch.object(runner.caller, "_speech_end_after_playout", speech_end),
        ):
            traces = await capture_script(
                "android-selected-room",
                [r"Set a timer@0::timer set for 5 minutes"],
                dependencies=dependencies,
                room_close_after=None,
            )

        trace = traces[0]
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0] == pcm)
        self.assertEqual(trace["transcript"], "Got it. Timer set OK.")
        self.assertEqual(
            [(segment["start"], segment["end"], segment["text"]) for segment in trace["segments"]],
            [(1.0, 1.3, "Got it."), (10.0, 10.3, "Timer set"), (20.0, 20.3, "OK.")],
        )
        self.assertEqual(trace["raw_segments"], [
            {"start": 1.0, "end": 1.25, "text": "Got"},
            {"start": 1.25, "end": 1.3, "text": "it."},
            {"start": 9.8, "end": 9.9, "text": "Timer"},
            {"start": 10.0, "end": 10.1, "text": "set"},
            {"start": 20.0, "end": 20.1, "text": "OK."},
        ])
        self.assertEqual(
            runner._answer_time(
                trace,
                SCENARIOS[0].turns[0],
                judge=ScriptedSequenceJudge(lambda _id, _reply: 1.0),
            ),
            110.0,
        )

    async def test_all_caller_lines_are_synthesized_before_room_connect_and_timeout_retries_once(self):
        dependencies = self.dependencies_for_failure("other")
        events = []
        attempts = {}
        original_room = dependencies.rtc.Room

        class Room(original_room):
            async def connect(self, *_args, **_kwargs):
                events.append("connect")

        async def tts(_http, text):
            events.append(f"tts:{text}")
            attempts[text] = attempts.get(text, 0) + 1
            if text == "First" and attempts[text] == 1:
                raise runner.DeadlineExceeded("scripted speech synthesis exceeded its deadline")
            return rendered_pcm(text)

        dependencies = CaptureDependencies(
            **{**dependencies.__dict__, "rtc": SimpleNamespace(**{
                **dependencies.rtc.__dict__, "Room": Room,
            }), "tts": tts}
        )
        with patch.dict(os.environ, TEST_VOICE_ENV):
            await capture_script(
                "android-selected-room",
                ["First@0::answer", "Second@0::answer"],
                dependencies=dependencies,
                room_close_after=None,
            )

        self.assertEqual(attempts, {"First": 2, "Second": 1})
        self.assertLess(max(i for i, value in enumerate(events) if value.startswith("tts:")), events.index("connect"))

    async def test_truncated_render_retries_and_retains_each_attempt_privately(self):
        import json
        import tempfile

        dependencies = self.dependencies_for_failure("other")
        renders = [
            runner.caller.TTSResponse(b"\x01\x00" * 12_000, 206, 24_000),
            runner.caller.TTSResponse(b"\x02\x00" * 24_000, 200, 48_000),
        ]
        pushed = []

        class Source:
            async def capture_frame(self, frame):
                pushed.append(frame.pcm)

            async def wait_for_playout(self):
                return None

        dependencies.rtc.AudioFrame = lambda pcm, *_args: SimpleNamespace(pcm=pcm)
        dependencies.rtc.AudioSource = lambda *_args: Source()
        attempts = 0

        async def tts(*_args):
            nonlocal attempts
            response = renders[attempts]
            attempts += 1
            return response

        async def transcribe(_http, pcm, _rate, _channels):
            text = "Exact caller words" if pcm == renders[1].pcm else "Exact caller"
            return [{"start": 0.0, "end": 1.0, "text": text}]

        dependencies = CaptureDependencies(**{
            **dependencies.__dict__,
            "tts": tts,
            "transcribe": transcribe,
        })
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, TEST_VOICE_ENV):
            traces = await capture_script(
                "android-selected-room", ["Exact caller words@0::answer"],
                dependencies=dependencies, room_close_after=None,
                retain_caller_audio_dir=Path(temporary),
            )
            audio_dir = Path(temporary) / "caller-audio"
            first = "android-selected-room-turn-001-attempt-01"
            second = "android-selected-room-turn-001-attempt-02"
            first_record = json.loads((audio_dir / f"{first}.json").read_text())
            second_record = json.loads((audio_dir / f"{second}.json").read_text())
            self.assertEqual((audio_dir / f"{first}-rendered.pcm").read_bytes(), renders[0].pcm)
            self.assertEqual((audio_dir / f"{second}-rendered.pcm").read_bytes(), renders[1].pcm)
            self.assertEqual(first_record["content_check_passed"], False)
            self.assertEqual(second_record["content_check_passed"], True)
            self.assertEqual(first_record["tts_http_status"], 206)
            self.assertEqual(first_record["tts_response_bytes"], 24_000)
            self.assertEqual(second_record["tts_http_status"], 200)
            self.assertEqual(second_record["tts_response_bytes"], 48_000)
            self.assertEqual(b"".join(pushed), renders[1].pcm)
            self.assertEqual(traces[0]["tts_retry_count"], 1)
            self.assertEqual(attempts, 2)

    async def test_three_truncated_renders_fail_with_named_content_infrastructure_error(self):
        import json
        import tempfile

        dependencies = self.dependencies_for_failure("other")
        attempts = 0

        async def tts(*_args):
            nonlocal attempts
            attempts += 1
            pcm = bytes([attempts, 0]) * 12_000
            return runner.caller.TTSResponse(pcm, 200 + attempts, len(pcm))

        async def transcribe(*_args):
            return [{"start": 0.0, "end": 1.0, "text": "Exact caller"}]

        dependencies = CaptureDependencies(**{
            **dependencies.__dict__, "tts": tts, "transcribe": transcribe,
        })
        with tempfile.TemporaryDirectory() as temporary:
            with (
                patch.dict(os.environ, TEST_VOICE_ENV),
                self.assertRaises(runner.PartialCaptureFailure) as caught,
            ):
                await capture_script(
                    "retry-room", ["Exact caller words@0::answer"],
                    dependencies=dependencies, room_close_after=None,
                    retain_caller_audio_dir=Path(temporary),
                )
            audio_dir = Path(temporary) / "caller-audio"
            retained = []
            for attempt in range(1, 4):
                stem = f"retry-room-turn-001-attempt-{attempt:02d}"
                record = json.loads((audio_dir / f"{stem}.json").read_text())
                pcm = (audio_dir / f"{stem}-rendered.pcm").read_bytes()
                self.assertEqual(record["attempt"], attempt)
                self.assertFalse(record["content_check_passed"])
                self.assertEqual(record["tts_http_status"], 200 + attempt)
                self.assertEqual(record["tts_response_bytes"], 24_000)
                self.assertEqual(record["pushed_frames"], 0)
                self.assertEqual(record["pushed_samples"], 0)
                retained.append(pcm)
            self.assertEqual(len(set(retained)), 3)

        self.assertEqual(attempts, 3)
        self.assertEqual(caught.exception.failure["message"],
                         "scripted speech content verification failed for line 1")
        self.assertEqual(caught.exception.failure["retry_count"], 2)

    async def test_rendered_script_content_is_transcribed_before_connect_and_checks_sms_body(self):
        line = "Text +1-202-555-0142: I will be there at six."
        pcm = bytes(runner.RATE * 2)  # Same one-second rendering in both cases.
        connections = []
        dependencies = self.dependencies_for_failure("other")
        dependencies.rtc.Room.connect = lambda *_args, **_kwargs: asyncio.sleep(
            0, result=connections.append(True)
        )
        transcripts = iter((
            "Text plus one two zero two five five five zero one four two. I will be there at.",
            "answer",
        ))

        async def transcribe(_http, _audio, _rate, _channels):
            return [{"start": 0.0, "end": 1.0, "text": next(transcripts)}]

        dependencies = CaptureDependencies(**{
            **dependencies.__dict__,
            "tts": lambda *_args: asyncio.sleep(0, result=pcm),
            "transcribe": rendered_aware_transcriber(transcribe),
        })
        with (
            patch.dict(os.environ, TEST_VOICE_ENV),
            self.assertRaises(runner.PartialCaptureFailure) as caught,
        ):
            await capture_script(
                "android-selected-room", [f"{line}@0::answer"],
                dependencies=dependencies, room_close_after=None,
            )
        self.assertEqual(caught.exception.failure, {
            "turn": 1,
            "message": "scripted speech content verification failed for line 1",
            "line": 1,
            "retry_count": 2,
        })
        self.assertTrue(runner._is_preflight_tts_capture_failure([], caught.exception.failure))
        self.assertEqual(connections, [])

        transcripts = iter((
            "Text plus 1 202 555 0142: I will be there at 6.",
            "answer",
        ))
        dependencies = CaptureDependencies(**{
            **dependencies.__dict__,
            "transcribe": rendered_aware_transcriber(transcribe),
        })
        with patch.dict(os.environ, TEST_VOICE_ENV):
            await capture_script(
                "android-selected-room", [f"{line}@0::answer"],
                dependencies=dependencies, room_close_after=None,
            )
        self.assertEqual(connections, [True])

        transcripts = iter((
            "Text plus one two zero two five five five zero one four two. "
            "I will be there at six.",
            "answer",
        ))
        with patch.dict(os.environ, TEST_VOICE_ENV):
            await capture_script(
                "android-selected-room", [f"{line}@0::answer"],
                dependencies=dependencies, room_close_after=None,
            )
        self.assertEqual(connections, [True, True])

        transcripts = iter((
            "Text plus one 202 five five five zero 1 four 2. I will be there at six.",
            "answer",
        ))
        with patch.dict(os.environ, TEST_VOICE_ENV):
            await capture_script(
                "android-selected-room", [f"{line}@0::answer"],
                dependencies=dependencies, room_close_after=None,
            )
        self.assertEqual(connections, [True, True, True])

        transcripts = iter((
            "Text plus 1 two zero two five five five zero one four two. "
            "I will be there at six.",
            "answer",
        ))
        with patch.dict(os.environ, TEST_VOICE_ENV):
            await capture_script(
                "android-selected-room", [f"{line}@0::answer"],
                dependencies=dependencies, room_close_after=None,
            )
        self.assertEqual(connections, [True, True, True, True])

    def test_rendered_content_accepts_evaluation_transcription_variants(self):
        sms_line = "Text +1-202-555-0142: I will be there at six."
        accepted = (
            (
                "Why is this garden named for Alice Keck?",
                "Why is this garden named for Alice Kek?",
            ),
            (
                "Why is this garden named for Alice Keck?",
                "Why is this garden named for Alice Keck?",
            ),
            (
                "Set a timer for five minutes.",
                "Set a timer for five-minute.",
            ),
            (
                "Set a timer for five minutes.",
                "Start a timer for five minutes.",
            ),
            (
                "Set a timer for five minutes.",
                "Set a timer for five minutes.",
            ),
            (
                "Find Alice Keck Park Memorial Garden in Santa Barbara.",
                "Find Alice Kek Park Memorial Garden in Santa Barbara.",
            ),
            (
                "Find Alice Keck Park Memorial Garden in Santa Barbara.",
                "Find Alice Keck Park Memorial Garden in Santa Barbara.",
            ),
            (
                "Navigate to Alice Keck Park Memorial Garden.",
                "Navigate to Alice Keck Park Memorial Gardens.",
            ),
            (
                "Navigate to Alice Keck Park Memorial Garden.",
                "Navigate to Alice Keck Park Memorial Garden.",
            ),
            (
                sms_line,
                "Tax plus one two zero two five five five dash oh one four two. "
                "I will be there at six.",
            ),
            (
                sms_line,
                "Plus one two zero two five five five dash oh one four two. "
                "I will be there at six.",
            ),
            (sms_line, sms_line),
            (
                sms_line,
                "Text +12025550142. I will be there at 6:00.",
            ),
        )
        for expected, transcript in accepted:
            with self.subTest(expected=expected, transcript=transcript):
                self.assertTrue(
                    runner._rendered_content_matches(
                        expected, [{"text": transcript}]
                    )
                )

        self.assertFalse(
            runner._rendered_content_matches(
                sms_line,
                [{
                    "text": (
                        "Text plus one two zero two five five five zero one four two."
                    )
                }],
            )
        )
        for expected, unrelated in (
            ("Yes.", "No."),
            ("Set a timer for five minutes.", "Set a timer for five."),
            ("Set a timer for five minutes.", "Bananas pancakes oranges grapes apples."),
            (
                "Why is this garden named for Alice Keck?",
                "Bananas pancakes oranges grapes apples.",
            ),
            (
                sms_line,
                "Text +1-202-555-0142: I will be where at six.",
            ),
        ):
            with self.subTest(expected=expected, unrelated=unrelated):
                self.assertFalse(
                    runner._rendered_content_matches(
                        expected, [{"text": unrelated}]
                    )
                )

    async def test_naturally_short_yes_and_timer_renderings_pass_content_check(self):
        for line, transcript, duration in (
            ("Yes.", "Yes.", 0.18),
            ("Set a timer for five minutes.", "Set a timer for 5 minutes.", 0.45),
            ("Set an alarm for 7 a.m.", "Set an alarm for 7 AM.", 0.45),
        ):
            with self.subTest(line=line):
                dependencies = self.dependencies_for_failure("other")
                pcm = bytes(int(duration * runner.RATE) * 2)
                transcriptions = iter((transcript, "answer"))

                async def transcribe(_http, _audio, _rate, _channels):
                    return [{"start": 0.0, "end": duration, "text": next(transcriptions)}]

                dependencies = CaptureDependencies(**{
                    **dependencies.__dict__,
                    "tts": lambda *_args: asyncio.sleep(0, result=pcm),
                    "transcribe": rendered_aware_transcriber(transcribe),
                })
                with patch.dict(os.environ, TEST_VOICE_ENV):
                    traces = await capture_script(
                        "android-selected-room", [f"{line}@0::answer"],
                        dependencies=dependencies, room_close_after=None,
                    )
                self.assertEqual(len(traces), 1)

    async def test_push_preserves_rendered_sample_count_for_full_and_partial_frames(self):
        dependencies = self.dependencies_for_failure("other")
        rendered_samples = 23_041
        rendered = bytes(rendered_samples * 2)
        RENDERED_PCM_TEXT[rendered] = "Question"
        pushed = []
        dependencies.rtc.AudioFrame = lambda pcm, rate, channels, samples: SimpleNamespace(
            pcm=pcm, sample_rate=rate, channels=channels, samples=samples
        )
        dependencies.rtc.AudioSource = lambda *_args: SimpleNamespace(
            capture_frame=lambda frame: asyncio.sleep(0, result=pushed.append(frame)),
            wait_for_playout=lambda: asyncio.sleep(0),
        )
        dependencies = CaptureDependencies(**{
            **dependencies.__dict__,
            "tts": lambda *_args: asyncio.sleep(0, result=rendered),
        })
        with patch.dict(os.environ, TEST_VOICE_ENV):
            await capture_script(
                "android-selected-room", ["Question@0::answer"],
                dependencies=dependencies, room_close_after=None,
            )
        self.assertEqual(b"".join(frame.pcm for frame in pushed), rendered)
        self.assertEqual(sum(frame.samples for frame in pushed), rendered_samples)
        self.assertEqual(
            [frame.samples for frame in pushed],
            [runner.FRAME_SAMPLES] * (rendered_samples // runner.FRAME_SAMPLES)
            + [rendered_samples % runner.FRAME_SAMPLES],
        )

    async def test_odd_render_sample_mismatch_fails_with_line_name(self):
        dependencies = self.dependencies_for_failure("other")
        dependencies = CaptureDependencies(**{
            **dependencies.__dict__,
            "tts": lambda *_args: asyncio.sleep(0, result=bytes([0])),
        })
        with (
            patch.dict(os.environ, TEST_VOICE_ENV),
            self.assertRaises(runner.PartialCaptureFailure) as caught,
        ):
            await capture_script(
                "android-selected-room", ["Question@0::answer"],
                dependencies=dependencies, room_close_after=None,
            )
        self.assertEqual(caught.exception.failure, {
            "turn": 1,
            "message": "scripted speech sample count mismatch for line 1",
            "line": 1,
            "retry_count": 0,
        })

    async def test_preflight_tts_failures_on_every_line_use_strict_turn_one_envelopes(self):
        import io
        import json
        from contextlib import redirect_stdout

        from evals.report import score_observations

        lines = [f"Line {index}@0::answer" for index in range(1, 4)]
        for failed_line in range(1, 4):
            with self.subTest(failed_line=failed_line):
                dependencies = self.dependencies_for_failure("other")
                attempts = {}

                async def tts(_http, text):
                    line_number = int(text.split()[1])
                    attempts[line_number] = attempts.get(line_number, 0) + 1
                    if line_number == failed_line:
                        raise runner.DeadlineExceeded(
                            "scripted speech synthesis exceeded its deadline"
                        )
                    return rendered_pcm(text)

                dependencies = CaptureDependencies(
                    **{**dependencies.__dict__, "tts": tts}
                )

                async def remote_capture(room, steps, *, room_close_after):
                    return await capture_script(
                        room,
                        steps,
                        dependencies=dependencies,
                        room_close_after=room_close_after,
                    )

                output = io.StringIO()
                with (
                    patch.dict(os.environ, TEST_VOICE_ENV),
                    patch.object(runner, "run_remote_capture", remote_capture),
                    redirect_stdout(output),
                ):
                    exit_code = await asyncio.to_thread(
                        runner.main, ["android-selected-room", *lines]
                    )

                self.assertEqual(exit_code, 1)
                captured_stdout = output.getvalue()
                envelope = json.loads(captured_stdout)
                self.assertEqual(envelope["turns"], [])
                self.assertEqual(envelope["failure"], {
                    "turn": 1,
                    "message": (
                        f"scripted speech synthesis for line {failed_line} "
                        "exceeded its deadline"
                    ),
                    "line": failed_line,
                    "retry_count": 1,
                })
                parsed = runner._capture_envelope(captured_stdout, len(lines))
                self.assertEqual(parsed, ([], envelope["failure"]))
                self.assertEqual(attempts, {
                    line: (2 if line == failed_line else 1)
                    for line in range(1, failed_line + 1)
                })
                report = score_observations({
                    "cases": [{"name": "preflight", "runs": [{
                        "turns": parsed[0],
                        "failure": parsed[1],
                        "product_failures": [],
                    }]}],
                }, required_runs=1)
                self.assertFalse(report["passed"])
                self.assertEqual(report["cases"][0]["capture_failures"], [{
                    "run": 1,
                    "turn": 1,
                    "message": envelope["failure"]["message"],
                    "line": failed_line,
                    "retry_count": 1,
                }])

    async def test_exhausted_preflight_tts_timeout_is_partial_failure_before_join(self):
        dependencies = self.dependencies_for_failure("other")
        connects = []
        original_room = dependencies.rtc.Room

        class Room(original_room):
            async def connect(self, *_args, **_kwargs):
                connects.append(True)

        async def tts(*_args):
            raise runner.DeadlineExceeded("scripted speech synthesis exceeded its deadline")

        dependencies = CaptureDependencies(
            **{**dependencies.__dict__, "rtc": SimpleNamespace(**{
                **dependencies.rtc.__dict__, "Room": Room,
            }), "tts": tts}
        )
        with patch.dict(os.environ, TEST_VOICE_ENV):
            with self.assertRaises(runner.PartialCaptureFailure) as caught:
                await capture_script(
                    "android-selected-room",
                    ["Question@0::answer"],
                    dependencies=dependencies,
                    room_close_after=None,
                )

        self.assertEqual(caught.exception.failure, {
            "turn": 1,
            "message": "scripted speech synthesis for line 1 exceeded its deadline",
            "line": 1,
            "retry_count": 1,
        })
        self.assertEqual(connects, [])

    async def test_words_map_to_the_window_holding_their_midpoint_or_the_nearest_window(self):
        dependencies = self.dependencies_for_failure("other")
        levels = [0] * 55
        for onset, level in zip((0, 20, 40), (600, 700, 800), strict=True):
            levels[onset : onset + 5] = [level] * 5
        pcm = pcm_windows(*levels)
        windows = [(start, end) for start, end, _pcm in runner._pcm_utterances(pcm, 24000, 1)]
        self.assertEqual(len(windows), 3)

        class LongCapture:
            async def start(self):
                pass

            async def result(self):
                return pcm, 24000, 1, time.monotonic() + 0.1

        async def transcribe(_http, _utterance_pcm, _rate, _channels):
            return [
                {"start": 0.0, "end": 0.1, "text": "inside-first"},
                {"start": 0.12, "end": 0.18, "text": "gap-near-first"},
                {"start": 0.3, "end": 0.36, "text": "gap-near-second"},
                {"start": 0.45, "end": 0.5, "text": "inside-second"},
                {"start": 0.7, "end": 1.2, "text": "straddles-third"},
                {"start": 4.0, "end": 4.2, "text": "after-last"},
            ]

        dependencies = CaptureDependencies(
            **{**dependencies.__dict__, "capture_factory": lambda *_args: LongCapture(), "transcribe": rendered_aware_transcriber(transcribe)}
        )
        async def speech_end(_source):
            return time.monotonic()

        with (
            patch.dict(os.environ, TEST_VOICE_ENV),
            patch.object(runner.caller, "_speech_end_after_playout", speech_end),
        ):
            traces = await capture_script(
                "android-selected-room", ["Question@0::answer"],
                dependencies=dependencies, room_close_after=None,
            )

        self.assertEqual(
            [(segment["start"], segment["end"], segment["text"]) for segment in traces[0]["segments"]],
            [
                (windows[0][0], windows[0][1], "inside-first gap-near-first"),
                (windows[1][0], windows[1][1], "gap-near-second inside-second"),
                (windows[2][0], windows[2][1], "straddles-third after-last"),
            ],
        )

    async def test_scribe_prompt_capacity_failure_uses_typed_empty_turn_envelope(self):
        import json

        dependencies = self.dependencies_for_failure("other")

        async def transcribe(*_args):
            raise runner.caller.TranscriptionCapacityError()

        dependencies = CaptureDependencies(**{
            **dependencies.__dict__,
            "transcribe": transcribe,
        })
        with patch.dict(os.environ, TEST_VOICE_ENV):
            with self.assertRaises(runner.NamedCapacityFailure) as caught:
                await capture_script(
                    "android-selected-room",
                    ["Question@0::answer"],
                    dependencies=dependencies,
                    room_close_after=None,
                )

        capacity = {
            "source": "audio transcription",
            "cause": "ElevenLabs concurrent_limit_exceeded",
        }
        self.assertEqual(caught.exception.capacity_failure, capacity)
        self.assertEqual(
            runner._capture_envelope(
                json.dumps({"turns": [], "capacity_failure": capacity}), 1
            ),
            ([], {
                "turn": 1,
                "message": "scripted speech transcription rejected for line 1 "
                "(HTTP 429; concurrent_limit_exceeded)",
                "capacity_failure": capacity,
            }),
        )

    def test_capacity_envelope_carries_elevenlabs_causes_and_fails_closed_on_foreign_metadata(self):
        import json

        quota = {"source": "audio transcription", "cause": "ElevenLabs quota_exceeded"}
        self.assertEqual(
            runner._capture_envelope(
                json.dumps({"turns": [], "capacity_failure": quota}), 1
            ),
            ([], {
                "turn": 1,
                "message": "scripted speech transcription rejected for line 1 "
                "(HTTP 401; quota_exceeded)",
                "capacity_failure": quota,
            }),
        )
        completed_turn = {"turn": 1, "speech_started_at": 1.0}
        reply_failure = {
            "turn": 2,
            "message": "Transcription rejected reply clip (HTTP 401; quota_exceeded)",
            "speech_started_at": 2.0,
            "capacity_failure": quota,
        }
        self.assertEqual(
            runner._capture_envelope(
                json.dumps({"turns": [completed_turn], "failure": reply_failure}), 2
            ),
            ([completed_turn], reply_failure),
        )
        for capacity in (
            {"source": "room dispatch", "cause": "ElevenLabs quota_exceeded"},
            {"source": "audio transcription", "cause": "quota_exceeded"},
            {"source": "audio transcription", "cause": "ElevenLabs "},
        ):
            with self.subTest(capacity=capacity):
                with self.assertRaisesRegex(RuntimeError, "invalid capacity failure metadata"):
                    runner._capture_envelope(
                        json.dumps({"turns": [], "capacity_failure": capacity}), 1
                    )
                with self.assertRaisesRegex(RuntimeError, "invalid capacity failure metadata"):
                    runner._capture_envelope(
                        json.dumps({
                            "turns": [completed_turn],
                            "failure": {**reply_failure, "capacity_failure": capacity},
                        }),
                        2,
                    )

    async def test_scribe_capacity_failure_preserves_completed_turns_and_allows_later_run(self):
        import json

        dependencies = self.dependencies_for_failure("other")
        levels = [0] * 65
        for onset, level in zip((0, 20, 40), (600, 700, 800), strict=True):
            levels[onset : onset + 5] = [level] * 5
        pcm = pcm_windows(*levels)
        fail = True
        attempts = 0

        class Capture:
            async def start(self):
                pass

            async def result(self):
                return pcm, 24000, 1, time.monotonic() + 0.1

        async def transcribe(_http, _clip_pcm, _rate, _channels):
            nonlocal attempts
            attempts += 1
            if fail and attempts == 2:
                raise runner.caller.TranscriptionCapacityError()
            return [{"start": 0.0, "end": 0.2, "text": "completed"}]

        dependencies = CaptureDependencies(**{
            **dependencies.__dict__,
            "capture_factory": lambda *_args: Capture(),
            "transcribe": rendered_aware_transcriber(transcribe),
        })
        speech_end = lambda *_args: asyncio.sleep(0, result=time.monotonic() - 1)
        with (
            patch.dict(os.environ, TEST_VOICE_ENV),
            patch.object(runner.caller, "_speech_end_after_playout", speech_end),
        ):
            with self.assertRaises(runner.PartialCaptureFailure) as caught:
                await capture_script(
                    "android-selected-room",
                    ["First question@0::answer", "Rejected question@0::answer"],
                    dependencies=dependencies,
                    room_close_after=None,
                )

            self.assertEqual(attempts, 2)
            self.assertEqual(len(caught.exception.turns), 1)
            self.assertEqual(caught.exception.turns[0]["transcript"], "completed")
            self.assertEqual(caught.exception.failure["turn"], 2)
            self.assertEqual(
                caught.exception.failure["message"],
                "Transcription rejected reply clip "
                "(HTTP 429; concurrent_limit_exceeded)",
            )
            self.assertEqual(
                caught.exception.failure["capacity_failure"],
                {
                    "source": "audio transcription",
                    "cause": "ElevenLabs concurrent_limit_exceeded",
                },
            )
            envelope = json.dumps({
                "turns": caught.exception.turns,
                "failure": caught.exception.failure,
            })
            self.assertEqual(
                runner._capture_envelope(envelope, 2),
                (caught.exception.turns, caught.exception.failure),
            )

            fail = False
            traces = await capture_script(
                "android-selected-room",
                ["First question@0::answer", "Later question@0::answer"],
                dependencies=dependencies,
                room_close_after=None,
            )
            self.assertEqual(len(traces), 2)

    async def test_reply_clip_429_retries_inside_one_clip_and_exhaustion_is_typed(self):
        from unittest.mock import Mock

        class FormData:
            def add_field(self, *_args, **_kwargs):
                return None

        class Response:
            def __init__(self, status, payload):
                self.status = status
                self.payload = payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def json(self):
                return self.payload

            def raise_for_status(self):
                return None

        busy = {"detail": {"code": "concurrent_limit_exceeded", "status": "too_many_requests"}}
        ok = {
            "text": "Got it.",
            "words": [
                {"text": "Got", "start": 0.1, "end": 0.2, "type": "word"},
                {"text": "it.", "start": 0.2, "end": 0.3, "type": "word"},
            ],
        }
        pcm = pcm_windows(0, 0, 0, 0, 0, 600, 600, *([0] * 18))

        class Capture:
            async def start(self):
                pass

            async def result(self):
                return pcm, 24000, 1, time.monotonic() + 0.1

        async def no_sleep(_delay):
            return None

        async def run_capture(responses):
            http = Mock()
            http.post.side_effect = responses
            dependencies = self.dependencies_for_failure("other")
            dependencies = CaptureDependencies(**{
                **dependencies.__dict__,
                "http": http,
                "capture_factory": lambda *_args: Capture(),
                "transcribe": rendered_aware_transcriber(runner.caller._transcribe),
            })
            with (
                patch.dict(os.environ, {**TEST_VOICE_ENV, "ELEVENLABS_API_KEY": "test-key"}),
                patch.dict(sys.modules, {"aiohttp": SimpleNamespace(FormData=FormData)}),
                patch.object(runner.caller, "_transcription_retry_sleep", no_sleep),
                patch.object(
                    runner.caller,
                    "_speech_end_after_playout",
                    lambda *_args: asyncio.sleep(0, result=time.monotonic() - 1),
                ),
            ):
                try:
                    return http, await capture_script(
                        "android-selected-room", ["Question@0::answer"],
                        dependencies=dependencies, room_close_after=None,
                    )
                except runner.PartialCaptureFailure as failure:
                    return http, failure

        http, traces = await run_capture([Response(429, busy), Response(200, ok)])
        self.assertEqual(http.post.call_count, 2)
        self.assertEqual(traces[0]["transcript"], "Got it.")

        http, failure = await run_capture([Response(429, busy)] * runner.caller.TRANSCRIPTION_MAX_ATTEMPTS)
        self.assertEqual(http.post.call_count, runner.caller.TRANSCRIPTION_MAX_ATTEMPTS)
        self.assertEqual(
            failure.failure["message"],
            "Transcription rejected reply clip (HTTP 429; concurrent_limit_exceeded)",
        )
        self.assertEqual(
            failure.failure["capacity_failure"],
            {"source": "audio transcription", "cause": "ElevenLabs concurrent_limit_exceeded"},
        )

    async def test_rejected_reply_clip_failure_names_the_clip(self):
        import json

        dependencies = self.dependencies_for_failure("other")
        pcm = pcm_windows(0, 0, 600, 600, *([0] * 18))

        class Capture:
            async def start(self):
                pass

            async def result(self):
                return pcm, 24000, 1, time.monotonic() + 0.1

        async def transcribe(*_args):
            raise runner.caller.TranscriptionError(400, "invalid_audio")

        dependencies = CaptureDependencies(**{
            **dependencies.__dict__,
            "capture_factory": lambda *_args: Capture(),
            "transcribe": rendered_aware_transcriber(transcribe),
        })
        with patch.dict(os.environ, TEST_VOICE_ENV), patch.object(
            runner.caller,
            "_speech_end_after_playout",
            lambda *_args: asyncio.sleep(0, result=time.monotonic() - 1),
        ):
            with self.assertRaises(runner.PartialCaptureFailure) as caught:
                await capture_script(
                    "android-selected-room",
                    ["Question@0::answer"],
                    dependencies=dependencies,
                    room_close_after=None,
                )

        failure = caught.exception.failure
        self.assertEqual(
            failure["message"], "Transcription rejected reply clip (HTTP 400; invalid_audio)"
        )
        self.assertNotIn("capacity_failure", failure)
        self.assertNotIn("segments", failure)
        envelope = json.dumps({"turns": [], "failure": failure})
        self.assertEqual(runner._capture_envelope(envelope, 1), ([], failure))

    async def test_reply_without_word_timestamps_fails_by_name_and_keeps_text(self):
        import json

        dependencies = self.dependencies_for_failure("other")
        pcm = pcm_windows(0, 0, 600, 600, *([0] * 18))

        class Capture:
            async def start(self):
                pass

            async def result(self):
                return pcm, 24000, 1, time.monotonic() + 0.1

        async def transcribe(*_args):
            raise runner.caller.TranscriptionTimestampError("Got it. Timer set.")

        dependencies = CaptureDependencies(**{
            **dependencies.__dict__,
            "capture_factory": lambda *_args: Capture(),
            "transcribe": rendered_aware_transcriber(transcribe),
        })
        with patch.dict(os.environ, TEST_VOICE_ENV), patch.object(
            runner.caller,
            "_speech_end_after_playout",
            lambda *_args: asyncio.sleep(0, result=time.monotonic() - 1),
        ):
            with self.assertRaises(runner.PartialCaptureFailure) as caught:
                await capture_script(
                    "android-selected-room",
                    ["Question@0::answer"],
                    dependencies=dependencies,
                    room_close_after=None,
                )

        failure = caught.exception.failure
        self.assertEqual(
            failure["message"], "Transcription rejected reply clip (missing_word_timestamps)"
        )
        self.assertEqual(
            failure["segments"],
            [{"start": 0.0, "end": len(pcm) / (24000 * 2), "text": "Got it. Timer set."}],
        )
        envelope = json.dumps({"turns": [], "failure": failure})
        self.assertEqual(runner._capture_envelope(envelope, 1), ([], failure))

    async def test_non_4xx_transcription_errors_still_surface(self):
        dependencies = self.dependencies_for_failure("other")
        pcm = pcm_windows(0, 0, 600, 600, *([0] * 18))

        class Capture:
            async def start(self):
                pass

            async def result(self):
                return pcm, 24000, 1, time.monotonic() + 0.1

        async def transcribe(*_args):
            raise RuntimeError("Whisper HTTP 500")

        dependencies = CaptureDependencies(**{
            **dependencies.__dict__,
            "capture_factory": lambda *_args: Capture(),
            "transcribe": rendered_aware_transcriber(transcribe),
        })
        with patch.dict(os.environ, TEST_VOICE_ENV), patch.object(
            runner.caller,
            "_speech_end_after_playout",
            lambda *_args: asyncio.sleep(0, result=time.monotonic() - 1),
        ):
            with self.assertRaisesRegex(RuntimeError, "Whisper HTTP 500"):
                await capture_script(
                    "android-selected-room",
                    ["Question@0::answer"],
                    dependencies=dependencies,
                    room_close_after=None,
                )

    async def test_asr_deadline_is_named_partial_failure_with_turn_start_and_retained_audio(self):
        import json
        import tempfile
        import wave

        dependencies = self.dependencies_for_failure("other")
        levels = [0] * 55
        for onset, level in zip((0, 20, 40), (600, 700, 800), strict=True):
            levels[onset : onset + 5] = [level] * 5
        pcm = pcm_windows(*levels)

        class LongCapture:
            async def start(self):
                pass

            async def result(self):
                return pcm, 24000, 1, time.monotonic() + 0.1

        async def transcribe(_http, _clip_pcm, _rate, _channels):
            await asyncio.sleep(1)
            return [{"start": 0.0, "end": 0.2, "text": "completed"}]

        dependencies = CaptureDependencies(
            **{**dependencies.__dict__, "capture_factory": lambda *_args: LongCapture(), "transcribe": rendered_aware_transcriber(transcribe)}
        )
        async def speech_end(_source):
            return time.monotonic()

        with tempfile.TemporaryDirectory() as temporary:
            evidence_dir = Path(temporary) / "retained-evidence"
            with (
                patch.dict(os.environ, TEST_VOICE_ENV),
                patch.object(runner, "ANSWER_TRANSCRIPTION_DEADLINE_SECONDS", 0.1),
                patch.object(runner.caller, "_speech_end_after_playout", speech_end),
            ):
                with self.assertRaises(runner.PartialCaptureFailure) as caught:
                    await capture_script(
                        "android-selected-room", ["Question@0::answer"],
                        dependencies=dependencies,
                        room_close_after=None,
                        retain_sms_audio_dir=evidence_dir,
                        retain_sms_audio_scenario="sms-say-back-yes",
                    )

            audio_dir = evidence_dir / "sms-audio"
            audio_path = audio_dir / "android-selected-room-turn-001.wav"
            with wave.open(str(audio_path), "rb") as retained:
                self.assertEqual(retained.getnchannels(), 1)
                self.assertEqual(retained.getsampwidth(), 2)
                self.assertEqual(retained.getframerate(), 24000)
                self.assertEqual(retained.readframes(retained.getnframes()), pcm)
            metadata = json.loads((audio_dir / "transcripts.jsonl").read_text())
            self.assertEqual(metadata["filename"], audio_path.name)
            self.assertEqual(metadata["transcript"], "")

        self.assertEqual(caught.exception.failure["turn"], 1)
        self.assertEqual(caught.exception.failure["message"], "answer transcription exceeded its deadline")
        self.assertIsInstance(caught.exception.failure["speech_started_at"], float)
        self.assertNotIn("segments", caught.exception.failure)
        self.assertEqual(
            runner._capture_envelope(json.dumps({
                "turns": caught.exception.turns,
                "failure": caught.exception.failure,
            }), 1),
            ([], caught.exception.failure),
        )

    def test_pcm_utterances_require_two_onset_windows_and_300ms_quiet(self):
        levels = [200, 200, *([0] * 14), 600, 600, *([0] * 15)]
        levels.extend([0] * 7)
        levels.extend([700, 700, *([0] * 15)])
        utterances = runner._pcm_utterances(pcm_windows(*levels), 24000, 1)

        self.assertEqual([(start, end) for start, end, _pcm in utterances], [(0.0, 0.36), (0.8, 0.84)])
        self.assertEqual(utterances[0][2], pcm_windows(*levels[:18]))
        with self.assertRaisesRegex(RuntimeError, "no-answer"):
            runner._pcm_utterances(bytes([0]), 24000, 1)

    def test_pcm_onset_ignores_a_partial_trailing_window(self):
        trailing_half_window = struct.pack("<240h", *([0] * 240))
        pcm = pcm_windows(0, 0, 600, 600) + trailing_half_window
        self.assertEqual(
            runner._first_audio_after(pcm, 24000, 1, 10.0, 10.04),
            (10.04, False),
        )

    def test_pcm_onset_rejects_short_noise_silence_and_malformed_metadata_as_no_answer(self):
        cases = (
            (pcm_windows(0, 0, 600, 0, 0), 24000, 1),
            (pcm_windows(0, 0, 199, 199), 24000, 1),
            (pcm_windows(0, 0, 0, 0), 24000, 1),
            (bytes([0]), 24000, 1),
            (pcm_windows(0, 600), 0, 1),
            (pcm_windows(0, 600), 24000, 0),
            (pcm_windows(0, 600), 24000, 2),
            (pcm_windows(600, 600, channels=2) + bytes([0, 0]), 24000, 2),
        )
        for pcm, sample_rate, channels in cases:
            with self.subTest(sample_rate=sample_rate, channels=channels, pcm=pcm[:8]):
                with self.assertRaisesRegex(RuntimeError, "no-answer"):
                    runner._first_audio_after(pcm, sample_rate, channels, 10.0, 10.0)

    async def test_capture_records_early_audio_overlap_and_full_trace(self):
        dependencies = self.dependencies_for_failure("other")

        class EarlyCapture:
            def __init__(self, _queue, _ended=None):
                pass

            async def start(self):
                pass

            async def result(self):
                return pcm_windows(600, 600, *([0] * 58), 600, 600), 24000, 1, 99.0

        async def transcribe(*_args):
            return [
                {"start": 0.0, "end": 0.02, "text": "Okay,"},
                {"start": 0.02, "end": 0.04, "text": "heard."},
                {"start": 1.2, "end": 1.22, "text": "Timer"},
                {"start": 1.22, "end": 23.0, "text": "set."},
            ]

        dependencies = CaptureDependencies(
            **{
                **dependencies.__dict__,
                "capture_factory": EarlyCapture,
                "transcribe": rendered_aware_transcriber(transcribe),
            }
        )

        async def speech_end(_source):
            return 100.0

        with (
            patch.dict(os.environ, TEST_VOICE_ENV),
            patch.object(runner.caller, "_speech_end_after_playout", speech_end),
        ):
            traces = await capture_script(
                "android-selected-room",
                [r"Set a timer@0::timer is set"],
                dependencies=dependencies,
                room_close_after=None,
            )

        self.assertEqual(len(traces), 1)
        trace = traces[0]
        self.assertEqual(trace["transcript"], "Okay, heard. Timer set.")
        self.assertEqual([segment["start"] for segment in trace["segments"]], [0.0, 1.2])
        self.assertEqual(trace["segments"][1]["start"], 1.2)
        self.assertEqual(trace["raw_segments"][0]["start"], 0.0)
        self.assertEqual(trace["first_audio"], 100.2)
        self.assertEqual(trace["speech_end"], 100.0)
        self.assertEqual(trace["raw_segments"][3]["end"], 23.0)
        self.assertTrue(trace["overlap"])
        from evals.report import score_observations

        scored = score_observations({"cases": [{
            "name": "rounded whisper end",
            "runs": [{"turns": [{
                "kind": "search",
                "speech_end": trace["speech_end"],
                "first_audio": trace["first_audio"],
                "answer_at": trace["first_audio"],
                "capture_started": trace["capture_started"],
                "segments": trace["segments"],
                "command_received_at": None,
                "overlap": trace["overlap"],
                "expect_confirmation": False,
                "confirmation": None,
                "expect_hangup": False,
                "room_deleted": None,
                "model_calls": [],
                "raw_segments": trace["raw_segments"],
            }]}],
        }]}, required_runs=1)
        self.assertEqual(len(scored["cases"][0]["turns"]), 1)
        self.assertEqual(scored["cases"][0]["turns"][0]["segments"][3]["end"], 23.0)

    async def test_raw_asr_timestamps_do_not_define_pcm_transcript_timing(self):
        dependencies = self.dependencies_for_failure("other")
        raw_segments = [
            {"start": 0.0, "end": 23.0, "text": "I am still listening."},
        ]

        async def transcribe(*_args):
            return raw_segments

        dependencies = CaptureDependencies(
            **{**dependencies.__dict__, "transcribe": rendered_aware_transcriber(transcribe)}
        )
        with patch.dict(os.environ, TEST_VOICE_ENV):
            traces = await capture_script(
                "android-selected-room",
                ["Question@0::answer"],
                dependencies=dependencies,
                room_close_after=None,
            )

        trace = traces[0]
        self.assertEqual(trace["transcript"], "I am still listening.")
        self.assertEqual(trace["segments"], [{"start": 0.1, "end": 0.14, "text": "I am still listening."}])
        self.assertEqual(trace["raw_segments"], raw_segments)
        from evals.judge import ScriptedJudge
        from evals.scenarios import evaluate_scenario_failures

        judge = ScriptedJudge({"action_completed": 0.0, "timer_duration": 0.0})
        self.assertIsNone(runner._answer_time(trace, SCENARIOS[0].turns[0], judge=judge))
        failures = evaluate_scenario_failures(
            SCENARIOS[0],
            [trace["transcript"]],
            [{"turn": 1, "kind": "timer", "seconds": 300}],
            1,
            judge=judge,
        )
        self.assertTrue(any("judge questions" in failure.message for failure in failures))

    async def test_all_silent_transcript_segments_keep_named_no_answer_and_raw_evidence(self):
        dependencies = self.dependencies_for_failure("other")
        raw_segments = [
            {"start": 0.0, "end": 0.08, "text": "  "},
        ]

        async def transcribe(*_args):
            return raw_segments

        dependencies = CaptureDependencies(
            **{**dependencies.__dict__, "transcribe": rendered_aware_transcriber(transcribe)}
        )
        with (
            patch.dict(os.environ, TEST_VOICE_ENV),
            self.assertRaises(runner.PartialCaptureFailure) as caught,
        ):
            await capture_script(
                "android-selected-room",
                ["Question@0::answer"],
                dependencies=dependencies,
                room_close_after=None,
            )

        self.assertEqual(caught.exception.failure["message"], runner.NO_ANSWER_FAILURE)
        self.assertEqual(caught.exception.failure["segments"], raw_segments)

    async def test_capture_silence_and_malformed_pcm_emit_named_no_answer_failures(self):
        for pcm, sample_rate in (
            (pcm_windows(0, 0, 0, 0), 24000),
            (pcm_windows(0, 600), 0),
        ):
            with self.subTest(sample_rate=sample_rate):
                dependencies = self.dependencies_for_failure("other")

                class Capture:
                    async def start(self):
                        pass

                    async def result(self):
                        return pcm, sample_rate, 1, 99.0

                dependencies = CaptureDependencies(
                    **{
                        **dependencies.__dict__,
                        "capture_factory": lambda *_args: Capture(),
                    }
                )

                async def speech_end(_source):
                    return 100.0

                with (
                    patch.dict(os.environ, TEST_VOICE_ENV),
                    patch.object(runner.caller, "_speech_end_after_playout", speech_end),
                    self.assertRaises(runner.PartialCaptureFailure) as caught,
                ):
                    await capture_script(
                        "android-selected-room",
                        ["Question@0::.*"],
                        dependencies=dependencies,
                        room_close_after=None,
                    )
                self.assertEqual(caught.exception.failure["message"], runner.NO_ANSWER_FAILURE)
                self.assertEqual(caught.exception.failure["turn"], 1)
                self.assertEqual(caught.exception.turns, [])

    async def test_capture_fails_when_no_agent_audio_follows_speech_end(self):
        dependencies = self.dependencies_for_failure("other")

        class EarlyOnlyCapture:
            def __init__(self, _queue, _ended=None):
                pass

            async def start(self):
                pass

            async def result(self):
                return pcm_windows(600, 600, 0, 0, 0, 0), 24000, 1, 99.0

        async def transcribe(*_args):
            return [{"start": 0.2, "end": 0.4, "text": "Okay, I heard you."}]

        dependencies = CaptureDependencies(
            **{
                **dependencies.__dict__,
                "capture_factory": EarlyOnlyCapture,
                "transcribe": rendered_aware_transcriber(transcribe),
            }
        )

        async def speech_end(_source):
            return 100.0

        with (
            patch.dict(os.environ, TEST_VOICE_ENV),
            patch.object(runner.caller, "_speech_end_after_playout", speech_end),
            self.assertRaisesRegex(RuntimeError, "no-answer"),
        ):
            await capture_script(
                "android-selected-room",
                [r"Question@0::.*"],
                dependencies=dependencies,
                room_close_after=None,
            )

    async def test_wrong_answer_is_rejected_only_after_complete_capture(self):
        from evals.scenarios import evaluate_scenario

        dependencies = self.dependencies_for_failure("answer")
        with patch.dict(os.environ, TEST_VOICE_ENV):
            traces = await capture_script(
                "android-selected-room",
                [r"Set a timer@0::five minutes"],
                dependencies=dependencies,
                room_close_after=None,
            )

        self.assertEqual(traces[0]["transcript"], "wrong response")
        self.assertEqual(len(traces[0]["segments"]), 1)
        from evals.judge import ScriptedJudge

        with self.assertRaisesRegex(AssertionError, "judge questions"):
            evaluate_scenario(
                SCENARIOS[0], [traces[0]["transcript"]], [], None,
                judge=ScriptedJudge({"action_completed": 0.0, "timer_duration": 0.0}),
            )

    async def test_partial_capture_preserves_turn_one_and_names_turn_two_failure(self):
        cases = ("early deletion", "no post-playout audio", "tts timeout")
        for failure in cases:
            with self.subTest(failure=failure):
                dependencies = self.dependencies_for_failure("other")
                if failure == "early deletion":
                    calls = 0
                    original = dependencies.api.LiveKitAPI.list_rooms

                    async def list_rooms(api_client, request):
                        nonlocal calls
                        calls += 1
                        if calls == 1:
                            return SimpleNamespace(rooms=[])
                        return await original(api_client, request)

                    dependencies.api.LiveKitAPI.list_rooms = list_rooms
                elif failure == "no post-playout audio":
                    speech_ends = iter((0.0, 1000.0))

                    async def transcribe(*_args):
                        return [{"start": 0.1, "end": 0.5, "text": "answer"}]

                    class Capture:
                        starts = iter((10.0, 20.0))

                        def __init__(self, _queue, _ended=None):
                            pass

                        async def start(self):
                            pass

                        async def result(self):
                            return pcm_windows(0, 0, 0, 0, 0, 600, 600, *([0] * 18)), 24000, 1, next(self.starts)

                    dependencies = CaptureDependencies(
                        **{
                            **dependencies.__dict__,
                            "transcribe": rendered_aware_transcriber(transcribe),
                            "capture_factory": Capture,
                        }
                    )

                    async def speech_end(_source):
                        return next(speech_ends)

                    with patch.object(
                        runner.caller, "_speech_end_after_playout", speech_end
                    ):
                        await self.assert_partial_failure(dependencies)
                    continue
                else:
                    calls = 0

                    async def tts(_http, text):
                        nonlocal calls
                        calls += 1
                        if calls >= 2:
                            await asyncio.sleep(1)
                        return rendered_pcm(text)

                    dependencies = CaptureDependencies(
                        **{**dependencies.__dict__, "tts": tts}
                    )

                with (
                    patch.dict(os.environ, TEST_VOICE_ENV),
                    patch.object(runner, "REMOTE_OPERATION_DEADLINE_SECONDS", 0.01),
                ):
                    if failure == "tts timeout":
                        with self.assertRaises(runner.PartialCaptureFailure) as caught:
                            await capture_script(
                                "android-selected-room",
                                ["First@0::answer", "Second@0::answer"],
                                dependencies=dependencies,
                                room_close_after=None,
                            )
                        self.assertEqual(caught.exception.failure["turn"], 1)
                        self.assertEqual(
                            caught.exception.failure["message"],
                            "scripted speech synthesis for line 2 exceeded its deadline",
                        )
                        self.assertEqual(caught.exception.turns, [])
                    else:
                        await self.assert_partial_failure(dependencies)

    async def test_first_turn_tts_and_no_audio_failures_keep_named_zero_turn_envelopes(self):
        dependencies = self.dependencies_for_failure("other")

        async def stuck_tts(_http, _text):
            await asyncio.sleep(1)

        dependencies = CaptureDependencies(**{**dependencies.__dict__, "tts": stuck_tts})
        with (
            patch.dict(os.environ, TEST_VOICE_ENV),
            patch.object(runner, "REMOTE_OPERATION_DEADLINE_SECONDS", 0.01),
            self.assertRaises(runner.PartialCaptureFailure) as caught,
        ):
            await capture_script(
                "android-selected-room",
                ["First@0::answer"],
                dependencies=dependencies,
                room_close_after=None,
            )
        self.assertEqual(caught.exception.failure["turn"], 1)
        self.assertEqual(caught.exception.turns, [])

        dependencies = self.dependencies_for_failure("other")

        class Capture:
            async def start(self):
                pass

            async def result(self):
                return pcm_windows(0, 0, 0, 0, 0, 600, 600, *([0] * 18)), 24000, 1, time.monotonic() + 0.1

        async def future_speech_end(_source):
            return time.monotonic() + 1000.0

        dependencies = CaptureDependencies(
            **{
                **dependencies.__dict__,
                "capture_factory": lambda *_args: Capture(),
            }
        )
        with (
            patch.dict(os.environ, TEST_VOICE_ENV),
            patch.object(runner.caller, "_speech_end_after_playout", future_speech_end),
            self.assertRaises(runner.PartialCaptureFailure) as caught,
        ):
            await capture_script(
                "android-selected-room",
                ["First@0::answer"],
                dependencies=dependencies,
                room_close_after=None,
            )
        self.assertEqual(caught.exception.failure["turn"], 1)
        self.assertEqual(caught.exception.turns, [])
        self.assertEqual(
            caught.exception.failure["message"],
            runner.NO_ANSWER_FAILURE,
        )

    async def assert_partial_failure(self, dependencies):
        with patch.dict(os.environ, TEST_VOICE_ENV):
            with self.assertRaises(runner.PartialCaptureFailure) as caught:
                await capture_script(
                    "android-selected-room",
                    ["First@0::answer", "Second@0::answer"],
                    dependencies=dependencies,
                    room_close_after=None,
                )
        self.assertEqual(caught.exception.failure["turn"], 2)
        self.assertTrue(caught.exception.failure["message"])
        self.assertEqual(len(caught.exception.turns), 1)
        self.assertEqual(caught.exception.turns[0]["turn"], 1)
        self.assertEqual(caught.exception.turns[0]["transcript"], "answer")

    async def test_expected_hangup_timeout_preserves_the_completed_same_turn(self):
        dependencies = self.dependencies_for_failure("other")

        with (
            patch.dict(os.environ, TEST_VOICE_ENV),
            self.assertRaises(runner.PartialCaptureFailure) as caught,
        ):
            await capture_script(
                "android-selected-room",
                ["Set a timer for five minutes.@0::five minutes"],
                dependencies=dependencies,
                room_delete_deadline=0.02,
                poll_interval=0.005,
                room_close_after=1,
            )

        self.assertEqual(caught.exception.failure, {
            "turn": 1,
            "message": "room deletion was not observed before deadline",
        })
        self.assertEqual(len(caught.exception.turns), 1)
        trace = caught.exception.turns[0]
        self.assertEqual(trace["turn"], 1)
        self.assertEqual(trace["transcript"], "answer")
        self.assertGreater(trace["first_audio"], trace["speech_end"])
        self.assertIsNone(trace["room_deleted"])

    async def test_missing_audio_transcript_and_room_deletion_fail_closed(self):
        for failure, expected in (
            ("audio", "no frames"),
            ("capture", "exceeded its deadline"),
            ("transcript", "no-answer"),
            ("room", "room deletion was not observed"),
        ):
            with self.subTest(failure=failure):
                dependencies = self.dependencies_for_failure(failure)
                with self.assertRaisesRegex(RuntimeError, expected):
                    with (
                        patch.dict(os.environ, TEST_VOICE_ENV),
                        patch.object(runner, "ANSWER_CAPTURE_DEADLINE_SECONDS", 0.01),
                    ):
                        await capture_script(
                            "android-selected-room",
                            ["Question@0::answer"],
                            dependencies=dependencies,
                            room_delete_deadline=0.05,
                            poll_interval=0.01,
                            room_close_after=1,
                        )

    def test_missing_or_invalid_segment_timestamps_fail_closed(self):
        for segments in (
            [{"start": 0.1, "text": "answer"}],
            [{"start": float("nan"), "end": 0.2, "text": "answer"}],
            [{"start": 0.2, "end": 0.1, "text": "answer"}],
        ):
            with self.subTest(segments=segments), self.assertRaises(RuntimeError):
                runner._segment_start(segments)

    def test_sms_audio_retention_does_not_chmod_the_shared_parent(self):
        import stat
        import tempfile
        import wave

        with tempfile.TemporaryDirectory() as temporary:
            evidence = Path(temporary) / "retained-evidence"
            evidence.mkdir(mode=0o700)
            pcm = pcm_windows(600, 600)
            chmod = os.chmod

            def deny_parent_chmod(path, mode, *args, **kwargs):
                if Path(path) == evidence:
                    raise PermissionError("shared parent is owned by another writer")
                chmod(path, mode, *args, **kwargs)

            with patch.object(runner.os, "chmod", side_effect=deny_parent_chmod):
                runner._retain_sms_audio(
                    evidence,
                    "sms-say-back-yes",
                    "private-audio-room",
                    1,
                    "synthetic answer",
                    pcm,
                    24000,
                    1,
                )

            audio_dir = evidence / "sms-audio"
            audio_path = audio_dir / "private-audio-room-turn-001.wav"
            self.assertEqual(stat.S_IMODE(evidence.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(audio_dir.stat().st_mode), 0o700)
            with wave.open(str(audio_path), "rb") as retained:
                self.assertEqual(retained.readframes(retained.getnframes()), pcm)

    async def test_sms_audio_retention_writes_complete_wav_and_private_transcript_metadata(self):
        import json
        import stat
        import tempfile
        import wave

        dependencies = self.dependencies_for_failure("other")
        pcm = pcm_windows(0, 0, 600, 600, 0, 0, 700, 700, sample_rate=48000, channels=2)

        class StereoCapture:
            async def start(self):
                pass

            async def result(self):
                return pcm, 48000, 2, time.monotonic() + 0.1

        dependencies = CaptureDependencies(
            **{**dependencies.__dict__, "capture_factory": lambda *_args: StereoCapture()}
        )

        with tempfile.TemporaryDirectory() as temporary:
            for scenario, turn_count in (
                ("sms-say-back-yes", 2),
                ("sms-correction-new-yes", 3),
            ):
                with self.subTest(scenario=scenario):
                    evidence = Path(temporary) / scenario
                    steps = [f"SMS line {turn}@0::answer" for turn in range(1, turn_count + 1)]
                    with (
                        patch.dict(os.environ, TEST_VOICE_ENV),
                        patch.object(
                            runner.caller,
                            "_speech_end_after_playout",
                            lambda *_args: asyncio.sleep(0, result=time.monotonic() - 1),
                        ),
                    ):
                        traces = await capture_script(
                            "android-selected-room",
                            steps,
                            dependencies=dependencies,
                            room_close_after=None,
                            retain_sms_audio_dir=evidence,
                            retain_sms_audio_scenario=scenario,
                        )

                    audio_dir = evidence / "sms-audio"
                    metadata = audio_dir / "transcripts.jsonl"
                    self.assertEqual(stat.S_IMODE(evidence.stat().st_mode), 0o700)
                    self.assertEqual(stat.S_IMODE(audio_dir.stat().st_mode), 0o700)
                    self.assertEqual(stat.S_IMODE(metadata.stat().st_mode), 0o600)
                    records = [json.loads(line) for line in metadata.read_text().splitlines()]
                    self.assertEqual(len(records), turn_count)
                    for turn, (trace, record) in enumerate(zip(traces, records, strict=True), 1):
                        audio = audio_dir / record["filename"]
                        self.assertEqual(stat.S_IMODE(audio.stat().st_mode), 0o600)
                        with wave.open(str(audio), "rb") as retained:
                            self.assertEqual(retained.getnchannels(), 2)
                            self.assertEqual(retained.getsampwidth(), 2)
                            self.assertEqual(retained.getframerate(), 48000)
                            self.assertEqual(retained.readframes(retained.getnframes()), pcm)
                        self.assertEqual(record, {
                            "scenario": scenario,
                            "room": "android-selected-room",
                            "turn": turn,
                            "transcript": trace["transcript"],
                            "filename": audio.name,
                        })
                        self.assertNotIn("audio_filename", trace)

    async def test_sms_audio_survives_transcription_errors_and_empty_or_invalid_results(self):
        import json
        import tempfile
        import wave

        pcm = pcm_windows(0, 0, 600, 600, *([0] * 18))
        for failure in ("exception", "empty", "invalid"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temporary:
                dependencies = self.dependencies_for_failure("other")

                async def transcribe(*_args):
                    if failure == "exception":
                        raise RuntimeError("transcription unavailable")
                    if failure == "empty":
                        return []
                    return [{"start": 0.1, "end": 0.5}]

                class Capture:
                    async def start(self):
                        pass

                    async def result(self):
                        return pcm, 24000, 1, time.monotonic() + 0.1

                dependencies = CaptureDependencies(
                    **{
                        **dependencies.__dict__,
                        "capture_factory": lambda *_args: Capture(),
                        "transcribe": rendered_aware_transcriber(transcribe),
                    }
                )
                evidence_dir = Path(temporary) / "retained-evidence"
                with (
                    patch.dict(os.environ, TEST_VOICE_ENV),
                    patch.object(
                        runner.caller,
                        "_speech_end_after_playout",
                        lambda *_args: asyncio.sleep(0, result=time.monotonic() - 1),
                    ),
                ):
                    with self.assertRaises((RuntimeError, runner.PartialCaptureFailure)):
                        await capture_script(
                            "android-selected-room",
                            ["Question@0::answer"],
                            dependencies=dependencies,
                            room_close_after=None,
                            retain_sms_audio_dir=evidence_dir,
                            retain_sms_audio_scenario="sms-say-back-yes",
                        )

                audio_dir = evidence_dir / "sms-audio"
                audio_path = audio_dir / "android-selected-room-turn-001.wav"
                with wave.open(str(audio_path), "rb") as retained:
                    self.assertEqual(retained.readframes(retained.getnframes()), pcm)
                metadata = json.loads((audio_dir / "transcripts.jsonl").read_text())
                self.assertEqual(metadata["filename"], audio_path.name)
                self.assertEqual(metadata["transcript"], "")

    async def test_partial_sms_capture_keeps_audio_for_completed_turns(self):
        import json
        import tempfile

        dependencies = self.dependencies_for_failure("other")
        valid_pcm = pcm_windows(0, 0, 600, 600, *([0] * 18))

        class Capture:
            calls = 0

            async def start(self):
                pass

            async def result(self):
                type(self).calls += 1
                if self.calls == 2:
                    return pcm_windows(*([0] * 24)), 24000, 1, time.monotonic() + 0.1
                return valid_pcm, 24000, 1, time.monotonic() + 0.1

        dependencies = CaptureDependencies(
            **{**dependencies.__dict__, "capture_factory": lambda *_args: Capture()}
        )
        with tempfile.TemporaryDirectory() as temporary:
            evidence = Path(temporary) / "retained-evidence"
            with (
                patch.dict(os.environ, TEST_VOICE_ENV),
                patch.object(
                    runner.caller,
                    "_speech_end_after_playout",
                    lambda *_args: asyncio.sleep(0, result=time.monotonic() - 1),
                ),
            ):
                with self.assertRaises(runner.PartialCaptureFailure) as caught:
                    await capture_script(
                        "android-selected-room",
                        ["Initial message@0::answer", "Confirmation@0::answer"],
                        dependencies=dependencies,
                        room_close_after=None,
                        retain_sms_audio_dir=evidence,
                        retain_sms_audio_scenario="sms-say-back-yes",
                    )

            self.assertEqual(len(caught.exception.turns), 1)
            audio_dir = evidence / "sms-audio"
            self.assertEqual(
                {path.name for path in audio_dir.iterdir()},
                {"android-selected-room-turn-001.wav", "transcripts.jsonl"},
            )
            record = json.loads((audio_dir / "transcripts.jsonl").read_text())
            self.assertEqual(record["turn"], 1)
            self.assertEqual(record["transcript"], caught.exception.turns[0]["transcript"])

    @staticmethod
    def dependencies_for_failure(failure):
        class Room:
            remote_participants = {
                "agent": SimpleNamespace()
            }
            callbacks = {}
            local_participant = SimpleNamespace(
                publish_track=lambda *_args, **_kwargs: asyncio.sleep(
                    0,
                    result=SimpleNamespace(wait_for_subscription=lambda: asyncio.sleep(0)),
                )
            )

            def on(self, event):
                def register(callback):
                    self.callbacks[event] = callback
                    return callback

                return register

            async def connect(self, *_args, **_kwargs):
                pass

            async def disconnect(self):
                pass

        class API:
            listings = 0

            def __init__(self, *_args, **_kwargs):
                self.room = self

            async def list_rooms(self, _request):
                type(self).listings += 1
                if failure == "room-list":
                    await asyncio.sleep(1)
                return SimpleNamespace(rooms=[SimpleNamespace(name="android-selected-room")])

            async def aclose(self):
                pass

        class Token:
            def __init__(self, *_args):
                pass

            def with_identity(self, _value):
                return self

            def with_grants(self, _value):
                return self

            def to_jwt(self):
                return "token"

        rtc = SimpleNamespace(
            Room=Room,
            AudioSource=lambda *_args: SimpleNamespace(
                capture_frame=lambda *_a: asyncio.sleep(0),
                wait_for_playout=lambda: asyncio.sleep(0),
            ),
            AudioFrame=lambda *_args: object(),
            LocalAudioTrack=SimpleNamespace(create_audio_track=lambda *_args: object()),
            TrackPublishOptions=lambda **_kwargs: object(),
            TrackSource=SimpleNamespace(SOURCE_MICROPHONE=1),
            ParticipantKind=SimpleNamespace(PARTICIPANT_KIND_AGENT=1),
            TrackKind=SimpleNamespace(KIND_AUDIO=1),
        )

        class Capture:
            def __init__(self, _queue, ended=None, **_options):
                self.ended = ended

            async def start(self):
                pass

            async def result(self):
                if failure == "room-disconnect":
                    Room.callbacks["disconnected"]()
                    if self.ended is None or not self.ended.is_set():
                        raise AssertionError("room disconnect did not end the capture")
                if failure == "audio":
                    raise RuntimeError("agent audio track produced no frames")
                if failure == "capture":
                    await asyncio.sleep(1)
                return pcm_windows(0, 0, 0, 0, 0, 600, 600, *([0] * 18)), 24000, 1, time.monotonic() + 0.1

        alice_responses = iter((
            "Alice Keck Park in Santa Barbara was donated by Alice Keck.",
            "W. M. Keck was her father.",
            "Her family's wealth came from Superior Oil.",
        ))

        async def transcribe(_http, pcm, _rate, _channels):
            if pcm in RENDERED_PCM_TEXT:
                text = RENDERED_PCM_TEXT[pcm]
                return [{"start": 0.0, "end": 1.0, "text": text}]
            if failure == "transcript":
                return []
            if failure == "alice":
                text = next(alice_responses)
            else:
                text = "wrong response" if failure == "answer" else "answer"
            return [{"start": 0.1, "end": 0.5, "text": text}]

        return CaptureDependencies(
            api=SimpleNamespace(
                AccessToken=Token,
                VideoGrants=lambda **_kwargs: object(),
                LiveKitAPI=API,
                ListRoomsRequest=lambda **kwargs: SimpleNamespace(**kwargs),
            ),
            rtc=rtc,
            http=object(),
            tts=lambda _http, text: asyncio.sleep(0, result=rendered_pcm(text)),
            transcribe=rendered_aware_transcriber(transcribe),
            capture_factory=Capture,
            monotonic=time.monotonic,
            sleep=asyncio.sleep,
        )

    async def test_caller_audio_retention_records_exact_render_and_actual_push(self):
        import json
        import stat
        import tempfile

        dependencies = self.dependencies_for_failure("other")
        rendered = b"\x01\x00" * 63_365
        RENDERED_PCM_TEXT[rendered] = "Exact caller words"
        pushed = []

        class Source:
            async def capture_frame(self, frame):
                pushed.append(frame)

            async def wait_for_playout(self):
                return None

        dependencies.rtc.AudioFrame = lambda pcm, rate, channels, samples: SimpleNamespace(
            pcm=pcm, sample_rate=rate, channels=channels, samples=samples
        )
        dependencies.rtc.AudioSource = lambda *_args: Source()
        dependencies = CaptureDependencies(**{
            **dependencies.__dict__,
            "tts": lambda *_args: asyncio.sleep(
                0, result=runner.caller.TTSResponse(rendered, 200, len(rendered))
            ),
        })
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, TEST_VOICE_ENV):
            evidence = Path(temporary)
            traces = await capture_script(
                "android-selected-room", ["Exact caller words@0::answer"],
                dependencies=dependencies, room_close_after=None,
                retain_caller_audio_dir=evidence,
            )
            audio_dir = evidence / "caller-audio"
            stem = "android-selected-room-turn-001-attempt-01"
            metadata_path = audio_dir / f"{stem}.json"
            record = json.loads(metadata_path.read_text())
            self.assertEqual((audio_dir / f"{stem}-rendered.pcm").read_bytes(), rendered)
            self.assertEqual(
                (audio_dir / f"{stem}-pushed.pcm").read_bytes(),
                b"".join(frame.pcm for frame in pushed),
            )
            self.assertEqual(record, {
                "turn": 1,
                "line": "Exact caller words",
                "attempt": 1,
                "content_check_passed": True,
                "tts_http_status": 200,
                "tts_response_bytes": len(rendered),
                "pushed_frames": len(pushed),
                "pushed_samples": 63_365,
                "rendered_filename": f"{stem}-rendered.pcm",
                "pushed_filename": f"{stem}-pushed.pcm",
            })
            self.assertEqual(stat.S_IMODE(evidence.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(audio_dir.stat().st_mode), 0o700)
            self.assertEqual(record["pushed_frames"], len(pushed))
            self.assertEqual(record["pushed_samples"], sum(frame.samples for frame in pushed))
            for path in audio_dir.iterdir():
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(traces[0]["line"], "Exact caller words")
            self.assertEqual(traces[0]["tts_retry_count"], 0)

    async def test_short_preflight_render_is_retained_with_zero_push_metrics(self):
        import json
        import tempfile

        dependencies = self.dependencies_for_failure("other")
        dependencies = CaptureDependencies(**{
            **dependencies.__dict__,
            "tts": lambda *_args: asyncio.sleep(
                0, result=runner.caller.TTSResponse(b"\x01\x00", 200, 2)
            ),
        })
        with tempfile.TemporaryDirectory() as temporary:
            with (
                patch.dict(os.environ, TEST_VOICE_ENV),
                self.assertRaises(runner.PartialCaptureFailure),
            ):
                await capture_script(
                    "private-room", ["Long scripted line@0::answer"],
                    dependencies=dependencies, room_close_after=None,
                    retain_caller_audio_dir=Path(temporary),
                )

            audio_dir = Path(temporary) / "caller-audio"
            stem = "private-room-turn-001-attempt-01"
            record = json.loads((audio_dir / f"{stem}.json").read_text())
            self.assertEqual((audio_dir / f"{stem}-rendered.pcm").read_bytes(), b"\x01\x00")
            self.assertEqual((audio_dir / f"{stem}-pushed.pcm").read_bytes(), b"")
            self.assertEqual(record["line"], "Long scripted line")
            self.assertFalse(record["content_check_passed"])
            self.assertEqual(record["tts_http_status"], 200)
            self.assertEqual(record["tts_response_bytes"], 2)
            self.assertEqual(record["pushed_frames"], 0)
            self.assertEqual(record["pushed_samples"], 0)


class LocalEvalTests(unittest.TestCase):
    def test_expected_hangup_timeout_emits_failed_report_and_nonzero_exit(self):
        import io
        import json
        from contextlib import redirect_stdout

        class Stack:
            def __init__(self, **_kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def run(self, _run_id):
                return _run_context(self)

        observation = {
            "turns": [{
                "turn": 1,
                "kind": "action",
                "speech_end": 101.0,
                "speech_end_wall": 1_700_000_001.0,
                "first_audio": 102.0,
                "capture_started": 101.5,
                "segments": [{"start": 0.5, "end": 0.8, "text": "Timer set."}],
                "overlap": False,
                "confirmation": None,
                "room_deleted": None,
                "expect_confirmation": False,
                "expect_hangup": True,
                "model_calls": [{
            "id": "m1", "model": "claude-opus-5", "service_tier": None,
            "speed": None, "result_service_tier": None, "fast_mode_state": None,
        }],
            }],
            "failure": {
                "turn": 1,
                "message": "room deletion was not observed before deadline",
            },
            "product_failures": [],
            "phone_commands": [{"id": "fake-timer", "turn": 1, "kind": "timer"}],
        }
        output = io.StringIO()
        with (
            patch.object(runner, "DevStack", Stack),
            patch.object(runner, "SCENARIOS", (SCENARIOS[0],)),
            patch.object(runner, "observe_scenario", return_value=observation),
            redirect_stdout(output),
        ):
            result = runner._run_local_eval(["--live", "--runs", "1"])

        report = json.loads(output.getvalue())
        self.assertEqual(result, 1)
        self.assertFalse(report["passed"])
        failures = " ".join(report["failures"])
        self.assertIn("room deletion was not observed before deadline", failures)
        self.assertIn("expected room_deleted observation is missing", failures)

    def test_stack_setup_failure_emits_structured_failed_report(self):
        import io
        import json
        from contextlib import redirect_stdout
        from evals.dev_stack import RemoteCommandError

        diagnostic = "DISTINCTIVE_REMOTE_SETUP_FAILURE"
        scenarios = (
            SimpleNamespace(name="setup-one", turns=(), commands=(), place_query=None),
            SimpleNamespace(name="setup-two", turns=(), commands=(), place_query=None),
        )
        captured = {}
        original_score = runner.score_observations

        def capture_score(observations, *, required_runs):
            captured["observations"] = observations
            return original_score(observations, required_runs=required_runs)

        class FailingStack:
            def __init__(self, **_kwargs):
                pass

            def __enter__(self):
                raise RemoteCommandError(
                    1,
                    ["ssh", "ultraviolet", "sudo", "bash"],
                    output="",
                    stderr=f"remote setup failed: {diagnostic}",
                )

            def __exit__(self, *_args):
                raise AssertionError("failed __enter__ must clean up its own stack")

        output = io.StringIO()
        with (
            patch.object(runner, "SCENARIOS", scenarios),
            patch.object(runner, "DevStack", FailingStack),
            patch.object(runner, "score_observations", side_effect=capture_score),
            redirect_stdout(output),
        ):
            result = runner._run_local_eval(["--live", "--runs", "2"])

        report = json.loads(output.getvalue())
        self.assertEqual(result, 1)
        self.assertFalse(report["passed"])
        self.assertEqual(report["capacity_failure_count"], 0)
        self.assertIn(diagnostic, " ".join(report["failures"]))
        self.assertIn("DevStack setup failed", " ".join(report["failures"]))
        self.assertNotIn("invalid partial capture failure metadata", " ".join(report["failures"]))
        for case, report_case in zip(captured["observations"]["cases"], report["cases"], strict=True):
            self.assertEqual(len(case["runs"]), 2)
            self.assertEqual(len(report_case["run_timings"]), 2)
            for run, timing in zip(case["runs"], report_case["run_timings"], strict=True):
                self.assertIn(diagnostic, run["failure"])
                self.assertEqual(run["turns"], [])
                self.assertIsNone(timing["started_at"])
                self.assertIsInstance(timing["ended_at"], (int, float))
                self.assertEqual(timing["concurrency"], 0)

    def test_run_launch_failure_keeps_cause_and_timing(self):
        import io
        import json
        from contextlib import redirect_stdout

        scenario = SimpleNamespace(name="launch", turns=(), commands=(), place_query=None)
        captured = {}
        original_score = runner.score_observations

        def capture_score(observations, *, required_runs):
            captured["observations"] = observations
            return original_score(observations, required_runs=required_runs)

        class Batch:
            @contextmanager
            def run(self, run_id):
                if run_id == "case-1-run-1":
                    raise RuntimeError("distinctive launch exception")
                yield SimpleNamespace(run_id=run_id)

        @contextmanager
        def dev_stack(**_kwargs):
            yield Batch()

        output = io.StringIO()
        with (
            patch.object(runner, "SCENARIOS", (scenario,)),
            patch.object(runner, "DevStack", side_effect=dev_stack),
            patch.object(runner, "score_observations", side_effect=capture_score),
            redirect_stdout(output),
        ):
            result = runner._run_local_eval(["--live", "--runs", "2"])

        report = json.loads(output.getvalue())
        runs = captured["observations"]["cases"][0]["runs"]
        self.assertEqual(result, 1)
        self.assertIn("run launch failed", runs[0]["failure"])
        self.assertIn("distinctive launch exception", runs[0]["failure"])
        self.assertEqual(runs[1]["failure"], "aborted before launch: case-1-run-1 failed")
        self.assertNotIn("invalid partial capture failure metadata", " ".join(report["failures"]))
        self.assertEqual(report["capacity_failure_count"], 0)
        timings = report["cases"][0]["run_timings"]
        self.assertEqual([timing["run"] for timing in timings], [1, 2])
        self.assertIsInstance(timings[0]["started_at"], (int, float))
        self.assertIsInstance(timings[0]["ended_at"], (int, float))
        self.assertGreaterEqual(timings[0]["concurrency"], 1)
        self.assertIsNone(timings[1]["started_at"])
        self.assertIsInstance(timings[1]["ended_at"], (int, float))
        self.assertEqual(timings[1]["concurrency"], 0)

    def test_eval_json_scrubs_assignment_json_and_header_credentials(self):
        import io
        import json
        from contextlib import redirect_stdout

        secrets = (
            "bare-assignment-secret",
            "double-quoted-secret",
            "single-quoted-secret",
            "json-secret",
            "single-json-secret",
            "colon-secret",
            "export-secret",
            "patchbay-header-secret",
            "authorization-header-secret",
            "api-header-secret",
        )
        diagnostic = "DISTINCTIVE-CAUSE\n" + "\n".join((
            f"API_KEY={secrets[0]}",
            f'LIVEKIT_API_SECRET="{secrets[1]}"',
            f"LIVEKIT_AUTH_TOKEN='{secrets[2]}'",
            f'{{"LIVEKIT_API_SECRET": "{secrets[3]}"}}',
            f"{{'LIVEKIT_API_KEY': '{secrets[4]}'}}",
            f"VOICE_TOKEN: {secrets[5]}",
            f"export DEVICE_PASSWORD={secrets[6]}",
            f"X-Patchbay-Key: {secrets[7]}",
            f"Authorization: Bearer {secrets[8]}",
            f"x-api-key: {secrets[9]}",
        ))

        class Stack:
            def __init__(self, **_kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def run(self, _run_id):
                return _run_context(self)

        output = io.StringIO()
        with (
            patch.object(runner, "DevStack", Stack),
            patch.object(runner, "observe_scenario", side_effect=RuntimeError(diagnostic)),
            redirect_stdout(output),
        ):
            result = runner._run_local_eval(["--live", "--runs", "1"])

        serialized = output.getvalue()
        report = json.loads(serialized)
        self.assertEqual(result, 1)
        self.assertIn("DISTINCTIVE-CAUSE", serialized)
        self.assertFalse(report["passed"])
        for secret in secrets:
            self.assertNotIn(secret, serialized)


class ScenarioObservationTests(unittest.TestCase):
    def test_direct_turn_accepts_missing_optional_sdk_record(self):
        import json
        import subprocess
        from subprocess import CompletedProcess

        expectation = TurnExpectation((QuestionSpec(
            "claims", {"required": ["the answer is forty-two"], "rejected": []}
        ),))
        scenario = type(SCENARIOS[0])(
            name="direct-answer",
            caller_lines=("What is the answer?",),
            turns=(expectation,),
            commands=(),
            room_close_after=None,
        )
        room = "direct-answer-room"
        trace = {
            "turn": 1,
            "room": room,
            "line": scenario.caller_lines[0],
            "transcript": "The answer is forty-two.",
            "speech_started_at": 100.0,
            "speech_end": 101.0,
            "speech_end_wall": 1_700_000_001.0,
            "first_audio": 102.0,
            "overlap": False,
            "capture_started": 101.5,
            "segments": [{"start": 0.2, "end": 0.8, "text": "The answer is forty-two."}],
            "room_deleted": None,
        }
        record_path = f"records/voice-{room}.jsonl"

        class Stack:
            base_url = "http://127.0.0.1:8485"

            def start_worker(self, _room):
                pass

            def run_voice(self, command, *, token, livekit_url):
                return CompletedProcess(command, 0, json.dumps({"turns": [trace]}), "")

            def run_remote(self, command):
                path = command[-1]
                if path == "voice/evals/phone.jsonl":
                    return CompletedProcess(command, 0, "", "")
                if path == "voice/evals/delegations.jsonl":
                    return CompletedProcess(command, 0, "", "")
                if path == record_path:
                    raise subprocess.CalledProcessError(
                        1,
                        ["ssh", "ultraviolet", "bash", "-s"],
                        output="",
                        stderr=f"cat: {record_path}: No such file or directory\n",
                    )
                raise AssertionError(f"unexpected remote command {command!r}")

        with patch.object(
            runner,
            "_voice_token",
            return_value={"token": "a.b.c", "room": room, "url": "wss://livekit.invalid"},
        ):
            observation = runner.observe_scenario(
                scenario, Stack(), judge=scripted_yes_judge()
            )

        self.assertEqual(observation["turns"][0]["transcript"], "The answer is forty-two.")
        self.assertEqual(observation["turns"][0]["model_calls"], [])
        self.assertEqual(observation["phone_commands"], [])

    def test_remote_artifact_failures_name_path_and_scrub_stderr(self):
        import json
        import subprocess
        from subprocess import CompletedProcess

        expectation = TurnExpectation((QuestionSpec(
            "claims", {"required": ["the answer is forty-two"], "rejected": []}
        ),))
        scenario = type(SCENARIOS[0])(
            name="direct-answer",
            caller_lines=("What is the answer?",),
            turns=(expectation,),
            commands=(),
            room_close_after=None,
        )
        room = "artifact-error-room"
        trace = {
            "turn": 1,
            "room": room,
            "line": scenario.caller_lines[0],
            "transcript": "The answer is forty-two.",
            "speech_started_at": 100.0,
            "speech_end": 101.0,
            "speech_end_wall": 1_700_000_001.0,
            "first_audio": 102.0,
            "overlap": False,
            "capture_started": 101.5,
            "segments": [{"start": 0.2, "end": 0.8, "text": "The answer is forty-two."}],
            "room_deleted": None,
        }
        paths = (
            "voice/evals/phone.jsonl",
            "voice/evals/delegations.jsonl",
            f"records/voice-{room}.jsonl",
        )
        for failed_path in paths:
            class Stack:
                base_url = "http://127.0.0.1:8485"

                def start_worker(self, _room):
                    pass

                def run_voice(self, command, *, token, livekit_url):
                    return CompletedProcess(command, 0, json.dumps({"turns": [trace]}), "")

                def run_remote(self, command):
                    path = command[-1]
                    if path == failed_path:
                        raise subprocess.CalledProcessError(
                            255,
                            ["ssh", "ultraviolet", "bash", "-s"],
                            output="",
                            stderr="Permission denied; Authorization: Bearer secret-value\\n",
                        )
                    if path == "voice/evals/phone.jsonl":
                        return CompletedProcess(command, 0, "", "")
                    if path == "voice/evals/delegations.jsonl":
                        return CompletedProcess(command, 0, "", "")
                    if path == f"records/voice-{room}.jsonl":
                        return CompletedProcess(command, 0, "", "")
                    raise AssertionError(f"unexpected remote command {command!r}")

            with patch.object(
                runner,
                "_voice_token",
                return_value={"token": "a.b.c", "room": room, "url": "wss://livekit.invalid"},
            ), self.subTest(path=failed_path):
                with self.assertRaises(RuntimeError) as raised:
                    runner.observe_scenario(scenario, Stack())
            self.assertIn(failed_path, str(raised.exception))
            self.assertNotIsInstance(raised.exception, subprocess.CalledProcessError)
            self.assertNotIn("secret-value", str(raised.exception))

    def test_missing_phone_and_marker_artifacts_fail_closed(self):
        import subprocess

        for path, label in (
            ("voice/evals/phone.jsonl", "fake phone log"),
            ("voice/evals/delegations.jsonl", "delegation marker log"),
        ):
            class Stack:
                def run_remote(self, command):
                    raise subprocess.CalledProcessError(
                        1,
                        ["ssh", "ultraviolet", "bash", "-s"],
                        output="",
                        stderr=f"cat: {path}: No such file or directory\\n",
                    )

            with self.subTest(path=path), self.assertRaises(RuntimeError) as raised:
                runner._remote_artifact_text(Stack(), path, label)
            self.assertIn(path, str(raised.exception))

    def test_turn_kinds_cover_search_action_and_search_only_scenarios(self):
        self.assertEqual(
            [runner._turn_kind(SCENARIOS[2], index) for index in (1, 2)],
            ["search", "action"],
        )
        self.assertEqual(
            [runner._turn_kind(SCENARIOS[5], index) for index in (1, 2, 3)],
            ["search", "search", "search"],
        )
        self.assertEqual(
            [runner._turn_kind(SCENARIOS[0], 1), runner._turn_kind(SCENARIOS[3], 1)],
            ["action", "search"],
        )

    def test_partial_observation_keeps_completed_wrong_answer_as_product_failure(self):
        import json
        from subprocess import CompletedProcess

        scenario = SCENARIOS[2]
        grant = {
            "token": "header.payload.signature",
            "room": "partial-product-room",
            "url": "wss://livekit.invalid",
        }
        trace = {
            "turn": 1,
            "room": grant["room"],
            "line": scenario.caller_lines[0],
            "transcript": "Wrong park.",
            "speech_started_at": 100.0,
            "speech_end": 101.0,
            "speech_end_wall": 1_700_000_001.0,
            "first_audio": 102.0,
            "overlap": False,
            "capture_started": 101.5,
            "segments": [{"start": 0.2, "end": 0.5, "text": "Wrong park."}],
            "room_deleted": None,
        }
        capture = {
            "turns": [trace],
            "failure": {
                "turn": 2,
                "message": "answer transcription exceeded its deadline",
                "speech_started_at": 200.0,
                "segments": [{"start": 0.0, "end": 0.2, "text": "partial"}],
            },
        }
        record = "".join(
            json.dumps(message) + "\n"
            for message in (
                {"type": "stream_event", "event": {"type": "message_start", "message": {"id": "m1", "model": "claude-opus-5"}}},
                {"type": "result", "session_id": "voice-partial-product-room"},
                {"type": "stream_event", "event": {"type": "message_start", "message": {"id": "m2", "model": "claude-opus-5"}}},
                {"type": "result", "session_id": "voice-partial-product-room"},
            )
        )
        delegation_markers = (
            '{"room":"partial-product-room","id":"d1","created_at":100.5}\n'
            '{"room":"partial-product-room","id":"d2","created_at":200.5}\n'
        )

        class Stack:
            base_url = "http://127.0.0.1:8485"

            def start_worker(self, _room):
                pass

            def run_voice(self, command, *, token, livekit_url):
                return CompletedProcess(command, 0, json.dumps(capture), "")

            def run_remote(self, command):
                if command == ["sudo", "cat", "voice/evals/phone.jsonl"]:
                    output = ""
                elif command == ["sudo", "cat", "voice/evals/delegations.jsonl"]:
                    output = delegation_markers
                elif command == ["sudo", "cat", "records/voice-partial-product-room.jsonl"]:
                    output = record
                else:
                    raise AssertionError(f"unexpected remote command {command!r}")
                return CompletedProcess(command, 0, output, "")

        from evals.judge import ScriptedJudge

        with patch.object(runner, "_voice_token", return_value=grant):
            observation = runner.observe_scenario(
                scenario, Stack(), judge=ScriptedJudge({"place_named": 0.0})
            )

        self.assertEqual(observation["turns"][0]["model_calls"], [{
            "id": "m1", "model": "claude-opus-5", "service_tier": None,
            "speed": None, "result_service_tier": None,
        }])
        self.assertEqual(observation["failure"], capture["failure"])
        product_failures = observation["product_failures"]
        self.assertTrue(any(failure["turn"] == 1 for failure in product_failures))
        self.assertTrue(any("judge questions" in failure["message"] for failure in product_failures))

    def test_complete_wrong_place_and_missing_sms_confirmation_keep_full_evidence(self):
        import json
        from subprocess import CompletedProcess
        from evals.judge import ScriptedJudge

        def observe_fixture(scenario, transcripts, phone_payloads, tool_payloads, judge):
            room = "complete-product-room"
            traces = []
            for index, transcript in enumerate(transcripts, 1):
                started = float(index * 100)
                traces.append({
                    "turn": index,
                    "room": room,
                    "line": scenario.caller_lines[index - 1],
                    "transcript": transcript,
                    "speech_started_at": started,
                    "speech_end": started + 1.0,
                    "speech_end_wall": started + 1.0,
                    "first_audio": started + 2.0,
                    "overlap": False,
                    "capture_started": started + 1.5,
                    "segments": [{"start": 0.2, "end": 0.6, "text": transcript}],
                    "room_deleted": started + 3.0 if index == len(transcripts) else None,
                })
            phone_log = []
            for index, payload in enumerate(phone_payloads, 1):
                command = {"id": f"phone-{index}", **payload}
                phone_log.extend((
                    {"event": "command", "command": command, "received_at": float(index * 100 + 1)},
                    {"event": "result", "result": {"id": command["id"], "status": "ok", "detail": "Fake phone completed"}},
                ))
            record = []
            marker_log = []
            for index, payload in enumerate(tool_payloads, 1):
                record.extend((
                    {"type": "stream_event", "event": {"type": "message_start", "message": {"id": f"m{index}", "model": "claude-opus-5"}}},
                ))
                if payload is not None:
                    name, arguments = payload
                    record.append({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"t{index}", "name": f"mcp__mentat__{name}", "input": arguments}]}})
                record.append({"type": "result", "session_id": "voice-" + room})
                marker_log.append({"room": room, "id": f"d{index}", "created_at": index * 100 + 0.5})
            capture = json.dumps({"turns": traces})
            encoded_record = "".join(json.dumps(item) + "\n" for item in record)
            encoded_phone = "".join(json.dumps(item) + "\n" for item in phone_log)
            encoded_markers = "".join(json.dumps(item) + "\n" for item in marker_log)

            class Stack:
                base_url = "http://127.0.0.1:8485"

                def start_worker(self, _room):
                    pass

                def run_voice(self, command, *, token, livekit_url):
                    return CompletedProcess(command, 0, capture, "")

                def run_remote(self, command):
                    outputs = {
                        "voice/evals/phone.jsonl": encoded_phone,
                        "voice/evals/delegations.jsonl": encoded_markers,
                        f"records/voice-{room}.jsonl": encoded_record,
                    }
                    key = command[-1]
                    if key not in outputs:
                        raise AssertionError(f"unexpected remote command {command!r}")
                    return CompletedProcess(command, 0, outputs[key], "")

            with patch.object(
                runner, "_voice_token", return_value={"token": "a.b.c", "room": room, "url": "wss://livekit.invalid"}
            ):
                return runner.observe_scenario(scenario, Stack(), judge=judge)

        place = SCENARIOS[2]
        wrong_place = observe_fixture(
            place,
            ["Wrong Park is in Santa Barbara.", "Taking you to Wrong Park."],
            [
                {"kind": "location", "query": place.place_query},
                {"kind": "navigate", "name": "Wrong Park", "address": "1 Main St", "place_id": "wrong", "lat": 34.4, "lng": -119.7},
            ],
            [
                ("find_places", {"query": place.place_query}),
                ("navigate_to", {"name": "Wrong Park", "address": "1 Main St", "place_id": "wrong", "lat": 34.4, "lng": -119.7}),
            ],
            scripted_yes_judge(),
        )
        self.assertEqual(len(wrong_place["turns"]), 2)
        self.assertEqual([len(turn["model_calls"]) for turn in wrong_place["turns"]], [1, 1])
        self.assertEqual([command["kind"] for command in wrong_place["phone_commands"]], ["location", "navigate"])
        self.assertTrue(any(item["turn"] == 2 and "unexpected place name" in item["message"] for item in wrong_place["product_failures"]))
        from evals.report import score_observations

        place_report = score_observations(
            {"cases": [{"name": place.name, "runs": [wrong_place]}]},
            required_runs=1,
        )
        self.assertFalse(place_report["passed"])
        self.assertEqual(len(place_report["cases"][0]["turns"]), 2)
        self.assertEqual(place_report["cases"][0]["turns"][1]["model_call_count"], 1)
        self.assertEqual(place_report["cases"][0]["turns"][0]["latency_seconds"]["first_audio"], 1.0)
        self.assertTrue(any("unexpected place name" in failure for failure in place_report["failures"]))

        sms = SCENARIOS[3]
        missing_prompt = observe_fixture(
            sms,
            ["I can text +1-202-555-0142: I will be there at six.", "Sent that message."],
            [],
            [None, None],
            ScriptedJudge({
                "sms_recipient": 1.0,
                "sms_body": 1.0,
                "sms_confirmation": 0.0,
                "sms_sent": 1.0,
            }),
        )
        self.assertEqual(len(missing_prompt["turns"]), 2)
        self.assertIsNone(missing_prompt["turns"][0]["confirmation"])
        self.assertTrue(any(item["turn"] == 1 and "judge questions" in item["message"] for item in missing_prompt["product_failures"]))
        sms_report = score_observations(
            {"cases": [{"name": sms.name, "runs": [missing_prompt]}]},
            required_runs=1,
        )
        self.assertFalse(sms_report["passed"])
        self.assertEqual(len(sms_report["cases"][0]["turns"]), 2)
        self.assertEqual(sms_report["cases"][0]["turns"][0]["model_call_count"], 1)
        sms_failures = " ".join(sms_report["failures"])
        self.assertIn("judge questions", sms_failures)
        self.assertIn("confirmation observation is missing", sms_failures)

    def test_spanish_caller_rendering_matches_accented_transcription(self):
        self.assertTrue(
            runner._rendered_content_matches(
                "¿Cuál es la capital de Francia?",
                [{"text": "Cuál es la capital de Francia."}],
            )
        )
        self.assertFalse(
            runner._rendered_content_matches(
                "¿Cuál es la capital de Francia?",
                [{"text": "Cuál es la capital de España."}],
            )
        )

    def test_every_scenario_script_fits_the_single_room_capture_format(self):
        for scenario in SCENARIOS:
            with self.subTest(scenario=scenario.name):
                steps = runner._scenario_steps(scenario)
                self.assertEqual(len(steps), len(scenario.caller_lines))
                self.assertEqual(
                    [runner.caller.parse_step(step)[1] for step in steps],
                    list(scenario.caller_lines),
                )
                if scenario.name == "spanish-language-switch":
                    self.assertEqual(
                        [runner.caller.parse_step_language(step) for step in steps],
                        ["en", "es", "en", "en", "es"],
                    )

    def test_spanish_interpreter_trace_requires_stt_modes_voices_reply_ids_and_no_phone_commands(self):
        scenario = SimpleNamespace(
            name="spanish-interpreter",
            caller_lines=(
                "Please interpret for a Spanish-speaking gardener.",
                "La planta necesita agua.",
                "The soil is dry.",
                "Pon un temporizador de cinco minutos.",
                "Dijo: deja de traducir.",
                "I'm done interpreting.",
            ),
            caller_languages=("en", "es", "en", "es", "es", "en"),
            reply_languages=("es", "en", "es", "en", "en", "en"),
            voice_mode_expectations=("es", "en"),
        )
        entries = [
            {"room": "interpreter-room", "event": "mode", "mode": "interpreter", "language": "es", "voice_id": "spanish-library", "created_at": 101.0, "lookup_ms": 24.5, "selection": "resolved"},
            {"room": "interpreter-room", "event": "mode", "mode": "normal", "language": "en", "voice_id": "english-default", "created_at": 106.0, "lookup_ms": 0.0, "selection": "default"},
            *[
                {"room": "interpreter-room", "event": "speech", "reply": index, "turn_id": f"turn-{index}", "language": language, "voice_id": voice, "created_at": timestamp}
                for index, (language, voice, timestamp) in enumerate(
                    zip(
                        scenario.reply_languages,
                        ("spanish-library", "english-default", "spanish-library", "english-default", "english-default", "english-default"),
                        (102.0, 103.0, 104.0, 105.0, 105.5, 107.0),
                        strict=True,
                    ),
                    1,
                )
            ],
        ]
        phone_commands = []

        failures, lookup_ms = runner._spanish_interpreter_evidence_failures(
            scenario, "interpreter-room", entries, list(scenario.caller_lines), phone_commands
        )
        self.assertEqual(failures, [])
        self.assertEqual(lookup_ms, 24.5)

        invalid_evidence = (
            ([*entries[:3], *entries[4:]], list(scenario.caller_lines), phone_commands, "reply 2"),
            (entries, [*scenario.caller_lines[:3], "Set a five minute timer.", *scenario.caller_lines[4:]], phone_commands, "turn 4"),
            ([*entries[:1], *entries[2:]], list(scenario.caller_lines), phone_commands, "mode transitions"),
            ([{**entry, "mode": "conversation"} if entry.get("event") == "mode" and entry.get("language") == "es" else entry for entry in entries], list(scenario.caller_lines), phone_commands, "interpreter/es"),
            ([*entries, {**entries[0], "created_at": 108.0}], list(scenario.caller_lines), phone_commands, "mode transitions"),
            ([*entries[:1], {**entries[1], "created_at": 105.25}, *entries[2:]], list(scenario.caller_lines), phone_commands, "normal/en transition"),
            ([*entries[:2], {**entries[2], "language": "en"}, *entries[3:]], list(scenario.caller_lines), phone_commands, "reply 1"),
            ([*entries[:2], {**entries[2], "voice_id": "english-default"}, *entries[3:]], list(scenario.caller_lines), phone_commands, "reply 1"),
            ([*entries[:3], {**entries[3], "voice_id": "spanish-library"}, *entries[4:]], list(scenario.caller_lines), phone_commands, "reply 2"),
            ([*entries[:2], *entries[3:]], list(scenario.caller_lines), phone_commands, "reply 1 is missing"),
            ([*entries, {**entries[2], "reply": 2, "created_at": 108.0}], list(scenario.caller_lines), phone_commands, "duplicate speech reply order"),
            ([*entries[:3], entries[4], entries[3], *entries[5:]], list(scenario.caller_lines), phone_commands, "out of order"),
            ([*entries[:2], {**entries[2], "turn_id": ""}, *entries[3:]], list(scenario.caller_lines), phone_commands, "turn id"),
            ([*entries[:2], *entries[2:4], {**entries[4], "turn_id": "turn-2"}, *entries[5:]], list(scenario.caller_lines), phone_commands, "turn id is shared"),
            (entries, list(scenario.caller_lines), [{"kind": "timer", "turn": 4}], "command(s)"),
        )
        for changed_entries, sidecars, commands, expected in invalid_evidence:
            with self.subTest(expected=expected):
                failures, _ = runner._spanish_interpreter_evidence_failures(
                    scenario, "interpreter-room", changed_entries, sidecars, commands
                )
                self.assertTrue(any(expected in failure.lower() for failure in failures), failures)

    def test_spanish_interpreter_requires_final_english_segment_after_normal_transition(self):
        scenario = SimpleNamespace(
            caller_lines=(
                "Please interpret for a Spanish-speaking gardener.",
                "La planta necesita agua.",
                "The soil is dry.",
                "Pon un temporizador de cinco minutos.",
                "Dijo: deja de traducir.",
                "I'm done interpreting.",
            ),
            caller_languages=("en", "es", "en", "es", "es", "en"),
            reply_languages=("es", "en", "es", "en", "en", "en"),
            voice_mode_expectations=("es", "en"),
        )
        entries = [
            {"room": "interpreter-room", "event": "mode", "mode": "interpreter", "language": "es", "voice_id": "spanish-library", "created_at": 101.0, "lookup_ms": 24.5, "selection": "resolved"},
            {"room": "interpreter-room", "event": "mode", "mode": "normal", "language": "en", "voice_id": "english-default", "created_at": 106.0, "lookup_ms": 0.0, "selection": "default"},
            *[
                {"room": "interpreter-room", "event": "speech", "reply": index, "turn_id": f"turn-{index}", "language": language, "voice_id": voice, "created_at": timestamp}
                for index, (language, voice, timestamp) in enumerate(
                    zip(
                        scenario.reply_languages[:5],
                        ("spanish-library", "english-default", "spanish-library", "english-default", "english-default"),
                        (102.0, 103.0, 104.0, 105.0, 105.5),
                        strict=True,
                    ),
                    1,
                )
            ],
            {"room": "interpreter-room", "event": "speech", "reply": 6, "turn_id": "turn-6", "language": "en", "voice_id": "english-default", "created_at": 105.75},
            {"room": "interpreter-room", "event": "speech", "reply": 6, "turn_id": "turn-6", "language": "en", "voice_id": "english-default", "created_at": 107.0},
        ]

        failures, lookup_ms = runner._spanish_interpreter_evidence_failures(
            scenario,
            "interpreter-room",
            entries,
            list(scenario.caller_lines),
            [],
        )

        self.assertEqual(failures, [])
        self.assertEqual(lookup_ms, 24.5)

        invalid_entries = (
            ([*entries[:-1]], "post-normal"),
            ([*entries[:-1], {**entries[-1], "language": "es"}], "wrong language"),
            ([*entries[:-1], {**entries[-1], "voice_id": "spanish-library"}], "wrong voice"),
            ([entries[0], {**entries[1], "created_at": 105.25}, *entries[2:]], "normal/en transition"),
        )
        for changed_entries, expected in invalid_entries:
            with self.subTest(expected=expected):
                failures, _ = runner._spanish_interpreter_evidence_failures(
                    scenario,
                    "interpreter-room",
                    changed_entries,
                    list(scenario.caller_lines),
                    [],
                )
                self.assertTrue(any(expected in failure.lower() for failure in failures), failures)

    def test_spanish_interpreter_allows_default_voice_ack_before_translation_in_reply_group(self):
        scenario = SimpleNamespace(
            caller_lines=(
                "Please interpret for a Spanish-speaking gardener.",
                "La planta necesita agua.",
                "The soil is dry.",
                "Pon un temporizador de cinco minutos.",
                "Dijo: deja de traducir.",
                "I'm done interpreting.",
            ),
            caller_languages=("en", "es", "en", "es", "es", "en"),
            reply_languages=("es", "en", "es", "en", "en", "en"),
            voice_mode_expectations=("es", "en"),
        )
        entries = [
            {"room": "interpreter-room", "event": "mode", "mode": "interpreter", "language": "es", "voice_id": "spanish-library", "created_at": 101.0, "lookup_ms": 24.5, "selection": "resolved"},
            {"room": "interpreter-room", "event": "mode", "mode": "normal", "language": "en", "voice_id": "english-default", "created_at": 106.0, "lookup_ms": 0.0, "selection": "default"},
            {"room": "interpreter-room", "event": "speech", "reply": 1, "turn_id": "turn-1", "language": "en", "voice_id": "english-default", "created_at": 100.5},
            {"room": "interpreter-room", "event": "speech", "reply": 1, "turn_id": "turn-1", "language": "es", "voice_id": "spanish-library", "created_at": 101.5},
            *[
                {"room": "interpreter-room", "event": "speech", "reply": index, "turn_id": f"turn-{index}", "language": language, "voice_id": voice, "created_at": timestamp}
                for index, (language, voice, timestamp) in enumerate(
                    zip(
                        scenario.reply_languages[1:],
                        ("english-default", "spanish-library", "english-default", "english-default", "english-default"),
                        (102.5, 103.5, 104.5, 105.5, 107.0),
                        strict=True,
                    ),
                    2,
                )
            ],
        ]

        failures, lookup_ms = runner._spanish_interpreter_evidence_failures(
            scenario,
            "interpreter-room",
            entries,
            list(scenario.caller_lines),
            [],
        )

        self.assertEqual(failures, [])
        self.assertEqual(lookup_ms, 24.5)

        invalid_entries = (
            ([*entries[:2], {**entries[2], "voice_id": "spanish-library"}, *entries[3:]], "wrong voice"),
            (
                [
                    *entries[:5],
                    {
                        **entries[3],
                        "language": "en",
                        "voice_id": "english-default",
                        "created_at": 101.75,
                    },
                    *entries[5:],
                ],
                "wrong language",
            ),
            ([*entries[:3], *entries[4:]], "no Spanish speech after interpreter mode"),
        )
        for changed_entries, expected in invalid_entries:
            with self.subTest(expected=expected):
                failures, _ = runner._spanish_interpreter_evidence_failures(
                    scenario,
                    "interpreter-room",
                    changed_entries,
                    list(scenario.caller_lines),
                    [],
                )
                self.assertTrue(any(expected in failure for failure in failures), failures)

    def test_spanish_interpreter_allows_tagged_english_meta_after_mode_before_spanish_translation(self):
        scenario = SimpleNamespace(
            caller_lines=(
                "Please interpret for a Spanish-speaking gardener.",
                "La planta necesita agua.",
                "The soil is dry.",
                "Pon un temporizador de cinco minutos.",
                "Dijo: deja de traducir.",
                "I'm done interpreting.",
            ),
            caller_languages=("en", "es", "en", "es", "es", "en"),
            reply_languages=("es", "en", "es", "en", "en", "en"),
            voice_mode_expectations=("es", "en"),
        )
        entries = [
            {"room": "interpreter-room", "event": "mode", "mode": "interpreter", "language": "es", "voice_id": "spanish-library", "created_at": 101.0, "lookup_ms": 24.5, "selection": "resolved"},
            {"room": "interpreter-room", "event": "mode", "mode": "normal", "language": "en", "voice_id": "english-default", "created_at": 106.0, "lookup_ms": 0.0, "selection": "default"},
            {"room": "interpreter-room", "event": "speech", "reply": 1, "turn_id": "turn-1", "language": "en", "voice_id": "english-default", "created_at": 100.5},
            {"room": "interpreter-room", "event": "speech", "reply": 1, "turn_id": "turn-1", "language": "en", "voice_id": "english-default", "created_at": 101.25},
            {"room": "interpreter-room", "event": "speech", "reply": 1, "turn_id": "turn-1", "language": "es", "voice_id": "spanish-library", "created_at": 101.5},
            *[
                {"room": "interpreter-room", "event": "speech", "reply": index, "turn_id": f"turn-{index}", "language": language, "voice_id": voice, "created_at": timestamp}
                for index, (language, voice, timestamp) in enumerate(
                    zip(
                        scenario.reply_languages[1:],
                        ("english-default", "spanish-library", "english-default", "english-default", "english-default"),
                        (102.0, 103.0, 104.0, 105.0, 107.0),
                        strict=True,
                    ),
                    2,
                )
            ],
        ]

        failures, _ = runner._spanish_interpreter_evidence_failures(
            scenario, "interpreter-room", entries, list(scenario.caller_lines), []
        )

        self.assertEqual(failures, [])

        invalid_entries = (
            ([*entries[:3], {**entries[3], "voice_id": "spanish-library"}, *entries[4:]], "wrong voice"),
            ([*entries[:4], *entries[5:]], "no Spanish speech after interpreter mode"),
        )
        for changed_entries, expected in invalid_entries:
            with self.subTest(expected=expected):
                failures, _ = runner._spanish_interpreter_evidence_failures(
                    scenario, "interpreter-room", changed_entries, list(scenario.caller_lines), []
                )
                self.assertTrue(any(expected in failure for failure in failures), failures)

    def test_spanish_interpreter_observation_reads_committed_stt_and_fake_phone_log(self):
        import json
        import subprocess
        from subprocess import CompletedProcess

        scenario = SimpleNamespace(
            name="spanish-interpreter",
            caller_lines=(
                "Please interpret for a Spanish-speaking gardener.",
                "La planta necesita agua.",
                "The soil is dry.",
                "Pon un temporizador de cinco minutos.",
                "Dijo: deja de traducir.",
                "I'm done interpreting.",
            ),
            caller_languages=("en", "es", "en", "es", "es", "en"),
            reply_languages=("es", "en", "es", "en", "en", "en"),
            voice_mode_expectations=("es", "en"),
            turns=tuple(
                TurnExpectation((QuestionSpec("interpreter_turn", {"turn": index}),))
                for index in range(1, 7)
            ),
            room_close_after=6,
            commands=(),
        )
        room = "spanish-interpreter-room"
        traces = [
            {
                "turn": index,
                "room": room,
                "line": line,
                "transcript": "Ok.",
                "speech_started_at": 100.0 + index,
                "speech_end": 100.3 + index,
                "speech_end_wall": 1_700_000_000.3 + index,
                "first_audio": 101.0 + index,
                "capture_started": 100.0 + index,
                "overlap": False,
                "segments": [{"start": 0.6, "end": 0.8, "text": "Ok."}],
                "room_deleted": 108.0 if index == 6 else None,
            }
            for index, line in enumerate(scenario.caller_lines, 1)
        ]
        voice_entries = [
            {"room": room, "event": "mode", "mode": "interpreter", "language": "es", "voice_id": "spanish-library", "created_at": 101.0, "lookup_ms": 24.5, "selection": "resolved"},
            {"room": room, "event": "mode", "mode": "normal", "language": "en", "voice_id": "english-default", "created_at": 106.0, "lookup_ms": 0.0, "selection": "default"},
            *[
                {"room": room, "event": "speech", "reply": index, "turn_id": f"turn-{index}", "language": language, "voice_id": voice, "created_at": timestamp}
                for index, (language, voice, timestamp) in enumerate(
                    zip(
                        scenario.reply_languages,
                        ("spanish-library", "english-default", "spanish-library", "english-default", "english-default", "english-default"),
                        (102.0, 103.0, 104.0, 105.0, 105.5, 107.0),
                        strict=True,
                    ),
                    1,
                )
            ],
        ]

        class Stack:
            base_url = "http://127.0.0.1:8485"

            def start_worker(self, _room):
                pass

            def run_voice(self, command, *, token, livekit_url):
                return CompletedProcess(command, 0, json.dumps({"turns": traces}), "")

            def run_remote(self, command):
                path = command[-1]
                if path == "voice/evals/phone.jsonl":
                    return CompletedProcess(command, 0, "", "")
                if path == "voice/evals/voice-modes.jsonl":
                    return CompletedProcess(command, 0, "".join(json.dumps(row) + "\n" for row in voice_entries), "")
                if path == "voice/evals/delegations.jsonl":
                    return CompletedProcess(command, 0, "", "")
                if path == f"records/voice-{room}.jsonl":
                    raise subprocess.CalledProcessError(1, command, output="", stderr=f"cat: {path}: No such file or directory")
                prefix = "voice/evals/retained-evidence/input-audio/"
                if path.startswith(prefix) and path.endswith(".txt"):
                    index = int(path.rsplit("-", 1)[1][:-4])
                    return CompletedProcess(command, 0, scenario.caller_lines[index - 1], "")
                raise AssertionError(f"unexpected remote artifact {path!r}")

        with patch.object(
            runner,
            "_voice_token",
            return_value={"token": "a.b.c", "room": room, "url": "wss://livekit.invalid"},
        ):
            observation = runner.observe_scenario(
                scenario, Stack(), judge=scripted_yes_judge()
            )

        self.assertNotIn("product_failures", observation)
        self.assertEqual(observation["phone_commands"], [])
        self.assertEqual(observation["first_spanish_lookup_ms"], 24.5)
        self.assertEqual(len(observation["turns"]), 6)

    def test_spanish_language_evidence_accepts_only_mode_correct_reply_segments(self):
        scenario = next(s for s in SCENARIOS if s.name == "spanish-language-switch")
        records = [
            {"room": "switch-room", "event": "mode", "mode": "conversation", "language": "es", "voice_id": "spanish-library", "created_at": 102.0, "lookup_ms": 24.5, "selection": "resolved"},
            {"room": "switch-room", "event": "mode", "mode": "normal", "language": "en", "voice_id": "english-default", "created_at": 104.0, "lookup_ms": 0.0, "selection": "default"},
            {"room": "switch-room", "event": "mode", "mode": "conversation", "language": "es", "voice_id": "spanish-library", "created_at": 105.0, "lookup_ms": 0.0, "selection": "reused"},
            {"room": "switch-room", "event": "speech", "reply": 1, "turn_id": "turn-1", "language": "en", "voice_id": "english-default", "created_at": 101.0},
            {"room": "switch-room", "event": "speech", "reply": 1, "turn_id": "turn-1", "language": "es", "voice_id": "spanish-library", "created_at": 103.0},
            *[
                {"room": "switch-room", "event": "speech", "reply": index, "turn_id": f"turn-{index}", "language": language, "voice_id": voice_id, "created_at": timestamp}
                for index, language, voice_id, timestamp in (
                    (2, "es", "spanish-library", 103.5),
                    (3, "en", "english-default", 104.5),
                    (4, "es", "spanish-library", 105.5),
                    (5, "es", "spanish-library", 106.5),
                )
            ],
        ]
        failures, first_lookup_ms = runner._spanish_switch_evidence_failures(
            scenario, "switch-room", records, list(scenario.caller_lines)
        )
        self.assertEqual(failures, [])
        self.assertEqual(first_lookup_ms, 24.5)

        invalid_evidence = (
            ([*records[:4], {**records[4], "language": "en", "voice_id": "english-default"}, *records[5:]], "speech reply order 1"),
            ([*records[:4], {**records[4], "voice_id": "wrong-spanish-voice"}, *records[5:]], "speech reply order 1"),
            ([*records[:4], {**records[4], "voice_id": ""}, *records[5:]], "no synthesized voice"),
            ([*records[:5], {**records[5], "turn_id": "turn-1"}, *records[6:]], "turn id is shared"),
            ([*records[:4], {**records[4], "turn_id": "turn-other"}, *records[5:]], "turn id"),
            ([*records[:4], {**records[4], "turn_id": ""}, *records[5:]], "turn id"),
            ([*records[:4], {**records[4], "created_at": float("nan")}, *records[5:]], "timestamp"),
            ([*records, {**records[4], "reply": 1, "created_at": 103.2}], "duplicate speech reply order"),
            ([*records, {"room": "switch-room", "event": "speech", "reply": 6, "turn_id": "turn-6", "language": "xx", "voice_id": "wrong-voice", "created_at": float("nan")}], "unexpected speech reply order 6"),
            ([*records[:5], records[6], records[5], *records[7:]], "speech reply groups are out of order"),
        )
        for changed_records, expected in invalid_evidence:
            with self.subTest(expected=expected):
                failures, _ = runner._spanish_switch_evidence_failures(
                    scenario, "switch-room", changed_records, list(scenario.caller_lines)
                )
                self.assertTrue(any(expected in failure.lower() for failure in failures), failures)

    def test_spanish_language_evidence_binds_stt_modes_and_synthesized_voices(self):
        scenario = next(s for s in SCENARIOS if s.name == "spanish-language-switch")
        records = [
            {"room": "switch-room", "event": "mode", "mode": "conversation", "language": "es", "voice_id": "spanish-library", "created_at": 101.0, "lookup_ms": 24.5, "selection": "resolved"},
            {"room": "switch-room", "event": "mode", "mode": "normal", "language": "en", "voice_id": "english-default", "created_at": 104.0, "lookup_ms": 0.0, "selection": "default"},
            {"room": "switch-room", "event": "mode", "mode": "conversation", "language": "es", "voice_id": "spanish-library", "created_at": 105.0, "lookup_ms": 0.0, "selection": "reused"},
            *[
                {"room": "switch-room", "event": "speech", "reply": index, "turn_id": f"turn-{index}", "language": language, "voice_id": voice_id, "created_at": created_at}
                for index, (language, voice_id, created_at) in enumerate(zip(
                    ("es", "es", "en", "es", "es"),
                    ("spanish-library", "spanish-library", "english-default", "spanish-library", "spanish-library"),
                    (102.5, 103.0, 104.5, 105.5, 106.0),
                    strict=True,
                ), 1)
            ],
        ]
        transcript_sidecars = list(scenario.caller_lines)

        failures, first_lookup_ms = runner._spanish_switch_evidence_failures(
            scenario, "switch-room", records, transcript_sidecars
        )
        self.assertEqual(failures, [])
        self.assertEqual(first_lookup_ms, 24.5)

        invalid_evidence = (
            ([*records[:-1], {**records[-1], "voice_id": "different-spanish-voice"}], transcript_sidecars, "reused"),
            (records, transcript_sidecars[:-1] + ["Cambia a español."], "turn 5"),
            ([record for record in records if record.get("event") != "mode" or record["language"] != "en"], transcript_sidecars, "mode transition"),
            ([{**record, "reply": 6} if record.get("event") == "speech" and record["reply"] == 5 else record for record in records], transcript_sidecars, "reply order"),
            ([{key: value for key, value in record.items() if key != "turn_id"} if record.get("event") == "speech" and record["reply"] == 5 else record for record in records], transcript_sidecars, "turn id"),
            ([{**record, "selection": "resolved"} if record.get("event") == "mode" and record["language"] == "es" and record["created_at"] == 105.0 else record for record in records], transcript_sidecars, "second spanish switch"),
        )
        for changed_records, changed_sidecars, expected in invalid_evidence:
            with self.subTest(expected=expected):
                failures, _ = runner._spanish_switch_evidence_failures(
                    scenario, "switch-room", changed_records, changed_sidecars
                )
                self.assertTrue(any(expected in failure.lower() for failure in failures), failures)

    def test_spanish_switch_observation_loads_private_sidecars_and_voice_trace(self):
        import json
        import subprocess
        from subprocess import CompletedProcess

        scenario = next(s for s in SCENARIOS if s.name == "spanish-language-switch")
        room = "spanish-switch-room"
        replies = (
            "Claro, continuaremos en español.",
            "La capital de Francia es París.",
            "Sure, we're back to English.",
            "Claro, hablaremos español otra vez.",
            "El cielo es azul.",
        )
        traces = [
            {
                "turn": index,
                "room": room,
                "line": line,
                "transcript": reply,
                "speech_started_at": 100.0 + index,
                "speech_end": 100.5 + index,
                "speech_end_wall": 1_700_000_000.5 + index,
                "first_audio": 101.0 + index,
                "capture_started": 100.8 + index,
                "overlap": False,
                "segments": [{"start": 0.2, "end": 0.6, "text": reply}],
                "room_deleted": 106.0 if index == 5 else None,
            }
            for index, (line, reply) in enumerate(
                zip(scenario.caller_lines, replies, strict=True), 1
            )
        ]
        languages = ("es", "es", "en", "es", "es")
        voices = ("spanish-library", "spanish-library", "english-default", "spanish-library", "spanish-library")
        evidence = [
            {"room": room, "event": "mode", "mode": "conversation", "language": "es", "voice_id": "spanish-library", "created_at": 102.0, "lookup_ms": 24.5, "selection": "resolved"},
            {"room": room, "event": "mode", "mode": "normal", "language": "en", "voice_id": "english-default", "created_at": 104.0, "lookup_ms": 0.0, "selection": "default"},
            {"room": room, "event": "mode", "mode": "conversation", "language": "es", "voice_id": "spanish-library", "created_at": 105.0, "lookup_ms": 0.0, "selection": "reused"},
            *[
                {"room": room, "event": "speech", "reply": index, "turn_id": f"turn-{index}", "language": language, "voice_id": voice, "created_at": timestamp}
                for index, (language, voice, timestamp) in enumerate(
                    zip(languages, voices, (102.5, 103.0, 104.5, 105.5, 106.0), strict=True), 1
                )
            ],
        ]
        requested_paths = []
        record_path = f"records/voice-{room}.jsonl"

        class Stack:
            base_url = "http://127.0.0.1:8485"

            def start_worker(self, _room):
                pass

            def run_voice(self, command, *, token, livekit_url):
                return CompletedProcess(command, 0, json.dumps({"turns": traces}), "")

            def run_remote(self, command):
                path = command[-1]
                requested_paths.append(path)
                if path == "voice/evals/phone.jsonl":
                    return CompletedProcess(command, 0, "", "")
                if path == "voice/evals/voice-modes.jsonl":
                    return CompletedProcess(command, 0, "".join(json.dumps(row) + "\n" for row in evidence), "")
                if path == "voice/evals/delegations.jsonl":
                    return CompletedProcess(command, 0, "", "")
                if path == record_path:
                    raise subprocess.CalledProcessError(
                        1, command, output="", stderr=f"cat: {record_path}: No such file or directory\n"
                    )
                prefix = "voice/evals/retained-evidence/input-audio/"
                if path.startswith(prefix) and path.endswith(".txt"):
                    index = int(path.rsplit("-", 1)[1][:-4])
                    return CompletedProcess(command, 0, scenario.caller_lines[index - 1], "")
                raise AssertionError(f"unexpected remote artifact {path!r}")

        with patch.object(
            runner,
            "_voice_token",
            return_value={"token": "a.b.c", "room": room, "url": "wss://livekit.invalid"},
        ):
            observation = runner.observe_scenario(
                scenario, Stack(), judge=scripted_yes_judge()
            )

        self.assertNotIn("product_failures", observation)
        self.assertEqual(observation["first_spanish_lookup_ms"], 24.5)
        self.assertIn("voice/evals/voice-modes.jsonl", requested_paths)
        self.assertEqual(
            sum(path.endswith(".txt") for path in requested_paths),
            len(scenario.caller_lines),
        )

    def test_same_turn_hangup_timeout_retains_sdk_and_fake_phone_evidence(self):
        import json
        from subprocess import CompletedProcess

        scenario = SCENARIOS[0]
        room = "timer-hangup-timeout"
        capture = {
            "turns": [{
                "turn": 1,
                "room": room,
                "line": scenario.caller_lines[0],
                "transcript": "Your timer is set for five minutes.",
                "speech_started_at": 100.0,
                "speech_end": 101.0,
                "speech_end_wall": 1_700_000_001.0,
                "first_audio": 101.8,
                "capture_started": 101.4,
                "overlap": False,
                "segments": [{"start": 0.2, "end": 0.6, "text": "Your timer is set for five minutes."}],
                "room_deleted": None,
            }],
            "failure": {
                "turn": 1,
                "message": "room deletion was not observed before deadline",
            },
        }
        phone_log = "".join(json.dumps(entry) + "\n" for entry in (
            {"event": "command", "received_at": 1_700_000_001.5, "command": {
                "id": "fake-timer-command",
                "kind": "timer",
                "seconds": 300,
                "expires_at": "2026-09-26T21:00:00Z",
            }},
            {"event": "result", "result": {
                "id": "fake-timer-command",
                "status": "ok",
                "detail": "Fake phone completed timer",
            }},
        ))
        record = "".join(json.dumps(message) + "\n" for message in (
            {"type": "stream_event", "event": {"type": "message_start", "message": {"id": "m1", "model": "claude-opus-5"}}},
            {"type": "assistant", "message": {"content": [{
                "type": "tool_use",
                "id": "timer-tool-1",
                "name": "mcp__mentat__set_timer",
                "input": {"seconds": 300},
            }]}},
            {"type": "result", "session_id": "voice-" + room},
        ))
        delegation_markers = json.dumps({"room": room, "id": "d1", "created_at": 100.5}) + "\n"
        grant = {"token": "header.payload.signature", "room": room, "url": "wss://livekit.invalid"}

        class Stack:
            base_url = "http://127.0.0.1:8485"

            def start_worker(self, _room):
                pass

            def run_voice(self, command, *, token, livekit_url):
                return CompletedProcess(command, 0, json.dumps(capture), "")

            def run_remote(self, command):
                if command == ["sudo", "cat", "voice/evals/phone.jsonl"]:
                    output = phone_log
                elif command == ["sudo", "cat", "voice/evals/delegations.jsonl"]:
                    output = delegation_markers
                elif command == ["sudo", "cat", f"records/voice-{room}.jsonl"]:
                    output = record
                else:
                    raise AssertionError(f"unexpected remote command {command!r}")
                return CompletedProcess(command, 0, output, "")

        with patch.object(runner, "_voice_token", return_value=grant):
            observation = runner.observe_scenario(
                scenario, Stack(), judge=scripted_yes_judge()
            )

        self.assertEqual(observation["failure"], capture["failure"])
        self.assertEqual(observation["turns"][0]["transcript"], "Your timer is set for five minutes.")
        self.assertEqual(observation["turns"][0]["model_calls"], [{
            "id": "m1", "model": "claude-opus-5", "service_tier": None,
            "speed": None, "result_service_tier": None,
        }])
        self.assertEqual(observation["phone_commands"], [{
            "id": "fake-timer-command",
            "kind": "timer",
            "seconds": 300,
            "expires_at": "2026-09-26T21:00:00Z",
            "received_at": 1_700_000_001.5,
            "turn": 1,
        }])
        self.assertEqual(observation["product_failures"], [])
        from evals.report import score_observations

        report = score_observations({"cases": [{"name": scenario.name, "runs": [observation]}]}, required_runs=1)
        self.assertFalse(report["passed"])
        failures = " ".join(report["failures"])
        self.assertIn("turn 1: capture failed: room deletion was not observed before deadline", failures)
        self.assertNotIn("invalid partial", failures)
        self.assertEqual(report["cases"][0]["turns"][0]["model_call_count"], 1)

    def test_partial_capture_envelope_is_strict_and_complete_envelopes_stay_unchanged(self):
        import json

        trace = {"turn": 1, "speech_started_at": 1_699_999_999.0}
        partial = json.dumps({
            "turns": [trace],
            "failure": {
                "turn": 2,
                "message": runner.NO_ANSWER_FAILURE,
                "speech_started_at": 1_700_000_000.0,
            },
        })
        self.assertEqual(runner._capture_envelope(partial, 2), (
            [trace],
            {
                "turn": 2,
                "message": runner.NO_ANSWER_FAILURE,
                "speech_started_at": 1_700_000_000.0,
            },
        ))
        first_turn_failure = json.dumps({
            "turns": [],
            "failure": {
                "turn": 1,
                "message": "scripted speech synthesis for line 1 exceeded its deadline",
            },
        })
        self.assertEqual(
            runner._capture_envelope(first_turn_failure, 2),
            ([], {"turn": 1, "message": "scripted speech synthesis for line 1 exceeded its deadline"}),
        )
        started_failure = json.dumps({
            "turns": [],
            "failure": {
                "turn": 1,
                "message": runner.NO_ANSWER_FAILURE,
                "speech_started_at": 1_700_000_000.0,
            },
        })
        self.assertEqual(
            runner._capture_envelope(started_failure, 2)[1]["speech_started_at"],
            1_700_000_000.0,
        )
        reply_not_started = json.dumps({
            "turns": [trace],
            "failure": {
                "turn": 2,
                "message": runner.REPLY_NOT_STARTED_FAILURE,
                "speech_started_at": 1_700_000_000.0,
            },
        })
        self.assertEqual(runner._capture_envelope(reply_not_started, 2), (
            [trace],
            {
                "turn": 2,
                "message": runner.REPLY_NOT_STARTED_FAILURE,
                "speech_started_at": 1_700_000_000.0,
            },
        ))
        first_reply_not_started = json.dumps({
            "turns": [],
            "failure": {
                "turn": 1,
                "message": runner.REPLY_NOT_STARTED_FAILURE,
                "speech_started_at": 1_700_000_000.0,
            },
        })
        self.assertEqual(runner._capture_envelope(first_reply_not_started, 2), (
            [],
            {
                "turn": 1,
                "message": runner.REPLY_NOT_STARTED_FAILURE,
                "speech_started_at": 1_700_000_000.0,
            },
        ))
        same_turn_timeout = json.dumps({
            "turns": [{"turn": 1, "room_deleted": None}],
            "failure": {
                "turn": 1,
                "message": "room deletion was not observed before deadline",
            },
        })
        self.assertEqual(runner._capture_envelope(same_turn_timeout, 1), (
            [{"turn": 1, "room_deleted": None}],
            {"turn": 1, "message": "room deletion was not observed before deadline"},
        ))
        complete = json.dumps({"turns": [trace, {"turn": 2}]})
        self.assertEqual(runner._capture_envelope(complete, 2), ([trace, {"turn": 2}], None))
        for malformed in (
            {"turns": [trace], "failure": {"turn": True, "message": "room was deleted before all scripted lines were captured"}},
            {"turns": [trace], "failure": {"turn": 3, "message": "room was deleted before all scripted lines were captured"}},
            {"turns": [trace], "failure": {"turn": 2, "message": "unrecognized failure"}},
            {"turns": [trace], "failure": {"turn": 2, "message": runner.NO_ANSWER_FAILURE}},
            {"turns": [trace], "failure": {"turn": 2, "message": runner.REPLY_NOT_STARTED_FAILURE}},
            {"turns": [], "failure": {"turn": 1, "message": runner.REPLY_NOT_STARTED_FAILURE}},
            {"turns": [trace], "failure": {"turn": 3, "message": runner.REPLY_NOT_STARTED_FAILURE, "speech_started_at": 1_700_000_000.0}},
            {"turns": [trace], "failure": {"turn": 2, "message": "scripted speech synthesis exceeded its deadline", "speech_started_at": 1_700_000_000.0}},
            {"turns": [], "failure": {"turn": 1, "message": "room was deleted before all scripted lines were captured"}},
            {"turns": [{"turn": 1, "room_deleted": 4.0}], "failure": {"turn": 1, "message": "room deletion was not observed before deadline"}},
            {"turns": [{"turn": 1, "room_deleted": None}], "failure": {"turn": 1, "message": "room deletion was not observed before deadline", "speech_started_at": 1_700_000_000.0}},
            {"turns": [trace], "failure": {"turn": 2, "message": "room deletion was not observed before deadline"}},
            {"turns": [trace], "failure": None},
            {"turns": [trace], "extra": "not allowed"},
        ):
            with self.subTest(malformed=malformed), self.assertRaisesRegex(
                RuntimeError, "invalid"
            ):
                runner._capture_envelope(json.dumps(malformed), 2)

    def test_final_line_room_deletion_envelope_requires_every_scripted_turn(self):
        import json

        message = "room was deleted after the final scripted line was captured"
        trace = {"turn": 1, "speech_started_at": 1_699_999_999.0}
        accepted = json.dumps({
            "turns": [trace, {"turn": 2}],
            "failure": {"turn": 2, "message": message},
        })
        self.assertEqual(runner._capture_envelope(accepted, 2), (
            [trace, {"turn": 2}],
            {"turn": 2, "message": message},
        ))
        for malformed in (
            {"turns": [trace], "failure": {"turn": 1, "message": message}},
            {"turns": [trace, {"turn": 2}], "failure": {"turn": 3, "message": message}},
            {"turns": [trace, {"turn": 2}], "failure": {"turn": 1, "message": message}},
            {"turns": [trace], "failure": {"turn": 2, "message": message}},
            {"turns": [], "failure": {"turn": 1, "message": message}},
            {
                "turns": [trace, {"turn": 2}],
                "failure": {"turn": 2, "message": message, "speech_started_at": 1_700_000_000.0},
            },
        ):
            with self.subTest(malformed=malformed), self.assertRaisesRegex(
                RuntimeError, "invalid"
            ):
                runner._capture_envelope(json.dumps(malformed), 2)

    def test_remote_cli_final_line_room_deletion_envelope_is_accepted_by_the_parent(self):
        import io
        import json
        from contextlib import redirect_stdout

        message = "room was deleted after the final scripted line was captured"
        trace = {"turn": 1, "speech_started_at": 1_699_999_999.0}

        async def delete_after_the_only_line(_room, _steps, *, room_close_after):
            raise runner.PartialCaptureFailure([trace], 1, message)

        output = io.StringIO()
        with patch.object(runner, "run_remote_capture", delete_after_the_only_line), redirect_stdout(output):
            result = runner.main(["android-selected-room", "Question@0::answer"])

        self.assertEqual(result, 0)
        self.assertEqual(json.loads(output.getvalue()), {
            "turns": [trace],
            "failure": {"turn": 1, "message": message},
        })
        self.assertEqual(runner._capture_envelope(output.getvalue(), 1), (
            [trace],
            {"turn": 1, "message": message},
        ))

    def test_remote_cli_emits_partial_capture_envelope_with_zero_completed_turns(self):
        import io
        import json
        from contextlib import redirect_stdout

        async def fail_before_first_turn(_room, _steps, *, room_close_after):
            self.assertEqual(room_close_after, 1)
            raise runner.PartialCaptureFailure(
                [], 1, "scripted speech synthesis for line 1 exceeded its deadline"
            )

        output = io.StringIO()
        with patch.object(runner, "run_remote_capture", fail_before_first_turn), redirect_stdout(output):
            result = runner.main(["android-selected-room", "Question@0::answer"])

        self.assertEqual(result, 1)
        self.assertEqual(json.loads(output.getvalue()), {
            "turns": [],
            "failure": {
                "turn": 1,
                "message": "scripted speech synthesis for line 1 exceeded its deadline",
            },
        })

    def test_remote_cli_reply_not_started_envelope_is_accepted_by_the_parent(self):
        import io
        import json
        from contextlib import redirect_stdout

        trace = {"turn": 1, "speech_started_at": 1_699_999_999.0}

        async def fail_before_second_reply(_room, _steps, *, room_close_after):
            raise runner.PartialCaptureFailure(
                [trace], 2, runner.REPLY_NOT_STARTED_FAILURE, speech_started_at=1_700_000_000.0
            )

        output = io.StringIO()
        with patch.object(runner, "run_remote_capture", fail_before_second_reply), redirect_stdout(output):
            result = runner.main(["android-selected-room", "First@0::answer", "Second@4::answer"])

        self.assertEqual(result, 0)
        self.assertEqual(json.loads(output.getvalue()), {
            "turns": [trace],
            "failure": {
                "turn": 2,
                "message": runner.REPLY_NOT_STARTED_FAILURE,
                "speech_started_at": 1_700_000_000.0,
            },
        })
        self.assertEqual(runner._capture_envelope(output.getvalue(), 2), (
            [trace],
            {
                "turn": 2,
                "message": runner.REPLY_NOT_STARTED_FAILURE,
                "speech_started_at": 1_700_000_000.0,
            },
        ))

    def test_missing_or_malformed_evidence_fails_closed(self):
        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

            def read(self):
                return b'{"token":"present","url":"wss://livekit.invalid","expires_at":"2026-09-26T22:00:00Z"}'

        with (
            patch.object(runner, "urlopen", return_value=Response()),
            self.assertRaisesRegex(RuntimeError, "missing a valid token or room"),
        ):
            runner._voice_token("http://127.0.0.1:8485")
        with self.assertRaisesRegex(RuntimeError, "recording log is missing or empty"):
            runner._json_lines("", "SDK recording")
        with self.assertRaisesRegex(RuntimeError, "malformed JSON"):
            runner._json_lines("{broken}\n", "SDK recording")
        with self.assertRaisesRegex(RuntimeError, "missing or unmatched command result"):
            runner._phone_commands([
                {"event": "command", "command": {"id": "c1", "kind": "sms"}, "received_at": 1.0},
            ])
        self.assertEqual(runner._recorded_turns([{"type": "system", "subtype": "init"}]), [])
        with self.assertRaisesRegex(RuntimeError, "no transcript segment timestamps"):
            runner._confirmation_time(
                {"capture_started": 5.0, "speech_end": 5.0, "segments": []},
                SCENARIOS[3].turns[0],
                judge=scripted_yes_judge(),
            )

    def test_answer_timing_uses_first_post_speech_judged_accumulated_segment(self):
        scenario = SCENARIOS[0]
        judge = ScriptedSequenceJudge(
            lambda _question_id, reply: 1.0
            if "timer" in reply.lower() and "five minutes" in reply.lower()
            else 0.0
        )
        trace = {
            "capture_started": 100.0,
            "speech_end": 101.0,
            "segments": [
                {"start": 0.8, "end": 1.0, "text": "Timer set for"},
                {"start": 1.2, "end": 1.4, "text": "five minutes."},
                {"start": 1.5, "end": 1.7, "text": " Anything else?"},
            ],
        }
        self.assertEqual(
            runner._answer_time(trace, scenario.turns[0], judge=judge),
            101.2,
        )
        self.assertEqual([call[0] for call in judge.calls], ["Timer set for five minutes."])

    def test_answer_timing_surfaces_unavailable_prefix_even_if_a_later_prefix_could_pass(self):
        from evals.judge import JudgeUnavailable, ScriptedJudge

        class FailFirstPrefix(ScriptedJudge):
            def __init__(self):
                super().__init__({"action_completed": 1.0, "timer_duration": 1.0})
                self.calls = 0

            def evaluate(self, reply, questions, *, context=""):
                self.calls += 1
                if self.calls == 1:
                    raise JudgeUnavailable("prefix timeout")
                return super().evaluate(reply, questions, context=context)

        judge = FailFirstPrefix()
        trace = {
            "capture_started": 10.0,
            "speech_end": 10.0,
            "segments": [
                {"start": 0.2, "end": 0.3, "text": "Timer set for"},
                {"start": 0.5, "end": 0.7, "text": "five minutes."},
            ],
        }
        with self.assertRaisesRegex(RuntimeError, "prefix timeout") as raised:
            runner._answer_time(trace, SCENARIOS[0].turns[0], judge=judge)
        self.assertEqual(judge.calls, 1)
        self.assertEqual(raised.exception.evidence["unavailable"], "prefix timeout")
        self.assertTrue(all(
            question["verdict"] is None and question["probability"] is None
            for question in raised.exception.evidence["questions"]
        ))

    def test_answer_timing_waits_for_accumulated_reply_to_pass(self):
        judge = ScriptedSequenceJudge(
            lambda _question_id, reply: 1.0 if "five minutes" in reply.lower() else 0.0
        )
        trace = {
            "capture_started": 10.0,
            "speech_end": 10.0,
            "segments": [
                {"start": 0.2, "end": 0.3, "text": "Timer set for"},
                {"start": 0.5, "end": 0.7, "text": "five minutes."},
            ],
        }
        self.assertEqual(
            runner._answer_time(trace, SCENARIOS[0].turns[0], judge=judge),
            10.5,
        )
        self.assertEqual(
            [call[0] for call in judge.calls],
            ["Timer set for", "Timer set for five minutes."],
        )

    def test_confirmation_timing_waits_for_every_sms_confirmation_question(self):
        scenario = next(item for item in SCENARIOS if item.name == "sms-say-back-yes")
        judge = ScriptedSequenceJudge(
            lambda question_id, reply: 1.0
            if (
                question_id == "sms_confirmation"
                and "Should I send it?" in reply
            )
            or (
                question_id in {"sms_recipient", "sms_body"}
                and "+1-202-555-0142" in reply
                and "I will be there at six" in reply
            )
            else 0.0
        )
        trace = {
            "capture_started": 10.0,
            "speech_end": 10.0,
            "segments": [
                {"start": 0.2, "end": 0.4, "text": "Should I send it?"},
                {
                    "start": 1.2,
                    "end": 1.6,
                    "text": "I will text +1-202-555-0142: I will be there at six.",
                },
            ],
        }
        self.assertEqual(
            runner._confirmation_time(trace, scenario.turns[0], judge=judge),
            11.6,
        )

    def test_confirmation_timing_uses_the_full_judged_sms_confirmation_turn(self):
        scenario = next(item for item in SCENARIOS if item.name == "sms-say-back-yes")
        judge = ScriptedSequenceJudge(
            lambda question_id, reply: 1.0
            if question_id == "sms_confirmation" and "confirm" in reply.lower()
            or question_id in {"sms_recipient", "sms_body"}
            and "202-555-0142" in reply
            and "I will be there at six" in reply
            else 0.0
        )
        trace = {
            "capture_started": 20.0,
            "speech_end": 20.0,
            "segments": [
                {"start": 0.2, "end": 0.3, "text": "I will text the message."},
                {
                    "start": 0.6,
                    "end": 0.9,
                    "text": "Text +1-202-555-0142: I will be there at six. Please confirm.",
                },
            ],
        }
        self.assertEqual(
            runner._confirmation_time(trace, scenario.turns[0], judge=judge),
            20.9,
        )

    def test_observation_and_report_keep_neighbor_evidence_when_timing_prefix_is_unavailable(self):
        import json
        import subprocess
        from subprocess import CompletedProcess

        from evals.judge import JudgeUnavailable, ScriptedJudge
        from evals.report import score_observations
        from evals.scenarios import Scenario

        scenario = Scenario(
            name="timing-unavailable-neighbors",
            caller_lines=("First question?", "Second question?", "Third question?"),
            turns=tuple(
                TurnExpectation((QuestionSpec(
                    "claims", {"required": [f"fact for turn {turn}"], "rejected": []}
                ),))
                for turn in range(1, 4)
            ),
            commands=({"turn": 1, "kind": "timer", "seconds": 300},),
            room_close_after=None,
        )
        room = "timing-unavailable-room"
        traces = []
        for turn, line in enumerate(scenario.caller_lines, 1):
            started = 100.0 + (turn - 1) * 10.0
            traces.append({
                "turn": turn,
                "room": room,
                "line": line,
                "transcript": f"fact for turn {turn}",
                "speech_started_at": started - 1.0,
                "speech_end": started,
                "speech_end_wall": 1_700_000_000.0 + started,
                "first_audio": started + 0.2,
                "overlap": False,
                "capture_started": started + 0.2,
                "segments": [{
                    "start": 0.2, "end": 0.6, "text": f"fact for turn {turn}"
                }],
                "model_calls": [],
                "room_deleted": None,
            })
        phone_log = "".join(json.dumps(item) + "\n" for item in (
            {
                "event": "command",
                "received_at": 1_700_000_103.0,
                "command": {
                    "id": "timer-evidence",
                    "kind": "timer",
                    "seconds": 300,
                    "expires_at": "2026-10-04T20:00:00Z",
                },
            },
            {"event": "result", "result": {
                "id": "timer-evidence", "status": "ok", "detail": "Fake timer set",
            }},
        ))

        class Stack:
            base_url = "http://127.0.0.1:8485"

            def start_worker(self, _room):
                pass

            def run_voice(self, command, **_kwargs):
                return CompletedProcess(command, 0, json.dumps({"turns": traces}), "")

            def run_remote(self, command):
                path = command[-1]
                if path == "voice/evals/phone.jsonl":
                    return CompletedProcess(command, 0, phone_log, "")
                if path == "voice/evals/delegations.jsonl":
                    return CompletedProcess(command, 0, "", "")
                if path == f"records/voice-{room}.jsonl":
                    raise subprocess.CalledProcessError(
                        1, command, output="", stderr=f"cat: {path}: No such file or directory\n"
                    )
                raise AssertionError(f"unexpected remote artifact {path!r}")

        class PrefixFailureJudge(ScriptedJudge):
            def __init__(self):
                super().__init__({"required_1": 1.0})
                self.calls = 0

            def evaluate(self, reply, questions, *, context=""):
                self.calls += 1
                if self.calls == 5:
                    raise JudgeUnavailable("prefix timeout")
                return super().evaluate(reply, questions, context=context)

        matched_command = {
            "id": "timer-evidence",
            "kind": "timer",
            "seconds": 300,
            "expires_at": "2026-10-04T20:00:00Z",
            "received_at": 1_700_000_103.0,
            "turn": 1,
        }
        with (
            patch.object(runner, "_voice_token", return_value={
                "token": "a.b.c", "room": room, "url": "wss://livekit.invalid",
            }),
            patch.object(runner, "_attribute_model_calls", side_effect=lambda current, *_args, **_kwargs: current),
            patch.object(runner, "_match_phone_tools", return_value=[matched_command]),
        ):
            observation = runner.observe_scenario(scenario, Stack(), judge=PrefixFailureJudge())

        self.assertEqual(len(observation["turns"]), 3)
        self.assertTrue(observation["turns"][0]["judge"]["questions"][0]["verdict"])
        unavailable = observation["turns"][1]["judge"]
        self.assertEqual(unavailable["unavailable"], "prefix timeout")
        self.assertIsNone(unavailable["questions"][0]["verdict"])
        self.assertIsNone(unavailable["questions"][0]["probability"])
        self.assertTrue(observation["turns"][2]["judge"]["questions"][0]["verdict"])
        self.assertIsNotNone(observation["turns"][0]["answer_at"])
        self.assertIsNone(observation["turns"][1]["answer_at"])
        self.assertIsNotNone(observation["turns"][2]["answer_at"])
        self.assertEqual(observation["phone_commands"], [matched_command])
        self.assertTrue(any(
            item["turn"] == 2 and "judge unavailable" in item["message"]
            for item in observation["product_failures"]
        ))

        report = score_observations(
            {"cases": [{"name": scenario.name, "runs": [observation]}]},
            required_runs=1,
        )
        self.assertFalse(report["passed"])
        turns = report["cases"][0]["turns"]
        self.assertEqual(len(turns), 3)
        self.assertTrue(turns[0]["judge"]["questions"][0]["verdict"])
        self.assertEqual(turns[1]["judge"]["unavailable"], "prefix timeout")
        self.assertTrue(turns[2]["judge"]["questions"][0]["verdict"])
        self.assertEqual(turns[0]["latency_seconds"]["command_receipt"], 3.0)
        self.assertTrue(any("turn 2: product failure" in failure
                            and "judge unavailable" in failure
                            for failure in report["failures"]))

    def test_later_preflight_tts_failure_accepts_nonzero_capture_without_sdk_record(self):
        import json
        from dataclasses import replace
        from subprocess import CompletedProcess

        from evals.dev_stack import RemoteCommandError
        from evals.report import score_observations

        two_line = SCENARIOS[2]
        three_line = replace(
            two_line,
            name="three-line-preflight",
            caller_lines=two_line.caller_lines + ("Third line.",),
            turns=two_line.turns + (two_line.turns[-1],),
            commands=(),
            room_close_after=None,
        )
        scenarios = (SCENARIOS[0], two_line, three_line)
        grant = {
            "token": "header.payload.signature",
            "room": "room-preflight",
            "url": "wss://livekit.invalid",
            "expires_at": "2026-09-26T22:00:00Z",
        }

        class Stack:
            base_url = "http://127.0.0.1:8485"

            def __init__(self, payload):
                self.payload = payload
                self.remote_commands = []

            def start_worker(self, _room):
                pass

            def run_voice(self, command, **_kwargs):
                raise RemoteCommandError(
                    1,
                    command,
                    output=json.dumps(self.payload),
                    stderr="intentional preflight failure",
                )

            def run_remote(self, command):
                self.remote_commands.append(command)
                if command == ["sudo", "cat", "voice/evals/phone.jsonl"]:
                    return CompletedProcess(command, 0, "", "")
                raise AssertionError(f"SDK recording should not be read: {command!r}")

        for failed_line, scenario in enumerate(scenarios, 1):
            with self.subTest(failed_line=failed_line):
                failure = {
                    "turn": 1,
                    "message": (
                        f"scripted speech synthesis for line {failed_line} "
                        "exceeded its deadline"
                    ),
                }
                stack = Stack({"turns": [], "failure": failure})
                with patch.object(runner, "_voice_token", return_value=grant):
                    observation = runner.observe_scenario(scenario, stack)

                self.assertEqual(observation["failure"], failure)
                self.assertNotIn(
                    ["sudo", "cat", "voice/evals/delegations.jsonl"],
                    stack.remote_commands,
                )
                self.assertFalse(any("records/" in " ".join(command) for command in stack.remote_commands))
                report = score_observations({
                    "cases": [{"name": scenario.name, "runs": [observation]}],
                }, required_runs=1)
                self.assertFalse(report["passed"])
                self.assertEqual(report["cases"][0]["capture_failures"], [{
                    "run": 1,
                    "turn": 1,
                    "message": failure["message"],
                }])

    def test_render_content_envelope_is_reported_as_eval_infrastructure_failure(self):
        import io
        import json
        from contextlib import redirect_stdout
        from subprocess import CompletedProcess

        from evals.dev_stack import RemoteCommandError

        scenario = SCENARIOS[0]
        grant = {
            "token": "header.payload.signature",
            "room": "room-short-render",
            "url": "wss://livekit.invalid",
            "expires_at": "2026-09-26T22:00:00Z",
        }

        class Stack:
            base_url = "http://127.0.0.1:8485"

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

            def run(self, _run_id):
                return _run_context(self)

            def start_worker(self, _room):
                pass

            def run_voice(self, command, **_kwargs):
                raise RemoteCommandError(
                    1,
                    command,
                    output=json.dumps({
                        "turns": [],
                        "failure": {
                            "turn": 1,
                            "message": (
                                "scripted speech content verification failed for line 1"
                            ),
                        },
                    }),
                    stderr="short synthetic render",
                )

            def run_remote(self, command):
                if command == ["sudo", "cat", "voice/evals/phone.jsonl"]:
                    return CompletedProcess(command, 0, "", "")
                raise AssertionError(f"unexpected remote artifact read: {command!r}")

        output = io.StringIO()
        with (
            patch.object(runner, "DevStack", return_value=Stack()),
            patch.object(runner, "SCENARIOS", (scenario,)),
            patch.object(runner, "_requested_voice_model", return_value="test-model"),
            patch.object(runner, "_voice_token", return_value=grant),
            redirect_stdout(output),
        ):
            exit_code = runner._run_local_eval(["--live", "--runs", "1"])

        report = json.loads(output.getvalue())
        self.assertEqual(exit_code, 1)
        self.assertFalse(report["passed"])
        self.assertTrue(any(
            "eval infrastructure failure" in failure.lower()
            and "line 1" in failure
            for failure in report["failures"]
        ))
        self.assertFalse(any(
            "content verification failed" in product_failure.get("message", "")
            for case in report["cases"]
            for product_failure in case.get("product_failures", [])
        ))

    def test_first_turn_tts_failure_keeps_named_observation_without_sdk_record(self):
        import json
        from subprocess import CompletedProcess

        grant = {
            "token": "header.payload.signature",
            "room": "room-zero-turn",
            "url": "wss://livekit.invalid",
            "expires_at": "2026-09-26T22:00:00Z",
        }

        class Stack:
            base_url = "http://127.0.0.1:8485"

            def __init__(self):
                self.remote_commands = []

            def start_worker(self, _room):
                pass

            def run_voice(self, _command, **_kwargs):
                return CompletedProcess(
                    [],
                    1,
                    json.dumps({
                        "turns": [],
                        "failure": {
                            "turn": 1,
                            "message": "scripted speech synthesis for line 1 exceeded its deadline",
                        },
                    }),
                    "",
                )

            def run_remote(self, command):
                self.remote_commands.append(command)
                if command == ["sudo", "cat", "voice/evals/phone.jsonl"]:
                    return CompletedProcess(command, 0, "", "")
                if command == ["sudo", "cat", "voice/evals/delegations.jsonl"]:
                    return CompletedProcess(command, 0, "", "")
                raise AssertionError(f"SDK recording should not be read: {command!r}")

        stack = Stack()
        with patch.object(runner, "_voice_token", return_value=grant):
            observation = runner.observe_scenario(SCENARIOS[0], stack)

        self.assertEqual(observation["turns"], [])
        self.assertEqual(observation["failure"]["turn"], 1)
        self.assertEqual(
            observation["failure"]["message"],
            "scripted speech synthesis for line 1 exceeded its deadline",
        )
        self.assertNotIn(
            ["sudo", "cat", "records/voice-room-zero-turn.jsonl"],
            stack.remote_commands,
        )

    def test_backend_results_follow_delegation_timing_not_transcript_text(self):
        traces = [
            {
                "turn": 1,
                "speech_started_at": 100.0,
                "speech_end": 101.0,
                "transcript": "What is this garden named for?",
            },
            {
                "turn": 2,
                "speech_started_at": 102.0,
                "speech_end": 103.0,
                "line": "Okay, who was she?",
                "transcript": "Okay who was she?",
            },
        ]
        delegation_log = (
            '{"room":"different-room","id":"old","created_at":1.0}\n'
            '{"room":"android-eval-room","id":"delegation-2","created_at":102.25}\n'
        )
        recorded_turns = [{"model_calls": [{"id": "model-call-1", "model": "claude-opus-5"}]}]

        attributed = runner._attribute_model_calls(
            traces, delegation_log, "android-eval-room", recorded_turns
        )

        self.assertEqual([len(trace["model_calls"]) for trace in attributed], [0, 1])
        self.assertEqual(traces[1]["line"], "Okay, who was she?")
        self.assertEqual(traces[1]["transcript"], "Okay who was she?")

    def test_fake_phone_receipt_timestamp_is_required_finite_and_preserved(self):
        command = {"id": "phone-1", "kind": "sms", "to": "+1-202-555-0142"}
        log = [
            {"event": "command", "command": command, "received_at": 12.0},
            {"event": "result", "result": {"id": "phone-1", "status": "ok"}},
        ]
        parsed = runner._phone_commands(log)
        self.assertEqual(parsed, [{**command, "received_at": 12.0}])
        self.assertEqual(
            runner._match_phone_tools(parsed, [{"phone_tools": [{
                "turn": 2,
                "kind": "sms",
                "input": {"to": "+1-202-555-0142"},
            }]}]),
            [{**command, "received_at": 12.0, "turn": 2}],
        )
        with self.assertRaisesRegex(RuntimeError, "does not match its recorded phone tool"):
            runner._match_phone_tools(parsed, [{"phone_tools": [{
                "turn": 2,
                "kind": "navigate",
                "input": {"to": "+1-202-555-0142"},
            }]}])
        with self.assertRaisesRegex(RuntimeError, "receipt timestamp"):
            runner._phone_commands([
                {"event": "command", "command": command},
                log[1],
            ])
        for invalid in (None, True, float("nan"), "12"):
            malformed = [dict(log[0], received_at=invalid), log[1]]
            with self.subTest(received_at=invalid), self.assertRaisesRegex(RuntimeError, "receipt timestamp"):
                runner._phone_commands(malformed)

    def test_judge_unavailable_never_produces_an_answer_timestamp(self):
        from evals.judge import JudgeUnavailable, ScriptedJudge

        trace = {
            "capture_started": 10.0,
            "speech_end": 10.0,
            "segments": [{"start": 0.1, "end": 0.4, "text": "Timer set for five minutes."}],
        }
        judge = ScriptedJudge({
            "action_completed": JudgeUnavailable("timed out"),
            "timer_duration": 1.0,
        })
        with self.assertRaisesRegex(RuntimeError, "timed out") as raised:
            runner._answer_time(trace, SCENARIOS[0].turns[0], judge=judge)
        self.assertIsNone(raised.exception.evidence["questions"][0]["verdict"])
        self.assertEqual(raised.exception.evidence["unavailable"], "timed out")

    def test_answer_timing_rejects_malformed_segment_timestamps(self):
        from evals.judge import ScriptedJudge

        trace = {
            "capture_started": 10.0,
            "speech_end": 10.0,
            "segments": [{"start": 0.1, "end": float("nan"), "text": "Timer set."}],
        }
        judge = ScriptedJudge({"action_completed": 1.0, "timer_duration": 1.0})
        with self.assertRaisesRegex(RuntimeError, "answer segment timestamp"):
            runner._answer_time(trace, SCENARIOS[0].turns[0], judge=judge)

    def test_delegation_jsonl_is_room_scoped_and_rejects_malformed_or_local_duplicates(self):
        records = (
            '{"room":"room-a","id":"same","created_at":10.0}\n'
            '{"room":"room-b","id":"same","created_at":11.0}\n'
        )
        self.assertEqual(
            runner._eval_delegations(records, "room-a"),
            [{"id": "same", "created_at": 10.0}],
        )
        with self.assertRaisesRegex(RuntimeError, "repeated delegation id"):
            runner._eval_delegations(
                records + '{"room":"room-a","id":"same","created_at":12.0}\n',
                "room-a",
            )
        with self.assertRaisesRegex(RuntimeError, "malformed JSON"):
            runner._eval_delegations('{broken}\n', "room-a")

    def test_partial_capture_attributes_calls_using_wall_clock_turn_starts_only(self):
        traces = [{
            "turn": 1,
            "speech_started_at": 1_700_000_000.0,
            "first_audio": 190_000.0,
        }]
        voice_log = (
            '{"room":"room-a","id":"d1","created_at":1700000000.5}\n'
            '{"room":"room-a","id":"d2","created_at":1700000002.5}\n'
        )
        recorded_turns = [
            {"model_calls": [{
            "id": "m1", "model": "claude-opus-5", "service_tier": None,
            "speed": None, "result_service_tier": None, "fast_mode_state": None,
        }], "phone_tools": []},
            {"model_calls": [{"id": "m2", "model": "claude-opus-5"}], "phone_tools": []},
        ]

        post_failure_calls = []
        runner._attribute_model_calls(
            traces,
            voice_log,
            "room-a",
            recorded_turns,
            partial_capture=True,
            failure_started_at=1_700_000_002.0,
            failure_turn=2,
            unattributed_model_calls=post_failure_calls,
        )

        self.assertEqual(post_failure_calls, [{
            "id": "m2", "model": "claude-opus-5", "turn": 2,
        }])
        self.assertEqual(traces[0]["model_calls"], [{
            "id": "m1", "model": "claude-opus-5", "service_tier": None,
            "speed": None, "result_service_tier": None, "fast_mode_state": None,
        }])

    def test_partial_failed_turn_keeps_tool_attribution_without_backend_metric(self):
        traces = [{
            "turn": 1,
            "speech_started_at": 1_700_000_000.0,
            "first_audio": 190_000.0,
        }]
        voice_log = (
            '{"room":"room-a","id":"d1","created_at":1700000000.5}\n'
            '{"room":"room-a","id":"d2","created_at":1700000002.5}\n'
        )
        recorded_turns = [
            {"model_calls": [{
            "id": "m1", "model": "claude-opus-5", "service_tier": None,
            "speed": None, "result_service_tier": None, "fast_mode_state": None,
        }], "phone_tools": []},
            {
                "model_calls": [{"id": "m2", "model": "claude-opus-5"}],
                "phone_tools": [{"turn": 2, "kind": "navigate"}],
            },
        ]

        post_failure_calls = []
        runner._attribute_model_calls(
            traces,
            voice_log,
            "room-a",
            recorded_turns,
            partial_capture=True,
            failure_started_at=1_700_000_002.0,
            failure_turn=2,
            unattributed_model_calls=post_failure_calls,
        )

        self.assertEqual(post_failure_calls[0]["turn"], 2)
        self.assertEqual(recorded_turns[1]["phone_tools"][0]["turn"], 2)
        self.assertEqual(traces[0]["model_calls"], [{
            "id": "m1", "model": "claude-opus-5", "service_tier": None,
            "speed": None, "result_service_tier": None, "fast_mode_state": None,
        }])
        self.assertEqual(recorded_turns[1]["phone_tools"][0]["turn"], 2)

    def test_unmatched_or_ambiguous_backend_evidence_fails_closed(self):
        traces = [
            {"turn": 1, "speech_started_at": 100.0, "speech_end": 101.0},
            {"turn": 2, "speech_started_at": 102.0, "speech_end": 103.0},
        ]
        call = {"model_calls": [{"id": "model-call-1", "model": "claude-opus-5"}]}

        with self.assertRaisesRegex(RuntimeError, "delegation and SDK result counts differ"):
            runner._attribute_model_calls(
                traces[:1],
                "",
                "room-a",
                [call],
            )
        with self.assertRaisesRegex(RuntimeError, "delegation and SDK result counts differ"):
            runner._attribute_model_calls(
                traces[:1],
                '{"room":"room-a","id":"d1","created_at":100.5}\n',
                "room-a",
                [],
            )
        with self.assertRaisesRegex(RuntimeError, "delegation and SDK result counts differ"):
            runner._attribute_model_calls(
                traces,
                '{"room":"room-a","id":"d1","created_at":99.0}\n',
                "room-a",
                [call],
            )
        with self.assertRaisesRegex(RuntimeError, "delegation and SDK result counts differ"):
            runner._attribute_model_calls(
                traces,
                '{"room":"room-a","id":"d1","created_at":100.5}\n',
                "room-a",
                [call, call],
            )
        with self.assertRaisesRegex(RuntimeError, "ambiguous delegation timestamp"):
            runner._attribute_model_calls(
                traces,
                '{"room":"room-a","id":"d1","created_at":102.0}\n',
                "room-a",
                [call],
            )

    def test_only_the_two_sms_scenarios_request_private_audio_retention(self):
        for scenario in SCENARIOS:
            command = runner._capture_command(scenario, "safe-room", ["Question@0::answer"])
            self.assertIn("--retain-caller-audio", command)
            if scenario.name in {"sms-say-back-yes", "sms-correction-new-yes"}:
                with self.subTest(scenario=scenario.name):
                    self.assertEqual(
                        command[command.index("--retain-sms-audio") + 1],
                        scenario.name,
                    )
            else:
                with self.subTest(scenario=scenario.name):
                    self.assertNotIn("--retain-sms-audio", command)

    def test_capture_command_carries_first_line_and_barge_in_modes_only_for_their_scenarios(self):
        FIRST_LINE_TIMINGS = {
            "phone-first-line": "0.8:0.2:0.15",
            "phone-first-line-slow-send": "0.8:1.5:0.7",
            "phone-first-line-long-send": "0.8:0.2:6",
        }
        self.assertEqual(
            {scenario.name for scenario in SCENARIOS} & set(FIRST_LINE_TIMINGS),
            set(FIRST_LINE_TIMINGS),
        )
        for scenario in SCENARIOS:
            command = runner._capture_command(scenario, "safe-room", ["Question@0::answer"])
            with self.subTest(scenario=scenario.name):
                if scenario.name in FIRST_LINE_TIMINGS:
                    flag = command.index("--preconnect-first-line")
                    self.assertEqual(command[flag + 1], FIRST_LINE_TIMINGS[scenario.name])
                else:
                    self.assertNotIn("--preconnect-first-line", command)
                if scenario.name == "barge-in-long-reply":
                    self.assertEqual(command.count("--barge-in"), 1)
                    self.assertEqual(command[command.index("--barge-in") + 1], "2:8.0")
                else:
                    self.assertNotIn("--barge-in", command)
                if "--preconnect-first-line" in command or "--barge-in" in command:
                    self.assertLess(
                        max(
                            command.index(flag)
                            for flag in ("--preconnect-first-line", "--barge-in")
                            if flag in command
                        ),
                        command.index("safe-room"),
                    )

    def test_capture_command_asks_for_english_replies_except_in_spanish_scenarios(self):
        SPANISH_REPLY_SCENARIOS = {"spanish-language-switch", "spanish-interpreter"}
        for scenario in SCENARIOS:
            command = runner._capture_command(scenario, "safe-room", ["Question@0::answer"])
            with self.subTest(scenario=scenario.name):
                if scenario.name in SPANISH_REPLY_SCENARIOS:
                    self.assertNotIn("--reply-language", command)
                else:
                    flag = command.index("--reply-language")
                    self.assertEqual(command[flag + 1], "en")
                    self.assertLess(flag, command.index("safe-room"))

    def observe_exact_caller_stt(self, scenario_name, sidecars, *, captured=None):
        import json
        from subprocess import CompletedProcess

        scenario = next(s for s in SCENARIOS if s.name == scenario_name)
        room = "exact-stt-room"
        all_traces = [
            {
                "turn": index,
                "room": room,
                "line": line,
                "transcript": "Canberra is the capital of Australia.",
                "speech_started_at": 100.0 + index,
                "speech_end": 100.5 + index,
                "speech_end_wall": 1_700_000_000.5 + index,
                "first_audio": 101.0 + index,
                "capture_started": 100.8 + index,
                "overlap": False,
                "segments": [{"start": 0.2, "end": 0.6, "text": "Canberra is the capital of Australia."}],
                "room_deleted": 106.0 if index == len(scenario.caller_lines) else None,
            }
            for index, line in enumerate(scenario.caller_lines, 1)
        ]
        if captured is None:
            capture = {"turns": all_traces}
        else:
            capture = {
                "turns": all_traces[:captured],
                "failure": {
                    "turn": captured + 1,
                    "message": "Transcription rejected reply clip (HTTP 401; quota_exceeded)",
                    "speech_started_at": 100.0 + captured + 1,
                },
            }
        requested_paths = []
        record_path = f"records/voice-{room}.jsonl"

        class Stack:
            base_url = "http://127.0.0.1:8485"

            def start_worker(self, _room):
                pass

            def run_voice(self, command, *, token, livekit_url):
                return CompletedProcess(command, 0, json.dumps(capture), "")

            def run_remote(self, command):
                import subprocess

                path = command[-1]
                requested_paths.append(path)
                if path in {"voice/evals/phone.jsonl", "voice/evals/delegations.jsonl"}:
                    return CompletedProcess(command, 0, "", "")
                if path == record_path:
                    raise subprocess.CalledProcessError(
                        1, command, output="", stderr=f"cat: {record_path}: No such file or directory\n"
                    )
                prefix = "voice/evals/retained-evidence/input-audio/"
                if path.startswith(prefix) and path.endswith(".txt"):
                    index = int(path.rsplit("-", 1)[1][:-4])
                    sidecar = sidecars[index - 1] if index <= len(sidecars) else None
                    if sidecar is None:
                        raise subprocess.CalledProcessError(
                            1, command, output="", stderr=f"cat: {path}: No such file or directory\n"
                        )
                    return CompletedProcess(command, 0, sidecar, "")
                raise AssertionError(f"unexpected remote artifact {path!r}")

        with patch.object(
            runner,
            "_voice_token",
            return_value={"token": "a.b.c", "room": room, "url": "wss://livekit.invalid"},
        ):
            observation = runner.observe_scenario(
                scenario, Stack(), judge=scripted_yes_judge()
            )
        return scenario, observation, requested_paths

    def exact_stt_failures(self, observation):
        return [
            (failure["turn"], failure["message"])
            for failure in observation.get("product_failures", [])
            if "input STT sidecar" in failure["message"]
        ]

    def whole_call_message(self, scenario_name, turn):
        return (
            turn,
            f"{scenario_name}: input STT sidecars did not match the scripted lines "
            "as a whole call",
        )

    def test_exact_caller_stt_passes_matching_sidecars_and_records_them(self):
        scenario, observation, requested_paths = self.observe_exact_caller_stt(
            "barge-in-long-reply", list(next(
                s for s in SCENARIOS if s.name == "barge-in-long-reply"
            ).caller_lines),
        )

        self.assertEqual(self.exact_stt_failures(observation), [])
        self.assertEqual(observation["caller_stt"], list(scenario.caller_lines))
        # Two lines, plus one probe past the last line that finds no sidecar.
        self.assertEqual(sum(path.endswith(".txt") for path in requested_paths), 3)

    def test_exact_caller_stt_passes_a_line_split_across_two_turns(self):
        sidecars = [
            "Tell me a long story about a lighthouse",
            "keeper and her cat.",
            "Stop. What's the capital of Japan?",
        ]
        _, observation, _ = self.observe_exact_caller_stt(
            "barge-in-long-reply", sidecars,
        )
        self.assertEqual(self.exact_stt_failures(observation), [])
        self.assertEqual(observation["caller_stt"], sidecars)

    def test_exact_caller_stt_passes_three_sidecars_for_two_lines(self):
        lines = next(s for s in SCENARIOS if s.name == "barge-in-long-reply").caller_lines
        sidecars = [lines[0], "Stop.", "What's the capital of Japan?"]
        _, observation, _ = self.observe_exact_caller_stt("barge-in-long-reply", sidecars)
        self.assertEqual(self.exact_stt_failures(observation), [])
        self.assertEqual(observation["caller_stt"], sidecars)

    def test_exact_caller_stt_fails_a_stutter_across_turns(self):
        lines = next(s for s in SCENARIOS if s.name == "barge-in-long-reply").caller_lines
        _, observation, _ = self.observe_exact_caller_stt(
            "barge-in-long-reply", [lines[0], "Stop. Stop. What's the capital of Japan?"],
        )
        self.assertEqual(self.exact_stt_failures(observation), [
            self.whole_call_message("barge-in-long-reply", 2)
        ])

    def test_exact_caller_stt_fails_a_missing_word_across_turns(self):
        lines = next(s for s in SCENARIOS if s.name == "barge-in-long-reply").caller_lines
        _, observation, _ = self.observe_exact_caller_stt(
            "barge-in-long-reply",
            ["Tell me a long story about a lighthouse keeper.", "Stop. What's the capital of Japan?"],
        )
        self.assertEqual(self.exact_stt_failures(observation), [
            self.whole_call_message("barge-in-long-reply", 2)
        ])

    def test_exact_caller_stt_reports_a_phantom_sidecar_at_the_last_scripted_turn(self):
        lines = next(s for s in SCENARIOS if s.name == "barge-in-long-reply").caller_lines
        _, observation, _ = self.observe_exact_caller_stt(
            "barge-in-long-reply", [lines[0], lines[1], "Thanks for the answer."],
        )
        # The phantom sits past the last scripted line, so its failure is reported at that line.
        self.assertEqual(self.exact_stt_failures(observation), [
            self.whole_call_message("barge-in-long-reply", 2)
        ])

    def test_exact_caller_stt_fails_a_phantom_sidecar_after_many_split_turns(self):
        sidecars = [
            "Tell me a long story",
            "about a lighthouse",
            "keeper",
            "and her cat.",
            "Stop. What's the capital of Japan?",
            "Thanks for the answer.",
        ]
        _, observation, _ = self.observe_exact_caller_stt("barge-in-long-reply", sidecars)
        self.assertEqual(self.exact_stt_failures(observation), [
            self.whole_call_message("barge-in-long-reply", 2)
        ])
        self.assertEqual(observation["caller_stt"], sidecars)

    def test_exact_caller_stt_fails_a_missing_sidecar_between_turns(self):
        lines = next(s for s in SCENARIOS if s.name == "barge-in-long-reply").caller_lines
        _, observation, _ = self.observe_exact_caller_stt(
            "barge-in-long-reply", [lines[0], None, "What's the capital of Japan?"],
        )
        self.assertEqual(self.exact_stt_failures(observation), [
            self.whole_call_message("barge-in-long-reply", 2)
        ])
        self.assertEqual(observation["caller_stt"], [lines[0], None, "What's the capital of Japan?"])

    def test_exact_caller_stt_fails_the_mismatching_or_missing_turn(self):
        lines = next(s for s in SCENARIOS if s.name == "barge-in-long-reply").caller_lines
        _, observation, _ = self.observe_exact_caller_stt(
            "barge-in-long-reply", [lines[0], "Stop. What's the capital of Japan? What's"],
        )
        self.assertEqual(self.exact_stt_failures(observation), [
            self.whole_call_message("barge-in-long-reply", 2)
        ])
        self.assertEqual(
            [f["turn"] for f in observation["product_failures"]
             if "input STT sidecar" in f["message"]],
            [2],
        )
        self.assertEqual(observation["caller_stt"][0], lines[0])

        _, observation, _ = self.observe_exact_caller_stt("barge-in-long-reply", [None, lines[1]])
        self.assertEqual(self.exact_stt_failures(observation), [
            self.whole_call_message("barge-in-long-reply", 1)
        ])
        self.assertEqual(observation["caller_stt"], [None, lines[1]])

    def test_exact_caller_stt_checks_only_turns_a_partial_capture_reached(self):
        lines = next(s for s in SCENARIOS if s.name == "barge-in-long-reply").caller_lines
        _, observation, _ = self.observe_exact_caller_stt(
            "barge-in-long-reply", [lines[0], None], captured=0,
        )
        self.assertIn("failure", observation)
        self.assertEqual(self.exact_stt_failures(observation), [])

    def test_exact_caller_stt_keeps_a_mismatch_on_a_partial_capture_reached_turn(self):
        lines = next(s for s in SCENARIOS if s.name == "barge-in-long-reply").caller_lines
        _, observation, _ = self.observe_exact_caller_stt(
            "barge-in-long-reply", [lines[1], lines[1]], captured=1,
        )
        self.assertIn("failure", observation)
        self.assertEqual(self.exact_stt_failures(observation), [
            self.whole_call_message("barge-in-long-reply", 1)
        ])
        self.assertEqual(
            [f["turn"] for f in observation["product_failures"]
             if "input STT sidecar" in f["message"]],
            [1],
        )

    def test_exact_caller_stt_covers_the_single_line_phone_first_line_scenario(self):
        line = next(s for s in SCENARIOS if s.name == "phone-first-line").caller_lines[0]
        _, observation, _ = self.observe_exact_caller_stt("phone-first-line", [line])
        self.assertEqual(self.exact_stt_failures(observation), [])
        self.assertEqual(observation["caller_stt"], [line])

        _, observation, _ = self.observe_exact_caller_stt("phone-first-line", [None])
        self.assertEqual(self.exact_stt_failures(observation), [
            self.whole_call_message("phone-first-line", 1)
        ])

    def test_scenarios_without_exact_caller_stt_load_no_sidecars(self):
        scenario = next(s for s in SCENARIOS if not s.exact_caller_stt and not s.reply_languages)
        _, observation, requested_paths = self.observe_exact_caller_stt(scenario.name, [])
        self.assertNotIn("caller_stt", observation)
        self.assertFalse(any(path.endswith(".txt") for path in requested_paths))

    def test_cli_passes_private_retention_only_for_named_sms_scenario(self):
        import io
        import json
        import tempfile
        from contextlib import redirect_stdout

        calls = []

        async def capture(room, steps, **options):
            calls.append((room, steps, options))
            return []

        with tempfile.TemporaryDirectory() as temporary:
            output = io.StringIO()
            with (
                patch.dict(os.environ, {
                    **TEST_VOICE_ENV,
                    "MENTAT_EVAL_RETAINED_EVIDENCE_DIR": temporary,
                }),
                patch.object(runner, "run_remote_capture", capture),
                redirect_stdout(output),
            ):
                result = runner.main([
                    "--retain-caller-audio", "--retain-sms-audio", "sms-say-back-yes",
                    "android-selected-room", "Question@0::answer",
                ])

        self.assertEqual(result, 0)
        self.assertEqual(calls, [(
            "android-selected-room",
            ["Question@0::answer"],
            {
                "room_close_after": 1,
                "retain_sms_audio_dir": Path(temporary),
                "retain_sms_audio_scenario": "sms-say-back-yes",
                "retain_caller_audio_dir": Path(temporary),
            },
        )])
        self.assertNotIn("filename", json.loads(output.getvalue()))

    def test_one_scenario_posts_token_runs_fake_capture_and_observes_turn_evidence(self):
        import http.server
        import json
        import threading
        from subprocess import CompletedProcess

        token_requests = []
        grant = {
            "token": "header.payload.signature",
            "room": "android-eval-room",
            "url": "wss://livekit.invalid",
            "expires_at": "2026-09-26T22:00:00Z",
        }

        class TokenHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                token_requests.append((self.command, self.path, self.rfile.read(int(self.headers["Content-Length"]))))
                payload = json.dumps(grant).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        server = http.server.HTTPServer(("127.0.0.1", 0), TokenHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        assistant_turns = [
            {
                "turn": 1,
                "room": grant["room"],
                "line": "Text +1-202-555-0142: I will be there at six.",
                "transcript": "Text +1-202-555-0142: I will be there at six. Should I send it?",
                "speech_started_at": 99.0,
                "speech_end": 99.5,
                "speech_end_wall": 1_700_000_000.5,
                "first_audio": 100.2,
                "overlap": False,
                "capture_started": 100.0,
                "segments": [
                    {"start": 0.2, "end": 0.5, "text": "Text +1-202-555-0142: I will be there at six."},
                    {"start": 0.6, "end": 1.0, "text": "Should I send it?"},
                ],
                "room_deleted": None,
            },
            {
                "turn": 2,
                "room": grant["room"],
                "line": "Yes.",
                "transcript": "Message sent to +1-202-555-0142.",
                "speech_started_at": 200.0,
                "speech_end": 201.0,
                "speech_end_wall": 1_700_000_001.0,
                "first_audio": 201.2,
                "overlap": False,
                "capture_started": 201.0,
                "segments": [{"start": 0.2, "end": 0.6, "text": "Message sent to +1-202-555-0142."}],
                "room_deleted": 203.0,
            },
        ]
        phone_log = "".join(
            json.dumps(entry) + "\n"
            for entry in (
                {
                    "event": "command",
                    "received_at": 1_700_000_002.0,
                    "command": {
                        "id": "phone-id-independent-of-tool-id",
                        "kind": "sms",
                        "to": "+1-202-555-0142",
                        "body": "I will be there at six.",
                        "expires_at": "2026-09-26T21:00:00Z",
                    },
                },
                {
                    "event": "result",
                    "result": {
                        "id": "phone-id-independent-of-tool-id",
                        "status": "ok",
                        "detail": "Fake phone completed sms",
                    },
                },
            )
        )
        record = [
            {"type": "stream_event", "event": {"type": "message_start", "message": {"id": "m1", "model": "claude-opus-5"}}},
            {"type": "result", "session_id": "voice-android-eval-room"},
            {"type": "stream_event", "event": {"type": "message_start", "message": {"id": "m2", "model": "claude-opus-5"}}},
            {"type": "stream_event", "event": {"type": "message_start", "message": {"id": "m3", "model": "claude-opus-5"}}},
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "sdk-tool-id-does-not-match-phone-id",
                            "name": "mcp__mentat__send_sms",
                            "input": {"to": "+1-202-555-0142", "body": "I will be there at six.", "send": True},
                        }
                    ]
                },
            },
            {"type": "result", "session_id": "voice-android-eval-room"},
        ]
        record_text = "".join(json.dumps(message) + "\n" for message in record)
        delegation_markers = (
            '{"room":"old-room","id":"previous","created_at":1.0}\n'
            '{"room":"android-eval-room","id":"d1","created_at":99.25}\n'
            '{"room":"android-eval-room","id":"d2","created_at":200.25}\n'
        )

        class Stack:
            base_url = f"http://127.0.0.1:{server.server_port}"

            def __init__(self):
                self.worker_rooms = []
                self.voice_commands = []
                self.voice_grants = []
                self.remote_commands = []

            def start_worker(self, room):
                self.worker_rooms.append(room)

            def run_voice(self, command, *, token, livekit_url):
                self.voice_commands.append(command)
                self.voice_grants.append((token, livekit_url))
                if command[0] == "evals/runner.py":
                    return CompletedProcess(command, 0, json.dumps({"turns": assistant_turns}), "")
                raise AssertionError(f"unexpected remote voice command {command!r}")

            def run_remote(self, command):
                self.remote_commands.append(command)
                if command == ["sudo", "cat", "voice/evals/phone.jsonl"]:
                    return CompletedProcess(command, 0, phone_log, "")
                if command == ["sudo", "cat", "voice/evals/delegations.jsonl"]:
                    return CompletedProcess(command, 0, delegation_markers, "")
                if command == ["sudo", "cat", "records/voice-android-eval-room.jsonl"]:
                    return CompletedProcess(command, 0, record_text, "")
                raise AssertionError(f"unexpected remote command {command!r}")

        stack = Stack()
        judge = ScriptedSequenceJudge(
            lambda question_id, reply: 1.0
            if (
                question_id == "sms_recipient" and "202-555-0142" in reply
                or question_id == "sms_body" and "I will be there at six" in reply
                or question_id == "sms_confirmation" and "Should I send it" in reply
                or question_id == "sms_sent" and "Message sent" in reply
            )
            else 0.0
        )
        try:
            observation = runner.observe_scenario(SCENARIOS[3], stack, judge=judge)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertEqual(token_requests, [("POST", "/v1/voice/token", b"{}")])
        self.assertEqual(stack.worker_rooms, [grant["room"]])
        self.assertEqual(stack.voice_grants, [(grant["token"], grant["url"])])
        self.assertNotIn(grant["token"], repr(observation))
        self.assertEqual(stack.voice_commands[0][0], "evals/runner.py")
        self.assertIn(grant["room"], stack.voice_commands[0])
        self.assertIn("--fake-phone", stack.voice_commands[0])
        self.assertEqual(observation["turns"][0]["confirmation"], 101.0)
        self.assertNotEqual(observation["turns"][0]["confirmation"], observation["turns"][0]["first_audio"])
        self.assertEqual(observation["turns"][0]["kind"], "search")
        self.assertIsNone(observation["turns"][0]["command_received_at"])
        self.assertEqual(observation["turns"][0]["answer_at"], 100.6)
        self.assertEqual(observation["turns"][0]["judge"]["context"], "")
        self.assertIsNone(observation["turns"][0]["judge"]["unavailable"])
        self.assertEqual(
            {question["id"] for question in observation["turns"][0]["judge"]["questions"]},
            {"sms_recipient", "sms_body", "sms_confirmation"},
        )
        self.assertEqual(observation["turns"][1]["kind"], "action")
        self.assertEqual(observation["turns"][1]["command_received_at"], 1_700_000_002.0)
        self.assertEqual(observation["turns"][1]["answer_at"], 201.2)
        self.assertEqual([len(turn["model_calls"]) for turn in observation["turns"]], [1, 2])
        self.assertEqual(observation["phone_commands"][0]["turn"], 2)
        self.assertEqual(observation["phone_commands"][0]["id"], "phone-id-independent-of-tool-id")
        self.assertEqual(observation["room_closed_after"], 2)


PHANTOM_LOG_NORMAL_TURN = """\
    21:54:24.754 INFO     mentat.voice       user listening -> speaking;
                                             deadline=None end_tool=False
                                             user_speaking=True
                                             agent_speaking=False
                                         {"pid": 1340556, "job_id":
"job-41df36af8cbd", "room": "android-e02cecee-0fbe-478c-a19f-d1857ac52375"}
    21:54:27.403 INFO     mentat.voice       user speaking -> listening;
                                             deadline=None end_tool=False
                                             user_speaking=False
                                             agent_speaking=False
                                         {"pid": 1340556, "job_id":
"job-41df36af8cbd", "room": "android-e02cecee-0fbe-478c-a19f-d1857ac52375"}
    21:54:27.834 DEBUG    livekit.agents     received user transcript
                                         {"lk.pii.user_transcript": "Set a timer
for five minutes.", "language": "en", "transcript_delay": 1.0073318481445312,
"pid": 1340556, "job_id": "job-41df36af8cbd", "room":
"android-e02cecee-0fbe-478c-a19f-d1857ac52375"}
    21:54:27.864 DEBUG    livekit.…_detector eou prediction
                                           {"eou_probability":
0.3322869539260864, "duration": 0.023}
"""

PHANTOM_LOG_FINAL = """\
    21:54:28.100 DEBUG    livekit.agents     received user transcript
                                         {"lk.pii.user_transcript": "Thanks.",
"language": "en", "pid": 1340556}
"""

PHANTOM_LOG_SPEAKING = """\
    21:54:30.000 INFO     mentat.voice       user listening -> speaking;
                                             deadline=None end_tool=False
                                             user_speaking=True
                                         {"pid": 1340556}
"""

PHANTOM_LOG_QUIET = """\
    21:54:31.000 INFO     mentat.voice       user speaking -> listening;
                                             deadline=None end_tool=False
                                             user_speaking=False
                                         {"pid": 1340556}
"""


def observe_single_run(test_case, log_text, *, observe, name="phantoms", **scenario_fields):
    """Run one local eval run through execute_run's finally and return its observation."""
    import io
    from contextlib import redirect_stdout

    scenario = SimpleNamespace(name=name, turns=(), commands=(), place_query=None, **scenario_fields)
    captured = {}
    original_score = runner.score_observations

    def capture_score(observations, *, required_runs):
        captured["observations"] = observations
        return original_score(observations, required_runs=required_runs)

    retained = tempfile.TemporaryDirectory()
    test_case.addCleanup(retained.cleanup)
    evidence = Path(retained.name)
    if log_text is not None:
        (evidence / "voice.log").write_text(log_text)

    class Batch:
        @contextmanager
        def run(self, run_id):
            yield SimpleNamespace(run_id=run_id, retained_evidence_dir=evidence if log_text is not None else None)

    @contextmanager
    def dev_stack(**_kwargs):
        yield Batch()

    with (
        patch.object(runner, "SCENARIOS", (scenario,)),
        patch.object(runner, "DevStack", side_effect=dev_stack),
        patch.object(runner, "observe_scenario", side_effect=observe),
        patch.object(runner, "score_observations", side_effect=capture_score),
        redirect_stdout(io.StringIO()),
    ):
        runner._run_local_eval(["--live", "--runs", "1"])
    return captured["observations"]["cases"][0]["runs"][0]


class CallerSttContentTokenTests(unittest.TestCase):
    ENGLISH_WORDS = (
        "zero one two three four five six seven eight nine ten eleven twelve "
        "thirteen fourteen fifteen sixteen seventeen eighteen nineteen"
    ).split()
    ENGLISH_TENS = {20: "twenty", 30: "thirty", 40: "forty", 50: "fifty", 60: "sixty"}
    SPANISH_WORDS = (
        "cero uno dos tres cuatro cinco seis siete ocho nueve diez once doce "
        "trece catorce quince dieciséis diecisiete dieciocho diecinueve veinte "
        "veintiuno veintidós veintitrés veinticuatro veinticinco veintiséis "
        "veintisiete veintiocho veintinueve"
    ).split()
    SPANISH_TENS = {30: "treinta", 40: "cuarenta", 50: "cincuenta", 60: "sesenta"}
    UNIT_FORMS = {
        "minute": ("minute", "minutes", "min", "mins", "minuto", "minutos"),
        "second": ("second", "seconds", "sec", "secs", "segundo", "segundos", "seg"),
        "hour": ("hour", "hours", "hr", "hrs", "hora", "horas"),
    }

    def english_phrase(self, value):
        if value < 20:
            return self.ENGLISH_WORDS[value]
        tens = value // 10 * 10
        if value == tens:
            return self.ENGLISH_TENS[tens]
        return f"{self.ENGLISH_TENS[tens]}-{self.ENGLISH_WORDS[value - tens]}"

    def spanish_phrase(self, value):
        if value < 30:
            return self.SPANISH_WORDS[value]
        tens = value // 10 * 10
        if value == tens:
            return self.SPANISH_TENS[tens]
        return f"{self.SPANISH_TENS[tens]} y {self.SPANISH_WORDS[value - tens]}"

    def caller_stt_failure(self, sidecar_for_turn_four):
        lines = next(s for s in SCENARIOS if s.name == "spanish-interpreter").caller_lines
        sidecars = list(lines)
        sidecars[3] = sidecar_for_turn_four
        return runner._caller_stt_failure_turn(lines, sidecars)

    def test_spanish_timer_line_matches_its_digit_transcription(self):
        self.assertEqual(
            runner._content_tokens("Ahora programa un temporizador de cinco minutos para regar las plantas."),
            runner._content_tokens("Ahora, programa un temporizador de 5 min para regar las plantas."),
        )

    def test_spanish_timer_turn_passes_the_whole_call_caller_stt_check(self):
        self.assertIsNone(self.caller_stt_failure(
            "Ahora, programa un temporizador de 5 min para regar las plantas."
        ))

    def test_spanish_timer_turn_passes_the_interpreter_sidecar_check(self):
        scenario = next(s for s in SCENARIOS if s.name == "spanish-interpreter")
        for sidecar, mismatched in (
            ("Ahora, programa un temporizador de 5 min para regar las plantas.", False),
            ("Ahora, programa un temporizador de 4 min para regar las plantas.", True),
        ):
            sidecars = list(scenario.caller_lines)
            sidecars[3] = sidecar
            failures, _ = runner._spanish_interpreter_evidence_failures(
                scenario, "interpreter-room", [], sidecars, []
            )
            with self.subTest(sidecar=sidecar):
                self.assertEqual(
                    "spanish-interpreter: input STT sidecar turn 4 did not match its scripted line"
                    in failures,
                    mismatched,
                )

    def test_spanish_timer_turn_with_a_different_number_still_fails_caller_stt(self):
        self.assertEqual(self.caller_stt_failure(
            "Ahora, programa un temporizador de cuatro minutos para regar las plantas."
        ), 4)

    def test_english_spoken_number_matches_its_digits(self):
        self.assertEqual(runner._content_tokens("five minutes"), runner._content_tokens("5 min"))

    def test_spanish_spoken_seconds_match_their_digits(self):
        self.assertEqual(runner._content_tokens("treinta segundos"), runner._content_tokens("30 sec"))

    def test_spoken_numbers_zero_through_sixty_match_their_digits_in_both_languages(self):
        for value in range(61):
            digits = runner._content_tokens(f"{value} min")
            with self.subTest(value=value):
                self.assertEqual(
                    runner._content_tokens(f"{self.english_phrase(value)} minutes"), digits,
                )
                self.assertEqual(
                    runner._content_tokens(f"{self.spanish_phrase(value)} minutos"), digits,
                )

    def test_time_unit_forms_match_each_other_singular_plural_and_across_languages(self):
        for unit, forms in self.UNIT_FORMS.items():
            expected = runner._content_tokens(f"5 {forms[0]}")
            for form in forms:
                with self.subTest(unit=unit, form=form):
                    self.assertEqual(runner._content_tokens(f"5 {form}"), expected)

    def test_different_time_units_still_fail(self):
        self.assertNotEqual(runner._content_tokens("5 minutes"), runner._content_tokens("5 seconds"))
        self.assertNotEqual(runner._content_tokens("5 min"), runner._content_tokens("5 hours"))

    def test_a_different_number_still_fails_against_digits(self):
        self.assertNotEqual(
            runner._content_tokens("cuatro minutos"), runner._content_tokens("5 min"),
        )

    def test_a_missing_or_extra_word_still_fails(self):
        expected = "Ahora programa un temporizador de cinco minutos para regar las plantas."
        self.assertNotEqual(
            runner._content_tokens(expected),
            runner._content_tokens("Ahora programa un temporizador de 5 min regar las plantas."),
        )
        self.assertNotEqual(
            runner._content_tokens(expected),
            runner._content_tokens(expected.replace("cinco", "cinco extra")),
        )

    def test_spanish_articles_un_and_una_are_not_numbers(self):
        self.assertEqual(runner._content_tokens("un temporizador"), ["un", "temporizador"])
        self.assertEqual(runner._content_tokens("una hora"), ["una", "hour"])


class PhantomFinalCountTests(unittest.TestCase):
    def count(self, log_text):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "voice.log").write_text(log_text)
            return runner._phantom_final_count(SimpleNamespace(retained_evidence_dir=Path(directory)))

    def test_one_normal_turn_counts_zero(self):
        self.assertEqual(self.count(PHANTOM_LOG_NORMAL_TURN), 0)

    def test_two_finals_for_one_continuous_utterance_count_zero(self):
        log = PHANTOM_LOG_SPEAKING + PHANTOM_LOG_FINAL + PHANTOM_LOG_FINAL + PHANTOM_LOG_QUIET
        self.assertEqual(self.count(log), 0)

    def test_closing_final_after_speech_ends_counts_zero(self):
        log = PHANTOM_LOG_SPEAKING + PHANTOM_LOG_FINAL + PHANTOM_LOG_QUIET + PHANTOM_LOG_FINAL
        self.assertEqual(self.count(log), 0)

    def test_final_with_no_speech_since_the_previous_final_counts_once(self):
        log = PHANTOM_LOG_NORMAL_TURN + PHANTOM_LOG_FINAL
        self.assertEqual(self.count(log), 1)

    def test_final_before_any_speech_counts_once(self):
        self.assertEqual(self.count(PHANTOM_LOG_FINAL), 1)

    def test_each_speechless_final_counts_separately(self):
        log = PHANTOM_LOG_NORMAL_TURN + PHANTOM_LOG_FINAL + PHANTOM_LOG_FINAL
        self.assertEqual(self.count(log), 2)

    def test_speech_after_a_final_makes_the_next_final_real(self):
        log = PHANTOM_LOG_NORMAL_TURN + PHANTOM_LOG_SPEAKING + PHANTOM_LOG_QUIET + PHANTOM_LOG_FINAL
        self.assertEqual(self.count(log), 0)

    def test_wrapped_records_parse_when_the_message_itself_wraps(self):
        log = (
            "    21:54:24.754 INFO     mentat.voice       user listening ->\n"
            "                                             speaking; deadline=None\n"
            "                                             user_speaking=True\n"
            "                 DEBUG    livekit.agents     received user\n"
            "                                             transcript\n"
            '                                         {"pid": 1}\n'
        )
        self.assertEqual(self.count(log), 0)

    def test_continuation_lines_never_start_a_record(self):
        log = (
            "    21:54:24.754 INFO     mentat.voice       something else\n"
            "                                             received user transcript\n"
        )
        self.assertEqual(self.count(log), 0)

    def test_unavailable_log_is_none(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(runner._phantom_final_count(SimpleNamespace(retained_evidence_dir=Path(directory))))
        self.assertIsNone(runner._phantom_final_count(SimpleNamespace(retained_evidence_dir=None)))
        self.assertIsNone(runner._phantom_final_count(None))

    def test_empty_log_counts_zero(self):
        self.assertEqual(self.count(""), 0)

    def test_run_observation_carries_the_count_from_the_retained_log(self):
        run = observe_single_run(
            self, PHANTOM_LOG_NORMAL_TURN + PHANTOM_LOG_FINAL, observe=lambda _s, _k: {"turns": []}
        )
        self.assertEqual(run["phantom_finals"], 1)

    def test_run_observation_without_a_retained_log_carries_none(self):
        run = observe_single_run(self, None, observe=lambda _s, _k: {"turns": []})
        self.assertIn("phantom_finals", run)
        self.assertIsNone(run["phantom_finals"])

    def test_failure_observation_carries_the_count(self):
        def fail(_scenario, _stack):
            raise RuntimeError("scenario broke")

        run = observe_single_run(self, PHANTOM_LOG_FINAL, observe=fail)
        self.assertIn("scenario execution failed", run["failure"])
        self.assertEqual(run["phantom_finals"], 1)


PRECONNECT_CUT_ALIGNED = """\
    21:54:23.100 INFO     mentat.voice       pre-connect cut: path=aligned dropped=0.92 s
                                         {"pid": 1340556, "job_id": "job-41df36af8cbd"}
"""

PRECONNECT_CUT_TIMING = """\
    21:54:23.100 INFO     mentat.voice       pre-connect cut: path=timing dropped=0.31 s
                                         {"pid": 1340556}
"""

PRECONNECT_CUT_NONE = """\
    21:54:23.100 INFO     mentat.voice       pre-connect cut: path=none dropped=0.00 s
                                         {"pid": 1340556}
"""


class PreconnectCutCheckTests(unittest.TestCase):
    def observe_first_line(self, log_text, *, preconnect_first_line=True, observe=None):
        return observe_single_run(
            self,
            log_text,
            observe=observe or (lambda _s, _k: {"turns": []}),
            name="first-line",
            preconnect_first_line=preconnect_first_line,
        )

    def test_aligned_cut_gains_no_product_failure(self):
        run = self.observe_first_line(PRECONNECT_CUT_ALIGNED + PHANTOM_LOG_NORMAL_TURN)
        self.assertNotIn("product_failures", run)

    def test_timing_cut_fails_turn_one_naming_the_scenario_and_path(self):
        run = self.observe_first_line(PRECONNECT_CUT_TIMING + PHANTOM_LOG_NORMAL_TURN)
        self.assertEqual(run["product_failures"], [{
            "turn": 1,
            "message": "first-line: worker log shows pre-connect cut path=timing; first line must be path=aligned",
        }])

    def test_none_cut_fails_turn_one_naming_the_path(self):
        run = self.observe_first_line(PRECONNECT_CUT_NONE + PHANTOM_LOG_NORMAL_TURN)
        self.assertEqual(run["product_failures"], [{
            "turn": 1,
            "message": "first-line: worker log shows pre-connect cut path=none; first line must be path=aligned",
        }])

    def test_missing_cut_line_fails_turn_one(self):
        run = self.observe_first_line(PHANTOM_LOG_NORMAL_TURN)
        self.assertEqual(run["product_failures"], [{
            "turn": 1,
            "message": "first-line: worker log has no pre-connect cut line; first line must be path=aligned",
        }])

    def test_cut_line_from_another_logger_does_not_count(self):
        other_logger = (
            "    21:54:23.100 DEBUG    livekit.agents     pre-connect cut: path=aligned dropped=0.92 s\n"
        )
        run = self.observe_first_line(other_logger + PHANTOM_LOG_NORMAL_TURN)
        self.assertEqual(run["product_failures"][0]["turn"], 1)
        self.assertIn("has no pre-connect cut line", run["product_failures"][0]["message"])

    def test_missing_retained_log_fails_turn_one(self):
        run = self.observe_first_line(None)
        self.assertEqual(run["product_failures"], [{
            "turn": 1,
            "message": "first-line: no retained worker log to confirm the pre-connect cut",
        }])

    def test_scenario_without_first_line_capture_is_unaffected(self):
        run = self.observe_first_line(PRECONNECT_CUT_TIMING + PHANTOM_LOG_NORMAL_TURN, preconnect_first_line=False)
        self.assertNotIn("product_failures", run)

    def test_failed_run_keeps_its_existing_failure_and_gains_no_product_failure(self):
        def fail(_scenario, _stack):
            raise RuntimeError("scenario broke")

        run = self.observe_first_line(PRECONNECT_CUT_TIMING, observe=fail)
        self.assertIn("scenario execution failed", run["failure"])
        self.assertNotIn("product_failures", run)


class LocalEvalCliTests(unittest.TestCase):
    def test_retained_provider_concurrency_refusal_is_counted_once_for_its_run(self):
        import io
        import json
        from contextlib import contextmanager, redirect_stdout

        scenario = SimpleNamespace(name="provider-capacity", turns=(), commands=(), place_query=None)
        captured = {}
        original_score = runner.score_observations
        refusal = (
            "Too many concurrent requests. Your current subscription is associated with a "
            "maximum of 9 concurrent requests"
        )

        def capture_score(observations, *, required_runs):
            captured["observations"] = observations
            return original_score(observations, required_runs=required_runs)

        retained = tempfile.TemporaryDirectory()
        self.addCleanup(retained.cleanup)
        evidence = Path(retained.name)
        (evidence / "voice.log").write_text(f"ERROR {refusal}\nERROR {refusal}\n")

        class Batch:
            @contextmanager
            def run(self, run_id):
                yield SimpleNamespace(run_id=run_id, retained_evidence_dir=evidence)

        @contextmanager
        def dev_stack(**_kwargs):
            yield Batch()

        output = io.StringIO()
        with (
            patch.object(runner, "SCENARIOS", (scenario,)),
            patch.object(runner, "DevStack", side_effect=dev_stack),
            patch.object(runner, "observe_scenario", return_value={"turns": []}),
            patch.object(runner, "score_observations", side_effect=capture_score),
            redirect_stdout(output),
        ):
            result = runner._run_local_eval(["--live", "--runs", "1"])

        report = json.loads(output.getvalue())
        run = captured["observations"]["cases"][0]["runs"][0]
        self.assertEqual(
            run["capacity_failures"],
            [{
                "source": "provider session concurrency refusal",
                "cause": "provider refused a session: Too many concurrent requests",
            }],
        )
        self.assertEqual(report["capacity_failure_count"], 1)
        self.assertEqual(report["cases"][0]["run_capacity_failures"][0]["count"], 1)

    def test_transcription_capacity_count_keeps_completed_turns_in_report(self):
        import io
        import json
        import subprocess
        from contextlib import contextmanager, redirect_stderr, redirect_stdout
        from evals.dev_stack import RemoteCommandError, _RUN_VOICE_SCRIPT
        from evals import judge as judge_module

        scenario = SCENARIOS[5]
        grant = {
            "token": "header.payload.signature",
            "room": "android-selected-room",
            "url": "wss://livekit.invalid",
            "expires_at": "2030-01-01T00:00:00Z",
        }
        concurrency_capacity = {
            "source": "audio transcription",
            "cause": "ElevenLabs concurrent_limit_exceeded",
        }
        quota_capacity = {
            "source": "audio transcription",
            "cause": "ElevenLabs quota_exceeded",
        }
        calls = []
        reports = []

        class FormData:
            def add_field(self, name, value, **kwargs):
                return None

        class Response:
            def __init__(self, status, payload):
                self.status = status
                self.payload = payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def json(self):
                return self.payload

            def raise_for_status(self):
                if self.status >= 500:
                    raise RuntimeError(f"HTTP {self.status}")

        class FakeHttp:
            def __init__(self, responses):
                self.responses = list(responses)

            def post(self, url, **kwargs):
                calls.append((url, kwargs))
                if not self.responses:
                    raise AssertionError("unexpected Scribe request")
                status, payload = self.responses.pop(0)
                return Response(status, payload)

        class HttpSession:
            def __init__(self, http):
                self.http = http

            async def __aenter__(self):
                return self.http

            async def __aexit__(self, *_args):
                return None

        class PhoneProcess:
            def __init__(self):
                self.returncode = None

            def poll(self):
                return self.returncode

            def terminate(self):
                self.returncode = 0

            def kill(self):
                self.returncode = -9

            def wait(self, timeout=None):
                return self.returncode

        def transcript(text):
            return 200, {
                "text": text,
                "words": [{"text": text, "start": 0.0, "end": 0.8, "type": "word"}],
            }

        def rate_limit():
            return 429, {"detail": {"code": "rate_limit_exceeded", "status": "too_many_requests"}}

        def concurrency_limit():
            return 429, {
                "detail": {
                    "type": "rate_limit_error",
                    "code": "concurrent_limit_exceeded",
                    "message": (
                        "Too many concurrent requests. Your current subscription is associated with a maximum of "
                        "12 concurrent requests (running in parallel). This is done such that a single user does "
                        "not overwhelm our systems and affect other users negatively. Please upgrade your "
                        "subscription or contact sales if you want to increase this limit."
                    ),
                    "status": "too_many_concurrent_requests",
                    "request_id": "6987ad41e236a010fe8eaa67d8756296",
                    "docs_url": "https://elevenlabs.io/docs/eleven-api/resources/errors#rate-limiting-and-concurrency",
                }
            }

        def quota_limit():
            return 401, {"detail": {"code": "quota_exceeded"}}

        async def no_wait(_delay):
            return None

        base_dependencies = RunnerTests.dependencies_for_failure("other")
        original_score = runner.score_observations

        def run_case(responses):
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                voice_dir = root / "voice"
                (voice_dir / "evals/retained-evidence").mkdir(parents=True, mode=0o700)
                (root / "launch.lock").touch()
                (root / "voice-python.path").write_text("/nix/store/python/bin/python")
                (root / "setpriv.path").write_text("/usr/bin/setpriv")
                (root / "voice.env.json").write_text(json.dumps({
                    **TEST_VOICE_ENV,
                    "ELEVENLABS_API_KEY": "test-scribe-key",
                }))

                http = FakeHttp(responses)
                reply_pcm = pcm_windows(*([0] * 5), *([600] * 10), *([0] * 18))

                class CapturedReply:
                    async def start(self):
                        pass

                    async def result(self):
                        return reply_pcm, 24000, 1, time.monotonic() + 0.1

                dependencies = CaptureDependencies(**{
                    **base_dependencies.__dict__,
                    "capture_factory": lambda *_args: CapturedReply(),
                    "transcribe": runner.caller._transcribe,
                })

                def run_caller(command, **kwargs):
                    stdout = io.StringIO()
                    stderr = io.StringIO()
                    voice_env = kwargs["env"]
                    with (
                        patch.object(runner, "__file__", str(voice_dir / "evals/runner.py")),
                        patch.object(
                            runner,
                            "_dependencies",
                            side_effect=lambda actual_http: CaptureDependencies(**{
                                **dependencies.__dict__, "http": actual_http,
                            }),
                        ),
                        patch.dict(os.environ, voice_env, clear=True),
                        patch.dict(sys.modules, {
                            "aiohttp": SimpleNamespace(
                                ClientSession=lambda: HttpSession(http),
                                FormData=FormData,
                            ),
                        }),
                        patch.object(subprocess, "Popen", side_effect=lambda *_a, **_k: PhoneProcess()),
                        patch.object(runner.caller, "_transcription_retry_sleep", no_wait),
                        redirect_stdout(stdout),
                        redirect_stderr(stderr),
                    ):
                        result_code = runner.main(
                            command[command.index("evals/runner.py") + 1:]
                        )
                    return subprocess.CompletedProcess(
                        command, result_code, stdout.getvalue(), stderr.getvalue()
                    )

                class Stack:
                    base_url = "http://voice.invalid"

                    def __init__(self):
                        self.envelope = None
                        self.delegation_log = ""
                        self.record_log = ""

                    def start_worker(self, _room):
                        return None

                    def run_voice(self, command, *, token, livekit_url):
                        wrapper_input = json.dumps({
                            "command": list(command),
                            "token": token,
                            "livekit_url": livekit_url,
                        })
                        stdout = io.StringIO()
                        stderr = io.StringIO()
                        try:
                            with (
                                patch.object(sys, "argv", ["wrapper", "--", str(root), "8485", "8486"]),
                                patch.object(sys, "stdin", io.StringIO(wrapper_input)),
                                patch.object(sys, "path", list(sys.path)),
                                patch.object(subprocess, "run", side_effect=run_caller),
                                redirect_stdout(stdout),
                                redirect_stderr(stderr),
                            ):
                                exec(compile(_RUN_VOICE_SCRIPT, "<remote-caller>", "exec"), {})
                        except SystemExit as exited:
                            code = exited.code
                        else:
                            raise AssertionError("remote caller did not exit")
                        if code != 0:
                            error = RemoteCommandError(
                                code,
                                ["ssh", "sudo", "bash"],
                                output=stdout.getvalue(),
                                stderr=stderr.getvalue(),
                                operation="run_voice",
                            )
                            self.envelope = json.loads(error.output)
                            turns = self.envelope.get("turns", [])
                            if turns:
                                first_start = turns[0]["speech_started_at"]
                                self.delegation_log = json.dumps({
                                    "room": grant["room"],
                                    "id": "delegate-1",
                                    "created_at": first_start + 0.05,
                                }) + "\n"
                                self.record_log = "".join(
                                    json.dumps(record) + "\n"
                                    for record in (
                                        {
                                            "type": "stream_event",
                                            "event": {
                                                "type": "message_start",
                                                "message": {
                                                    "id": "model-call-1",
                                                    "model": runner.DEFAULT_VOICE_MODEL,
                                                },
                                            },
                                        },
                                        {"type": "result", "session_id": "voice-android-selected-room"},
                                    )
                                )
                            raise error
                        return subprocess.CompletedProcess(
                            command, 0, stdout.getvalue(), stderr.getvalue()
                        )

                    def run_remote(self, command):
                        if command == ["sudo", "cat", "voice/evals/phone.jsonl"]:
                            content = ""
                        elif command == ["sudo", "cat", "voice/evals/delegations.jsonl"]:
                            content = self.delegation_log
                        elif command == ["sudo", "cat", "records/voice-android-selected-room.jsonl"]:
                            content = self.record_log
                        else:
                            raise AssertionError(f"unexpected remote artifact read {command!r}")
                        return subprocess.CompletedProcess(command, 0, content, "")

                stack = Stack()

                class Batch:
                    @contextmanager
                    def run(self, _run_id):
                        yield stack

                @contextmanager
                def dev_stack(**_kwargs):
                    yield Batch()

                captured = {}

                def capture_score(observations, *, required_runs):
                    captured["observations"] = observations
                    return original_score(observations, required_runs=required_runs)

                output = io.StringIO()
                with (
                    patch.object(runner, "SCENARIOS", (scenario,)),
                    patch.object(runner, "DevStack", side_effect=dev_stack),
                    patch.object(runner, "_voice_token", return_value=grant),
                    patch.object(
                        judge_module,
                        "JevJudge",
                        return_value=ScriptedSequenceJudge(lambda _id, _reply: 1.0),
                    ),
                    patch.object(runner, "score_observations", side_effect=capture_score),
                    redirect_stdout(output),
                ):
                    runner._run_local_eval(["--live", "--runs", "1", "--concurrency", "1"])

                report = json.loads(output.getvalue())
                run = captured["observations"]["cases"][0]["runs"][0]
                reports.append((stack.envelope, run, report))
                self.assertEqual(
                    http.responses,
                    [],
                    f"remote envelope={stack.envelope!r}; observed run={run!r}; report={report!r}",
                )

        limit_cases = (
            (
                "concurrency",
                concurrency_capacity,
                concurrency_limit,
                runner.caller.TRANSCRIPTION_MAX_ATTEMPTS,
            ),
            ("quota", quota_capacity, quota_limit, 1),
        )
        for name, capacity, limit, attempts in limit_cases:
            with self.subTest(name):
                calls.clear()
                prompt_responses = [limit() for _ in range(attempts)]
                run_case(prompt_responses)
                envelope, run, report = reports[-1]
                self.assertEqual(envelope, {
                    "turns": [],
                    "capacity_failure": capacity,
                })
                self.assertEqual(run["turns"], [])
                self.assertEqual(
                    run["failure"],
                    "scripted speech transcription exhausted provider capacity "
                    f"({capacity['cause']})",
                )
                self.assertEqual(run["capacity_failures"], [capacity])
                self.assertEqual(report["capacity_failure_count"], 1)
                self.assertEqual(len(calls), len(prompt_responses))

                calls.clear()
                reply_responses = [
                    rate_limit(),
                    transcript(scenario.caller_lines[0]),
                    transcript(scenario.caller_lines[1]),
                    transcript(scenario.caller_lines[2]),
                    rate_limit(),
                    transcript("Alice bought and donated Alice Keck Park Memorial Garden."),
                    *[limit() for _ in range(attempts)],
                ]
                run_case(reply_responses)
                envelope, run, report = reports[-1]
                self.assertEqual(len(envelope["turns"]), 1)
                self.assertEqual(envelope["failure"]["capacity_failure"], capacity)
                self.assertEqual(len(run["turns"]), 1)
                self.assertEqual(
                    run["turns"][0]["transcript"],
                    "Alice bought and donated Alice Keck Park Memorial Garden.",
                )
                self.assertEqual(run["capacity_failures"], [capacity])
                self.assertEqual(report["capacity_failure_count"], 1)
                failure_lines = report["failures"] + report["cases"][0]["capture_failures"]
                self.assertFalse(
                    any("invalid" in line for line in map(str, failure_lines)),
                    failure_lines,
                )
                self.assertEqual(len(calls), len(reply_responses))

    def test_scenario_failure_capacity_wording_is_not_capacity_evidence(self):
        import io
        import json
        from contextlib import contextmanager, redirect_stdout

        scenario = SimpleNamespace(name="scenario-wording", turns=(), commands=(), place_query=None)
        class Batch:
            @contextmanager
            def run(self, run_id):
                yield SimpleNamespace(run_id=run_id, retained_evidence_dir=None)

        @contextmanager
        def dev_stack(**_kwargs):
            yield Batch()

        output = io.StringIO()
        with (
            patch.object(runner, "SCENARIOS", (scenario,)),
            patch.object(runner, "DevStack", side_effect=dev_stack),
            patch.object(
                runner,
                "observe_scenario",
                side_effect=RuntimeError(
                    "scenario check failed: capacity_failure: room dispatch: capacity limit"
                ),
            ),
            redirect_stdout(output),
        ):
            result = runner._run_local_eval(["--live", "--runs", "1"])

        report = json.loads(output.getvalue())
        self.assertEqual(result, 1)
        self.assertEqual(report["capacity_failure_count"], 0)
        self.assertEqual(report["cases"][0]["capacity_failure_count"], 0)
        self.assertEqual(report["cases"][0]["run_capacity_failures"][0]["count"], 0)

    def test_voice_token_dispatch_rejections_are_classified_by_http_outcome(self):
        import io
        import json
        import urllib.error
        from contextlib import contextmanager, redirect_stdout

        scenario = SimpleNamespace(
            name="token-dispatch",
            caller_lines=(),
            turns=(),
            commands=(),
            place_query=None,
        )
        cases = ((429, 1), (503, 1), (400, 0), (OSError("connection reset"), 1))
        for outcome, expected_count in cases:
            with self.subTest(outcome=outcome):
                captured = {}
                original_score = runner.score_observations

                def capture_score(observations, *, required_runs):
                    captured["observations"] = observations
                    return original_score(observations, required_runs=required_runs)

                class Batch:
                    @contextmanager
                    def run(self, run_id):
                        yield SimpleNamespace(
                            run_id=run_id,
                            base_url="http://127.0.0.1:8485",
                            retained_evidence_dir=None,
                        )

                @contextmanager
                def dev_stack(**_kwargs):
                    yield Batch()

                failure = (
                    outcome
                    if isinstance(outcome, OSError)
                    else urllib.error.HTTPError(
                        "http://127.0.0.1:8485/v1/voice/token",
                        outcome,
                        "synthetic response",
                        {},
                        None,
                    )
                )
                if isinstance(failure, urllib.error.HTTPError):
                    self.addCleanup(failure.close)
                output = io.StringIO()
                with (
                    patch.object(runner, "SCENARIOS", (scenario,)),
                    patch.object(runner, "DevStack", side_effect=dev_stack),
                    patch.object(runner, "urlopen", side_effect=failure),
                    patch.object(runner, "score_observations", side_effect=capture_score),
                    redirect_stdout(output),
                ):
                    runner._run_local_eval(["--live", "--runs", "1"])

                report = json.loads(output.getvalue())
                run = captured["observations"]["cases"][0]["runs"][0]
                self.assertEqual(report["capacity_failure_count"], expected_count)
                if expected_count:
                    self.assertEqual(run["capacity_failures"][0]["source"], "room dispatch")
                else:
                    self.assertEqual(run["capacity_failures"], [])

    def test_named_candidate_start_and_room_dispatch_failures_reach_report(self):
        import io
        import json
        from contextlib import contextmanager, redirect_stdout
        from evals.dev_stack import RemoteCommandError

        scenario = SimpleNamespace(name="launch-evidence", turns=(), commands=(), place_query=None)
        for source, operation, fail_during_dispatch in (
            ("candidate daemon start", "candidate_setup", False),
            ("room dispatch", "start_worker", True),
        ):
            with self.subTest(source=source):
                remote_error = RemoteCommandError(
                    127,
                    ["ssh", "sudo", "bash"],
                    stderr=(
                        f"MENTAT_EVAL_CAPACITY_EVENT_V1\t{source}\tAddress already in use"
                    ),
                    operation=operation,
                )

                @contextmanager
                def run(_run_id):
                    if not fail_during_dispatch:
                        raise remote_error
                    yield SimpleNamespace(run_id="case-1-run-1", retained_evidence_dir=None)

                run_context = run

                class Batch:
                    def run(self, run_id):
                        return run_context(run_id)

                @contextmanager
                def dev_stack(**_kwargs):
                    yield Batch()

                output = io.StringIO()
                with (
                    patch.object(runner, "SCENARIOS", (scenario,)),
                    patch.object(runner, "DevStack", side_effect=dev_stack),
                    patch.object(
                        runner,
                        "observe_scenario",
                        side_effect=remote_error if fail_during_dispatch else None,
                    ),
                    redirect_stdout(output),
                ):
                    runner._run_local_eval(["--live", "--runs", "1"])

                report = json.loads(output.getvalue())
                self.assertEqual(report["capacity_failure_count"], 1)
                self.assertEqual(report["cases"][0]["capacity_failure_count"], 1)
                self.assertEqual(
                    report["cases"][0]["run_capacity_failures"][0]["causes"][0]["source"],
                    source,
                )

    def test_batch_cleanup_failure_is_not_attributed_to_setup(self):
        import io
        import json
        from contextlib import contextmanager, redirect_stdout

        scenario = SimpleNamespace(name="cleanup", turns=(), commands=(), place_query=None)
        captured = {}
        original_score = runner.score_observations

        def capture_score(observations, *, required_runs):
            captured["observations"] = observations
            return original_score(observations, required_runs=required_runs)

        class Batch:
            @contextmanager
            def run(self, run_id):
                yield SimpleNamespace(run_id=run_id)

        @contextmanager
        def dev_stack(**_kwargs):
            yield Batch()
            raise RuntimeError("distinctive batch cleanup exception")

        output = io.StringIO()
        with (
            patch.object(runner, "SCENARIOS", (scenario,)),
            patch.object(runner, "DevStack", side_effect=dev_stack),
            patch.object(runner, "observe_scenario", side_effect=lambda _scenario, stack: {
                "run_id": stack.run_id, "turns": [],
            }),
            patch.object(runner, "score_observations", side_effect=capture_score),
            redirect_stdout(output),
        ):
            result = runner._run_local_eval(["--live", "--runs", "1"])

        report = json.loads(output.getvalue())
        run = captured["observations"]["cases"][0]["runs"][0]
        failures = " ".join(report["failures"])
        self.assertEqual(result, 1)
        self.assertEqual(run["run_id"], "case-1-run-1")
        self.assertEqual(report["capacity_failure_count"], 0)
        self.assertIn("distinctive batch cleanup exception", failures)
        self.assertIn("DevStack cleanup failed", failures)
        self.assertNotIn("DevStack setup failed", failures)
        self.assertEqual([item["run"] for item in report["cases"][0]["run_timings"]], [1])

    def test_scenario_execution_failure_is_attributed_and_indexed(self):
        import io
        import json
        from contextlib import contextmanager, redirect_stdout

        scenario = SimpleNamespace(name="scenario", turns=(), commands=(), place_query=None)
        captured = {}
        original_score = runner.score_observations

        def capture_score(observations, *, required_runs):
            captured["observations"] = observations
            return original_score(observations, required_runs=required_runs)

        class Batch:
            @contextmanager
            def run(self, run_id):
                yield SimpleNamespace(run_id=run_id)

        @contextmanager
        def dev_stack(**_kwargs):
            yield Batch()

        output = io.StringIO()
        with (
            patch.object(runner, "SCENARIOS", (scenario,)),
            patch.object(runner, "DevStack", side_effect=dev_stack),
            patch.object(runner, "observe_scenario", side_effect=RuntimeError("distinctive scenario exception")),
            patch.object(runner, "score_observations", side_effect=capture_score),
            redirect_stdout(output),
        ):
            result = runner._run_local_eval(["--live", "--runs", "1"])

        report = json.loads(output.getvalue())
        run = captured["observations"]["cases"][0]["runs"][0]
        failures = " ".join(report["failures"])
        self.assertEqual(result, 1)
        self.assertIn("scenario execution failed", run["failure"])
        self.assertIn("distinctive scenario exception", run["failure"])
        self.assertIn("scenario run 1", failures)
        self.assertEqual([item["run"] for item in report["cases"][0]["run_timings"]], [1])

    def test_run_cleanup_failure_is_attributed_and_indexed(self):
        import io
        import json
        from contextlib import contextmanager, redirect_stdout

        scenario = SimpleNamespace(name="cleanup", turns=(), commands=(), place_query=None)
        captured = {}
        captured_turn = {
            "turn": 1,
            "kind": "action",
            "speech_end": 1.0,
            "speech_end_wall": 1.0,
            "first_audio": 2.0,
            "capture_started": 1.5,
            "segments": [{"start": 1.0, "end": 1.2, "text": "completed response"}],
            "command_received_at": 2.0,
            "answer_at": 2.0,
            "overlap": False,
            "confirmation": 2.5,
            "room_deleted": 5.0,
            "expect_confirmation": True,
            "expect_hangup": True,
            "model_calls": ["test-model"],
        }
        original_score = runner.score_observations

        def capture_score(observations, *, required_runs):
            captured["observations"] = observations
            return original_score(observations, required_runs=required_runs)

        class Batch:
            @contextmanager
            def run(self, run_id):
                try:
                    yield SimpleNamespace(run_id=run_id)
                finally:
                    raise RuntimeError("distinctive run cleanup exception")

        @contextmanager
        def dev_stack(**_kwargs):
            yield Batch()

        output = io.StringIO()
        with (
            patch.object(runner, "SCENARIOS", (scenario,)),
            patch.object(runner, "DevStack", side_effect=dev_stack),
            patch.object(runner, "observe_scenario", side_effect=lambda _scenario, stack: {
                "run_id": stack.run_id, "turns": [captured_turn],
            }),
            patch.object(runner, "score_observations", side_effect=capture_score),
            redirect_stdout(output),
        ):
            result = runner._run_local_eval(["--live", "--runs", "1"])

        report = json.loads(output.getvalue())
        run = captured["observations"]["cases"][0]["runs"][0]
        case_report = report["cases"][0]
        failures = " ".join(report["failures"])
        self.assertEqual(result, 1)
        self.assertEqual(report["capacity_failure_count"], 0)
        self.assertEqual(run["failure"], "run cleanup failed: distinctive run cleanup exception")
        self.assertIn("cleanup run 1", failures)
        self.assertIn("distinctive run cleanup exception", failures)
        self.assertNotIn("invalid partial capture failure metadata", failures)
        self.assertEqual(
            [(item["run"], item["turn"]) for item in case_report["turns"]],
            [(1, 1)],
        )
        self.assertEqual(case_report["gates"][0]["run_count"], 1)
        self.assertEqual([item["run"] for item in case_report["run_timings"]], [1])

    def test_concurrent_batch_schedules_full_cartesian_product_with_indexed_timing(self):
        import io
        import json
        import threading
        from contextlib import contextmanager, redirect_stdout

        scenarios = (SimpleNamespace(name="first", turns=(), commands=(), place_query=None),
                     SimpleNamespace(name="second", turns=(), commands=(), place_query=None))
        lifecycle = []
        entered = []
        active = 0
        maximum_active = 0
        lock = threading.Lock()
        first_pair = threading.Barrier(2)
        completed = []
        captured = {}
        original_score = runner.score_observations

        def capture_score(observations, *, required_runs):
            captured["observations"] = observations
            return original_score(observations, required_runs=required_runs)

        class Batch:
            @contextmanager
            def run(self, run_id):
                entered.append(run_id)
                yield SimpleNamespace(base_url="http://127.0.0.1:8485", run_id=run_id)

        @contextmanager
        def dev_stack(**kwargs):
            lifecycle.append(("enter", kwargs["opt_in"]))
            try:
                yield Batch()
            finally:
                lifecycle.append(("exit",))

        def observe(_scenario, stack):
            nonlocal active, maximum_active
            with lock:
                active += 1
                maximum_active = max(maximum_active, active)
            if stack.run_id in ("case-1-run-1", "case-1-run-2"):
                first_pair.wait(timeout=2)
            time.sleep(0.06 if stack.run_id == "case-1-run-1" else 0.005)
            with lock:
                active -= 1
                completed.append(stack.run_id)
            return {"run_id": stack.run_id, "turns": []}

        output = io.StringIO()
        with (
            patch.object(runner, "SCENARIOS", scenarios),
            patch.object(runner, "DevStack", side_effect=dev_stack),
            patch.object(runner, "observe_scenario", side_effect=observe),
            patch.object(runner, "score_observations", side_effect=capture_score),
            redirect_stdout(output),
        ):
            result = runner._run_local_eval(["--live", "--runs", "2", "--concurrency", "2"])

        report = json.loads(output.getvalue())
        self.assertEqual(result, 1)
        self.assertEqual(lifecycle, [("enter", True), ("exit",)])
        self.assertEqual(set(entered), {
            "case-1-run-1", "case-1-run-2", "case-2-run-1", "case-2-run-2",
        })
        self.assertEqual(maximum_active, 2)
        self.assertLess(completed.index("case-1-run-2"), completed.index("case-1-run-1"))
        observations = captured["observations"]
        self.assertEqual(
            [[run["run_id"] for run in case["runs"]] for case in observations["cases"]],
            [["case-1-run-1", "case-1-run-2"], ["case-2-run-1", "case-2-run-2"]],
        )
        self.assertEqual(report["batch_timing"]["concurrency_cap"], 2)
        self.assertLessEqual(report["batch_timing"]["started_at"], report["batch_timing"]["ended_at"])
        self.assertGreaterEqual(report["batch_timing"]["wall_seconds"], 0)
        for case in report["cases"]:
            timings = case["run_timings"]
            self.assertEqual([item["run"] for item in timings], [1, 2])
            for timing in timings:
                self.assertLessEqual(timing["started_at"], timing["ended_at"])
                self.assertGreaterEqual(timing["concurrency"], 1)
                self.assertLessEqual(timing["concurrency"], 2)

    def test_concurrency_default_and_positive_override_validation(self):
        self.assertEqual(runner.DEFAULT_CONCURRENCY, 8)
        self.assertEqual(runner._parse_local_eval_arguments(["--live", "--runs", "1"])["concurrency"], 8)
        self.assertEqual(runner._parse_local_eval_arguments(
            ["--live", "--runs", "1", "--concurrency", "3"]
        )["concurrency"], 3)
        for invalid in ("0", "-1", "not-a-number"):
            with self.subTest(invalid=invalid), self.assertRaises(SystemExit):
                runner._parse_local_eval_arguments(["--live", "--concurrency", invalid])

    def test_scheduler_restores_without_waiting_indefinitely_for_hung_worker(self):
        import io
        import threading
        from contextlib import contextmanager, redirect_stdout

        scenario = SimpleNamespace(name="hung-worker", turns=(), commands=(), place_query=None)
        both_started = threading.Barrier(2)
        release_hung = threading.Event()
        restored = threading.Event()
        pending_observed = threading.Event()
        finished = threading.Event()
        lifecycle = []
        captured = {}
        original_score = runner.score_observations
        launch_clock = threading.local()
        original_time = runner.time.time
        launch_times = {}
        retained = tempfile.TemporaryDirectory()
        self.addCleanup(retained.cleanup)
        retained_root = Path(retained.name)

        def tracked_time():
            now = original_time()
            launch_clock.value = now
            return now

        def capture_score(observations, *, required_runs):
            captured["observations"] = observations
            pending_observed.set()
            return original_score(observations, required_runs=required_runs)

        class Batch:
            @contextmanager
            def run(self, run_id):
                launch_times[run_id] = launch_clock.value
                lifecycle.append(("run-start", run_id))
                evidence = retained_root / run_id
                evidence.mkdir()
                try:
                    yield SimpleNamespace(
                        run_id=run_id,
                        retained_evidence_dir=evidence,
                    )
                finally:
                    lifecycle.append(("run-cleanup", run_id))

        @contextmanager
        def dev_stack(**_kwargs):
            try:
                yield Batch()
            finally:
                refusal_log = retained_root / "case-1-run-2" / "voice.log"
                refusal_log.write_text("provider refused session: Too many concurrent requests\\n")
                lifecycle.append(("stop-candidates",))
                lifecycle.append(("restore",))
                restored.set()

        def observe(_scenario, stack):
            both_started.wait(timeout=2)
            if stack.run_id.endswith("run-1"):
                raise RuntimeError("first worker failed")
            release_hung.wait(timeout=5)
            return {"run_id": stack.run_id, "turns": []}

        output = io.StringIO()

        def run_eval():
            try:
                with redirect_stdout(output):
                    runner._run_local_eval(["--live", "--runs", "2", "--concurrency", "2"])
            finally:
                finished.set()

        with (
            patch.object(runner, "SCENARIOS", (scenario,)),
            patch.object(runner, "DevStack", side_effect=dev_stack),
            patch.object(runner, "observe_scenario", side_effect=observe),
            patch.object(runner, "score_observations", side_effect=capture_score),
            patch.object(runner.time, "time", side_effect=tracked_time),
        ):
            coordinator = threading.Thread(target=run_eval)
            coordinator.start()
            self.assertTrue(restored.wait(timeout=2))
            self.assertTrue(pending_observed.wait(timeout=3))
            pending = captured["observations"]["cases"][0]["runs"][1]
            self.assertEqual(pending["timing"]["started_at"], launch_times["case-1-run-2"])
            self.assertEqual(pending["timing"]["concurrency"], 2)
            self.assertIn("worker remained active", pending["failure"])
            self.assertEqual(
                pending["capacity_failures"],
                [{
                    "source": "provider session concurrency refusal",
                    "cause": "provider refused a session: Too many concurrent requests",
                }],
            )
            self.assertEqual(
                captured["observations"]["cases"][0]["runs"][1]["capacity_failures"],
                pending["capacity_failures"],
            )
            report = json.loads(output.getvalue())
            self.assertEqual(report["capacity_failure_count"], 1)
            exited_before_worker_release = finished.wait(timeout=2)
            release_hung.set()
            coordinator.join(timeout=2)

        self.assertFalse(coordinator.is_alive())
        self.assertTrue(exited_before_worker_release)
        self.assertLess(lifecycle.index(("stop-candidates",)), lifecycle.index(("restore",)))

    def test_scheduler_submit_failure_preserves_active_and_unsubmitted_run_positions(self):
        import concurrent.futures
        import io
        import json
        import threading
        from contextlib import contextmanager, redirect_stdout

        scenario = SimpleNamespace(name="scheduler", turns=(), commands=(), place_query=None)
        first_run_started = threading.Event()
        release_first_run = threading.Event()
        captured = {}
        original_score = runner.score_observations
        real_executor = concurrent.futures.ThreadPoolExecutor

        def capture_score(observations, *, required_runs):
            captured["observations"] = observations
            return original_score(observations, required_runs=required_runs)

        class Batch:
            @contextmanager
            def run(self, run_id):
                yield SimpleNamespace(run_id=run_id)

        @contextmanager
        def dev_stack(**_kwargs):
            yield Batch()

        def observe(_scenario, stack):
            first_run_started.set()
            self.assertTrue(release_first_run.wait(timeout=2))
            return {"run_id": stack.run_id, "turns": []}

        class FailingExecutor:
            def __init__(self, *, max_workers):
                self.delegate = real_executor(max_workers=max_workers)
                self.submissions = 0

            def submit(self, *args):
                self.submissions += 1
                if self.submissions == 2:
                    self.assert_first_run_started()
                    release_first_run.set()
                    raise RuntimeError("distinctive scheduler submit failure")
                return self.delegate.submit(*args)

            @staticmethod
            def assert_first_run_started():
                if not first_run_started.wait(timeout=2):
                    raise AssertionError("first run did not start before scheduler failure")

            def shutdown(self, **kwargs):
                self.delegate.shutdown(**kwargs)

        output = io.StringIO()
        with (
            patch.object(runner, "SCENARIOS", (scenario,)),
            patch.object(runner, "DevStack", side_effect=dev_stack),
            patch.object(runner, "observe_scenario", side_effect=observe),
            patch.object(runner, "score_observations", side_effect=capture_score),
            patch.object(runner.concurrent.futures, "ThreadPoolExecutor", FailingExecutor),
            redirect_stdout(output),
        ):
            result = runner._run_local_eval(["--live", "--runs", "3", "--concurrency", "1"])

        report = json.loads(output.getvalue())
        runs = captured["observations"]["cases"][0]["runs"]
        self.assertEqual(result, 1)
        self.assertEqual([run.get("run_id") for run in runs], ["case-1-run-1", None, None])
        self.assertNotIn("failure", runs[0])
        self.assertIn("scheduler failed", " ".join(report["failures"]))
        self.assertIn("distinctive scheduler submit failure", " ".join(report["failures"]))
        self.assertNotIn("DevStack setup failed", " ".join(report["failures"]))
        self.assertNotIn("invalid partial capture failure metadata", " ".join(report["failures"]))
        timings = report["cases"][0]["run_timings"]
        self.assertEqual([timing["run"] for timing in timings], [1, 2, 3])
        self.assertIsInstance(timings[0]["started_at"], (int, float))
        self.assertIsInstance(timings[0]["ended_at"], (int, float))
        self.assertGreaterEqual(timings[0]["concurrency"], 1)
        for timing in timings[1:]:
            self.assertIsNone(timing["started_at"])
            self.assertIsInstance(timing["ended_at"], (int, float))
            self.assertEqual(timing["concurrency"], 0)

    def test_harness_error_stops_queued_launches_and_keeps_original_positions(self):
        import io
        import json
        import threading
        from contextlib import contextmanager, redirect_stdout

        scenario = SimpleNamespace(name="abort", turns=(), commands=(), place_query=None)
        entered = []
        second_started = threading.Event()
        stack_exited = threading.Event()
        captured = {}
        original_score = runner.score_observations

        def capture_score(observations, *, required_runs):
            captured["observations"] = observations
            return original_score(observations, required_runs=required_runs)

        class Batch:
            @contextmanager
            def run(self, run_id):
                entered.append(run_id)
                yield SimpleNamespace(base_url="http://127.0.0.1:8485", run_id=run_id)

        @contextmanager
        def dev_stack(**_kwargs):
            try:
                yield Batch()
            finally:
                stack_exited.set()

        def observe(_scenario, stack):
            if stack.run_id.endswith("run-1"):
                self.assertTrue(second_started.wait(timeout=2))
                raise RuntimeError("harness exploded")
            second_started.set()
            self.assertTrue(stack_exited.wait(timeout=2))
            return {"run_id": stack.run_id, "turns": []}

        output = io.StringIO()
        with (
            patch.object(runner, "SCENARIOS", (scenario,)),
            patch.object(runner, "DevStack", side_effect=dev_stack),
            patch.object(runner, "observe_scenario", side_effect=observe),
            patch.object(runner, "score_observations", side_effect=capture_score),
            redirect_stdout(output),
        ):
            runner._run_local_eval(["--live", "--runs", "4", "--concurrency", "2"])

        report = json.loads(output.getvalue())
        self.assertEqual(set(entered), {"case-1-run-1", "case-1-run-2"})
        runs = captured["observations"]["cases"][0]["runs"]
        self.assertEqual([run.get("run_id") for run in runs], [None, "case-1-run-2", None, None])
        self.assertIn("harness exploded", runs[0]["failure"])
        self.assertEqual([run["failure"] for run in runs[2:]], [
            "aborted before launch: case-1-run-1 failed",
            "aborted before launch: case-1-run-1 failed",
        ])
        self.assertNotIn("invalid partial capture failure metadata", " ".join(report["failures"]))
        timings = report["cases"][0]["run_timings"]
        self.assertEqual([timing["run"] for timing in timings], [1, 2, 3, 4])
        for timing in timings[:2]:
            self.assertIsInstance(timing["started_at"], (int, float))
            self.assertIsInstance(timing["ended_at"], (int, float))
            self.assertGreaterEqual(timing["concurrency"], 1)
        for timing in timings[2:]:
            self.assertIsNone(timing["started_at"])
            self.assertIsInstance(timing["ended_at"], (int, float))
            self.assertEqual(timing["concurrency"], 0)

    def test_sigterm_stops_queued_launches_when_dev_stack_overrides_signal_handler(self):
        import concurrent.futures
        import io
        import json
        import signal
        import threading
        from contextlib import redirect_stdout

        scenario = SimpleNamespace(name="signal", turns=(), commands=(), place_query=None)
        launch_calls = []
        launch_entered = threading.Event()
        release_enter = threading.Event()
        batch_exited = threading.Event()
        handlers = {}
        real_as_completed = concurrent.futures.as_completed
        captured = {}
        original_score = runner.score_observations

        def capture_score(observations, *, required_runs):
            captured["observations"] = observations
            return original_score(observations, required_runs=required_runs)

        def fake_signal(signum, handler):
            if callable(handler):
                handlers[signum] = handler
            return signal.SIG_DFL

        test_case = self

        class Batch:
            def run(self, run_id):
                launch_calls.append(run_id)

                class Run:
                    def __enter__(self):
                        launch_entered.set()
                        if run_id.endswith("run-1"):
                            test_case.assertTrue(release_enter.wait(timeout=2))
                        return SimpleNamespace(run_id=run_id)

                    def __exit__(self, *_args):
                        return False

                return Run()

        @contextmanager
        def dev_stack(**_kwargs):
            # DevStack installs its own signal handler after the runner's handler.
            def dev_stack_handler(_signum, _frame):
                raise KeyboardInterrupt("received signal 15")

            handlers[signal.SIGTERM] = dev_stack_handler
            try:
                yield Batch()
            finally:
                batch_exited.set()
                release_enter.set()

        def observe(_scenario, stack):
            self.assertTrue(batch_exited.is_set())
            return {"run_id": stack.run_id, "turns": []}

        def interrupted_as_completed(futures):
            self.assertTrue(launch_entered.wait(timeout=2))
            handlers[signal.SIGTERM](signal.SIGTERM, None)
            yield from real_as_completed(futures)

        output = io.StringIO()
        with (
            patch.object(runner, "SCENARIOS", (scenario,)),
            patch.object(runner, "DevStack", side_effect=dev_stack),
            patch.object(runner, "observe_scenario", side_effect=observe),
            patch.object(runner, "score_observations", side_effect=capture_score),
            patch.object(runner.signal, "signal", side_effect=fake_signal),
            patch.object(runner.concurrent.futures, "as_completed", side_effect=interrupted_as_completed),
            redirect_stdout(output),
        ):
            runner._run_local_eval(["--live", "--runs", "4", "--concurrency", "2"])

        self.assertEqual(launch_calls, ["case-1-run-1"])
        runs = captured["observations"]["cases"][0]["runs"]
        self.assertEqual(runs[0]["run_id"], "case-1-run-1")
        self.assertTrue(all("aborted before launch" in run["failure"] for run in runs[1:]))

    def test_list_prints_all_scenarios_without_starting_dev_stack(self):
        output = []
        with patch.object(runner, "DevStack", create=True) as dev_stack, patch(
            "builtins.print", side_effect=lambda *args, **_kwargs: output.append(args[0])
        ):
            result = runner.main(["eval", "--list"])

        self.assertEqual(result, 0)
        self.assertEqual(output, [scenario.name for scenario in SCENARIOS])
        dev_stack.assert_not_called()

    def test_scenario_flag_is_repeatable_and_defaults_to_none(self):
        self.assertIsNone(runner._parse_local_eval_arguments(["--live"])["scenario"])
        self.assertEqual(
            runner._parse_local_eval_arguments(
                ["--live", "--scenario", "b", "--scenario", "a"]
            )["scenario"],
            ["b", "a"],
        )

    def _run_named_scenarios(self, flags):
        import io
        import json
        from contextlib import redirect_stdout

        scenarios = tuple(
            SimpleNamespace(name=name, turns=(), commands=(), place_query=None)
            for name in ("alpha", "bravo", "charlie")
        )
        observed = []
        run_ids = []

        def observe(scenario, stack):
            observed.append(scenario.name)
            run_ids.append(stack.run_id)
            return {"run_id": stack.run_id, "turns": []}

        class Batch:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def run(self, run_id):
                return _run_context(SimpleNamespace(base_url="http://127.0.0.1:8485", run_id=run_id))

        output = io.StringIO()
        with (
            patch.object(runner, "SCENARIOS", scenarios),
            patch.object(runner, "DevStack", return_value=Batch()),
            patch.object(runner, "observe_scenario", side_effect=observe),
            redirect_stdout(output),
        ):
            runner._run_local_eval(["--live", "--runs", "2", "--concurrency", "1", *flags])
        report = json.loads(output.getvalue())
        return observed, run_ids, report

    def test_repeated_scenario_filters_run_only_named_scenarios_in_registry_order(self):
        observed, run_ids, report = self._run_named_scenarios(
            ["--scenario", "charlie", "--scenario", "alpha", "--scenario", "charlie"]
        )

        self.assertEqual(sorted(observed), ["alpha", "alpha", "charlie", "charlie"])
        self.assertEqual(
            sorted(run_ids),
            ["case-1-run-1", "case-1-run-2", "case-2-run-1", "case-2-run-2"],
        )
        self.assertEqual([case["name"] for case in report["cases"]], ["alpha", "charlie"])
        self.assertEqual(
            [[item["run"] for item in case["run_timings"]] for case in report["cases"]],
            [[1, 2], [1, 2]],
        )

    def test_omitted_scenario_filter_runs_every_scenario(self):
        observed, _run_ids, report = self._run_named_scenarios([])

        self.assertEqual(
            sorted(observed),
            ["alpha", "alpha", "bravo", "bravo", "charlie", "charlie"],
        )
        self.assertEqual([case["name"] for case in report["cases"]], ["alpha", "bravo", "charlie"])

    def test_unknown_scenario_name_is_an_error_before_any_stack_starts(self):
        import io
        from contextlib import redirect_stderr

        for flags in (["--live"], ["--list"]):
            with self.subTest(flags=flags):
                stderr = io.StringIO()
                with (
                    patch.object(runner, "DevStack", create=True) as dev_stack,
                    patch.object(runner, "observe_scenario") as observe,
                    redirect_stderr(stderr),
                ):
                    result = runner._run_local_eval(
                        [*flags, "--scenario", "spanish-interpreter", "--scenario", "no-such-scenario"]
                    )

                self.assertEqual(result, 2)
                self.assertIn("unknown scenario: no-such-scenario (known: ", stderr.getvalue())
                dev_stack.assert_not_called()
                observe.assert_not_called()

    def test_list_with_known_scenario_names_still_prints_every_scenario(self):
        output = []
        with patch.object(runner, "DevStack", create=True) as dev_stack, patch(
            "builtins.print", side_effect=lambda *args, **_kwargs: output.append(args[0])
        ):
            result = runner.main(["eval", "--list", "--scenario", "spanish-interpreter"])

        self.assertEqual(result, 0)
        self.assertEqual(output, [scenario.name for scenario in SCENARIOS])
        dev_stack.assert_not_called()

    def test_live_eval_repeats_every_scenario_and_prints_strict_report(self):
        from contextlib import contextmanager
        import json

        lifecycle = []
        calls = []
        retained = tempfile.TemporaryDirectory()
        self.addCleanup(retained.cleanup)
        evidence = Path(retained.name)
        (evidence / "voice.log").write_text(PRECONNECT_CUT_ALIGNED)

        @contextmanager
        def dev_stack(**kwargs):
            lifecycle.append(("enter", kwargs["opt_in"]))
            try:
                yield _batch_for(SimpleNamespace(base_url="http://127.0.0.1:8485", retained_evidence_dir=evidence))
            finally:
                lifecycle.append(("exit",))

        def observe(scenario, _stack):
            calls.append(scenario.name)
            turns = []
            for index, expectation in enumerate(scenario.turns, 1):
                turns.append({
                    "kind": runner._turn_kind(scenario, index),
                    "speech_end": 10.0,
                    "speech_end_wall": 10.0,
                    "first_audio": 11.0,
                    "capture_started": 10.25,
                    "segments": [{"start": 0.75, "end": 1.0, "text": "Synthetic assistant response."}],
                    "command_received_at": 11.0 if runner._turn_kind(scenario, index) == "action" else None,
                    "answer_at": 11.0,
                    "overlap": False,
                    "expect_confirmation": "sms_confirmation" in runner.build_turn_questions(expectation),
                    "confirmation": 12.0 if "sms_confirmation" in runner.build_turn_questions(expectation) else None,
                    "expect_hangup": scenario.room_close_after == index,
                    "room_deleted": 13.0 if scenario.room_close_after == index else None,
                    "model_calls": [{
                        "id": f"synthetic-{index}",
                        "model": "claude-opus-5-6",
                        "service_tier": "standard",
                        "result_service_tier": "standard",
                        "speed": "standard",
                        "fast_mode_state": "off",
                    }],
                })
            observation = {"turns": turns}
            if scenario.name == "spanish-language-switch":
                observation["first_spanish_lookup_ms"] = 24.5
            if scenario.name == "spanish-interpreter":
                observation["phone_commands"] = []
            return observation

        output = []
        with patch.dict(os.environ, {"MENTAT_VOICE_MODEL": "claude-opus-5-6"}), patch.object(
            runner, "DevStack", side_effect=dev_stack, create=True
        ), patch.object(
            runner, "observe_scenario", side_effect=observe
        ), patch("builtins.print", side_effect=lambda *args, **_kwargs: output.append(args[0])):
            result = runner.main(["eval", "--live", "--runs", "2"])

        self.assertEqual(result, 0)
        self.assertEqual(
            sorted(calls),
            sorted(scenario.name for scenario in SCENARIOS for _ in range(2)),
        )
        self.assertEqual(lifecycle, [("enter", True), ("exit",)])
        report = json.loads(output[0])
        self.assertTrue(report["passed"])
        self.assertEqual(
            [turn["kind"] for turn in report["cases"][2]["turns"][:2]],
            ["search", "action"],
        )
        self.assertEqual(
            [turn["kind"] for turn in report["cases"][5]["turns"][:3]],
            ["search", "search", "search"],
        )
        self.assertTrue(all(case["run_count"] == 2 for case in report["cases"]))
        self.assertTrue(all(gate["run_count"] == 2 for case in report["cases"] for gate in case["gates"]))
        self.assertIn("latency_seconds", report["cases"][0]["turns"][0])
        self.assertIn("model_call_count", report["cases"][0]["turns"][0])
        self.assertEqual(report["cases"][0]["turns"][0]["latency_seconds"]["room_deleted"], 3.0)
        self.assertEqual(
            report["cases"][6]["first_spanish_lookup_ms"], [24.5, 24.5]
        )
        self.assertEqual(report["cases"][7]["phone_commands"], [[], []])

    def test_concurrent_identical_phone_receipts_keep_times_after_reverse_completion(self):
        import io
        import json
        import threading
        from contextlib import contextmanager, redirect_stdout

        scenario = SimpleNamespace(
            name="isolated-phone",
            turns=(TurnExpectation((QuestionSpec("action_ack", {"action": "timer", "expected": "five minutes"}),)),),
            commands=({"turn": 1, "kind": "timer", "seconds": 300},),
            place_query=None,
            room_close_after=None,
        )
        run_ids = []
        completed = []
        first_run_receipts = []
        first_receipt_pending = threading.Event()
        second_run_exited = threading.Event()
        second_finished_with_first_pending = []
        captured = {}
        original_score = runner.score_observations

        class Batch:
            @contextmanager
            def run(self, run_id):
                run_ids.append(run_id)
                try:
                    yield SimpleNamespace(run_id=run_id)
                finally:
                    completed.append(run_id)
                    if run_id.endswith("run-2"):
                        second_finished_with_first_pending.append(
                            first_receipt_pending.is_set() and not first_run_receipts
                        )
                        second_run_exited.set()

        @contextmanager
        def batch_context(**_kwargs):
            yield Batch()

        def observe(_scenario, stack):
            run_one = stack.run_id.endswith("run-1")
            if run_one:
                first_receipt_pending.set()
                self.assertTrue(second_run_exited.wait(timeout=2))
                base = 10.0
                receipt_at = 10.5
            else:
                base = 20.0
                receipt_at = 20.5
            if run_one:
                first_run_receipts.append(receipt_at)
            return {
                "turns": [{
                    "kind": "action",
                    "speech_end": base,
                    "speech_end_wall": base,
                    "first_audio": base + 0.5,
                    "capture_started": base + 0.1,
                    "segments": [{"start": 0.2, "end": 0.4, "text": "Timer set for five minutes."}],
                    "command_received_at": receipt_at,
                    "answer_at": base + 1.0,
                    "overlap": False,
                    "expect_confirmation": False,
                    "confirmation": None,
                    "expect_hangup": False,
                    "room_deleted": None,
                    "model_calls": [{
                        "id": stack.run_id,
                        "model": "gpt-6-sol",
                        "service_tier": None,
                        "result_service_tier": "standard",
                        "speed": "standard",
                        "fast_mode_state": "off",
                    }],
                }],
                "phone_commands": [{
                    "id": "same-command-id",
                    "kind": "timer",
                    "turn": 1,
                    "received_at": receipt_at,
                }],
            }

        def capture_score(observations, *, required_runs):
            captured["observations"] = observations
            captured["required_runs"] = required_runs
            return original_score(observations, required_runs=required_runs)

        output = io.StringIO()
        with (
            patch.object(runner, "SCENARIOS", (scenario,)),
            patch.object(runner, "DevStack", side_effect=batch_context),
            patch.object(runner, "observe_scenario", side_effect=observe),
            patch.object(runner, "score_observations", side_effect=capture_score),
            patch.object(runner, "_requested_voice_model", return_value="chatgpt/sol-fast"),
            redirect_stdout(output),
        ):
            result = runner._run_local_eval(["--live", "--runs", "2", "--concurrency", "2"])

        report = json.loads(output.getvalue())
        self.assertEqual(result, 0)
        self.assertEqual(set(run_ids), {"case-1-run-1", "case-1-run-2"})
        self.assertEqual(completed, ["case-1-run-2", "case-1-run-1"])
        self.assertEqual(second_finished_with_first_pending, [True])
        runs = captured["observations"]["cases"][0]["runs"]
        self.assertEqual(
            [[receipt["id"], receipt["received_at"]] for run in runs
             for receipt in run["phone_commands"]],
            [["same-command-id", 10.5], ["same-command-id", 20.5]],
        )
        self.assertEqual(captured["required_runs"], 2)
        self.assertTrue(report["passed"])

    def test_live_eval_retains_interpreter_phone_commands_and_fails_on_timer(self):
        from contextlib import contextmanager
        import json

        scenario = SimpleNamespace(
            name="spanish-interpreter",
            turns=tuple(
                TurnExpectation((QuestionSpec("interpreter_turn", {"turn": index}),))
                for index in range(1, 7)
            ),
            room_close_after=6,
            commands=(),
            place_query=None,
        )
        lifecycle = []
        run_commands = [
            [],
            [{"id": "fake-timer", "kind": "timer", "turn": 4}],
        ]
        observations = []

        @contextmanager
        def dev_stack(**kwargs):
            lifecycle.append(("enter", kwargs["opt_in"]))
            try:
                yield _batch_for(SimpleNamespace(base_url="http://127.0.0.1:8485"))
            finally:
                lifecycle.append(("exit",))

        def observe(_scenario, _stack):
            index = len(observations)
            observations.append(index)
            phone_commands = run_commands[index]
            product_failures = []
            return {
                "turns": [
                    {
                        "kind": "search",
                        "speech_end": float(turn * 10),
                        "speech_end_wall": float(turn * 10),
                        "first_audio": float(turn * 10 + 0.5),
                        "capture_started": float(turn * 10 + 0.1),
                        "segments": [{"start": 0.2, "end": 0.4, "text": "Synthetic reply."}],
                        "command_received_at": None,
                        "answer_at": float(turn * 10 + 1),
                        "overlap": False,
                        "expect_confirmation": False,
                        "confirmation": None,
                        "expect_hangup": turn == 6,
                        "room_deleted": float(turn * 10 + 2) if turn == 6 else None,
                        "model_calls": [],
                    }
                    for turn in range(1, 7)
                ],
                "phone_commands": phone_commands,
                "product_failures": product_failures,
            }

        output = []
        with patch.dict(os.environ, {"MENTAT_VOICE_MODEL": "claude-opus-5-6"}), patch.object(
            runner, "SCENARIOS", [scenario]
        ), patch.object(
            runner, "DevStack", side_effect=dev_stack, create=True
        ), patch.object(
            runner, "observe_scenario", side_effect=observe
        ), patch(
            "builtins.print", side_effect=lambda *args, **_kwargs: output.append(args[0])
        ):
            result = runner.main(["eval", "--live", "--runs", "2", "--concurrency", "1"])

        report = json.loads(output[0])
        self.assertEqual(result, 1)
        self.assertFalse(report["passed"])
        self.assertEqual(
            report["cases"][0]["phone_commands"],
            [[], [{"id": "fake-timer", "kind": "timer", "turn": 4}]],
        )
        self.assertTrue(any("fake phone command log is not empty" in failure for failure in report["failures"]))
        self.assertEqual(lifecycle, [("enter", True), ("exit",)])

    def test_live_eval_requires_opt_in_and_aborts_after_harness_failure(self):
        from contextlib import contextmanager
        import json

        calls = []
        lifecycle = []

        @contextmanager
        def dev_stack(**kwargs):
            lifecycle.append(("enter", kwargs["opt_in"]))
            try:
                yield _batch_for(SimpleNamespace(base_url="http://127.0.0.1:8485"))
            finally:
                lifecycle.append(("exit",))

        output = []
        with patch.object(runner, "DevStack", side_effect=AssertionError("stack started"), create=True), patch(
            "builtins.print", side_effect=lambda *args, **_kwargs: output.append(args[0])
        ):
            result = runner.main(["eval", "--runs", "1"])
        self.assertNotEqual(result, 0)
        self.assertEqual(output, ["eval requires --live; no DevStack was started"])

        def observe(scenario, _stack):
            calls.append(scenario.name)
            if scenario is SCENARIOS[0]:
                raise RuntimeError("deliberate scenario failure")
            return {"turns": [
                {
                    "kind": runner._turn_kind(scenario, index),
                    "speech_end": 10.0,
                    "speech_end_wall": 10.0,
                    "first_audio": 11.0,
                    "capture_started": 10.25,
                    "segments": [{"start": 0.75, "end": 1.0, "text": "Synthetic assistant response."}],
                    "command_received_at": 11.0 if runner._turn_kind(scenario, index) == "action" else None,
                    "answer_at": 11.0,
                    "overlap": False,
                    "expect_confirmation": "sms_confirmation" in runner.build_turn_questions(expectation),
                    "confirmation": 12.0 if "sms_confirmation" in runner.build_turn_questions(expectation) else None,
                    "expect_hangup": scenario.room_close_after == index,
                    "room_deleted": 13.0 if scenario.room_close_after == index else None,
                    "model_calls": [],
                }
                for index, expectation in enumerate(scenario.turns, 1)
            ]}

        output.clear()
        with patch.object(runner, "DevStack", side_effect=dev_stack, create=True), patch.object(
            runner, "observe_scenario", side_effect=observe
        ), patch("builtins.print", side_effect=lambda *args, **_kwargs: output.append(args[0])):
            result = runner.main(["eval", "--live", "--runs", "1", "--concurrency", "1"])
        self.assertEqual(result, 1)
        self.assertEqual(calls, [SCENARIOS[0].name])
        self.assertEqual(lifecycle, [("enter", True), ("exit",)])
        report = json.loads(output[0])
        self.assertFalse(report["passed"])
        self.assertTrue(any("deliberate scenario failure" in failure for failure in report["failures"]))
    def test_complete_product_failure_exits_nonzero_with_turn_metrics(self):
        import io
        import json
        from contextlib import contextmanager, redirect_stdout

        scenario = SCENARIOS[2]
        observations = {
            "turns": [
                {
                    "turn": 1,
                    "kind": "search",
                    "speech_end": 10.0,
                    "speech_end_wall": 10.0,
                    "first_audio": 11.0,
                    "capture_started": 10.25,
                    "segments": [{"start": 0.75, "end": 1.0, "text": "Synthetic search response."}],
                    "command_received_at": None,
                    "answer_at": 11.0,
                    "overlap": False,
                    "expect_confirmation": False,
                    "confirmation": None,
                    "expect_hangup": False,
                    "room_deleted": None,
                    "model_calls": [{
            "id": "m1", "model": "claude-opus-5", "service_tier": None,
            "speed": None, "result_service_tier": None, "fast_mode_state": None,
        }],
                },
                {
                    "turn": 2,
                    "kind": "action",
                    "speech_end": 20.0,
                    "speech_end_wall": 20.0,
                    "first_audio": 21.5,
                    "capture_started": 20.25,
                    "segments": [{"start": 1.0, "end": 1.2, "text": "Synthetic action response."}],
                    "command_received_at": 21.5,
                    "answer_at": 21.5,
                    "overlap": False,
                    "expect_confirmation": False,
                    "confirmation": None,
                    "expect_hangup": True,
                    "room_deleted": 23.0,
                    "model_calls": [{"id": "m2", "model": "claude-opus-5"}],
                },
            ],
            "phone_commands": [{"id": "navigate-1", "kind": "navigate", "turn": 2}],
            "room_closed_after": 2,
            "product_failures": [{
                "turn": 2,
                "message": "place-search-navigation: navigation selected an unexpected place name 'Wrong Park'",
            }],
        }

        @contextmanager
        def dev_stack(**_kwargs):
            yield _batch_for(SimpleNamespace(base_url="http://127.0.0.1:8485"))

        output = io.StringIO()
        with (
            patch.object(runner, "DevStack", side_effect=dev_stack),
            patch.object(runner, "SCENARIOS", (scenario,)),
            patch.object(runner, "observe_scenario", return_value=observations),
            redirect_stdout(output),
        ):
            result = runner._run_local_eval(["--live", "--runs", "1"])

        report = json.loads(output.getvalue())
        self.assertEqual(result, 1)
        self.assertFalse(report["passed"])
        self.assertEqual(len(report["cases"][0]["turns"]), 2)
        self.assertEqual(report["cases"][0]["turns"][1]["model_call_count"], 1)
        self.assertEqual(report["cases"][0]["turns"][1]["latency_seconds"]["first_audio"], 1.5)
        self.assertTrue(any("unexpected place name" in failure for failure in report["failures"]))

    def test_partial_case_is_scored_and_fails_eval_with_named_turn(self):
        import io
        import json
        from contextlib import contextmanager, redirect_stdout

        @contextmanager
        def dev_stack(**_kwargs):
            yield _batch_for(SimpleNamespace(base_url="http://127.0.0.1:8485"))

        def observe(scenario, _stack):
            turns = []
            for index, expectation in enumerate(scenario.turns, 1):
                turns.append({
                    "kind": runner._turn_kind(scenario, index),
                    "speech_end": 10.0,
                    "speech_end_wall": 10.0,
                    "first_audio": 11.0,
                    "capture_started": 10.25,
                    "segments": [{"start": 0.75, "end": 1.0, "text": "Synthetic assistant response."}],
                    "command_received_at": 11.0 if runner._turn_kind(scenario, index) == "action" else None,
                    "answer_at": 11.0,
                    "overlap": False,
                    "expect_confirmation": "sms_confirmation" in runner.build_turn_questions(expectation),
                    "confirmation": 12.0 if "sms_confirmation" in runner.build_turn_questions(expectation) else None,
                    "expect_hangup": scenario.room_close_after == index,
                    "room_deleted": 13.0 if scenario.room_close_after == index else None,
                    "model_calls": [{"model": "claude-opus-5"}],
                })
            if scenario is SCENARIOS[2]:
                return {
                    "turns": turns[:1],
                    "room_closed_after": 1,
                    "product_failures": [{
                        "turn": 1,
                        "message": "call ended after turn 1 with 1 follow-ups remaining",
                    }],
                }
            return {"turns": turns}

        output = io.StringIO()
        with (
            patch.object(runner, "DevStack", side_effect=dev_stack),
            patch.object(runner, "observe_scenario", side_effect=observe),
            redirect_stdout(output),
        ):
            result = runner.main(["eval", "--live", "--runs", "1"])

        report = json.loads(output.getvalue())
        self.assertEqual(result, 1)
        self.assertFalse(report["passed"])
        case_report = report["cases"][2]
        self.assertEqual(len(case_report["turns"]), 1)
        self.assertEqual(case_report["turns"][0]["model_call_count"], 1)
        self.assertEqual(case_report["turns"][0]["latency_seconds"]["first_audio"], 1.0)
        failures = " ".join(case_report["failures"])
        self.assertIn("place-search-navigation run 1 turn 1: product failure", failures)
        self.assertIn("call ended after turn 1 with 1 follow-ups remaining", failures)
        self.assertNotIn("capture failed", failures)

    def test_room_closing_before_followups_is_a_product_failure_with_completed_evidence(self):
        import json
        from subprocess import CompletedProcess

        from evals.report import score_observations

        scenario = SimpleNamespace(
            name="three-turn-call",
            caller_lines=("Set a timer.", "What time is it?", "Thanks."),
            turns=tuple(
                TurnExpectation((QuestionSpec("action_ack", {
                    "action": "timer", "expected": "five minutes"
                }),))
                for _index in range(3)
            ),
            commands=({"turn": 1, "kind": "timer", "seconds": 300},),
            room_close_after=3,
            place_query=None,
        )
        room = "early-close-three-turn"
        capture = {
            "turns": [{
                "turn": 1,
                "room": room,
                "line": scenario.caller_lines[0],
                "transcript": "Timer set for five minutes.",
                "speech_started_at": 100.0,
                "speech_end": 101.0,
                "speech_end_wall": 1_700_000_001.0,
                "first_audio": 102.0,
                "capture_started": 101.5,
                "overlap": False,
                "segments": [{"start": 0.2, "end": 0.6, "text": "Timer set for five minutes."}],
                "room_deleted": None,
            }],
            "failure": {
                "turn": 2,
                "message": "room was deleted before all scripted lines were captured",
            },
        }
        phone_log = "".join(json.dumps(entry) + "\n" for entry in (
            {"event": "command", "received_at": 1_700_000_001.5, "command": {
                "id": "timer-command", "kind": "timer", "seconds": 300,
            }},
            {"event": "result", "result": {"id": "timer-command", "status": "ok"}},
        ))
        record = "".join(json.dumps(message) + "\n" for message in (
            {"type": "stream_event", "event": {"type": "message_start", "message": {"id": "m1", "model": "claude-opus-5"}}},
            {"type": "assistant", "message": {"content": [{
                "type": "tool_use", "id": "tool1", "name": "mcp__mentat__set_timer",
                "input": {"seconds": 300},
            }]}},
            {"type": "result", "session_id": "voice-" + room},
        ))
        delegation_markers = json.dumps({"room": room, "id": "d1", "created_at": 100.5}) + "\n"
        grant = {"token": "header.payload.signature", "room": room, "url": "wss://livekit.invalid"}

        class Stack:
            base_url = "http://127.0.0.1:8485"

            def start_worker(self, _room):
                pass

            def run_voice(self, _command, **_kwargs):
                return CompletedProcess([], 0, json.dumps(capture), "")

            def run_remote(self, command):
                outputs = {
                    "voice/evals/phone.jsonl": phone_log,
                    "voice/evals/delegations.jsonl": delegation_markers,
                    f"records/voice-{room}.jsonl": record,
                }
                return CompletedProcess(command, 0, outputs[command[-1]], "")

        with patch.object(runner, "_voice_token", return_value=grant):
            observation = runner.observe_scenario(
                scenario, Stack(), judge=scripted_yes_judge()
            )

        self.assertEqual(len(observation["turns"]), 1)
        self.assertEqual(observation["turns"][0]["model_calls"], [{
            "id": "m1", "model": "claude-opus-5", "service_tier": None,
            "speed": None, "result_service_tier": None,
        }])
        self.assertEqual(observation["phone_commands"][0]["turn"], 1)
        self.assertEqual(observation["room_closed_after"], 1)
        self.assertNotIn("failure", observation)
        self.assertTrue(any(
            failure["turn"] == 1
            and "call ended after turn 1 with 2 follow-ups remaining" in failure["message"]
            for failure in observation["product_failures"]
        ))

        report = score_observations(
            {"cases": [{"name": scenario.name, "runs": [observation]}]},
            required_runs=1,
        )
        self.assertFalse(report["passed"])
        failures = " ".join(report["failures"])
        self.assertIn("product failure", failures)
        self.assertIn("call ended after turn 1 with 2 follow-ups remaining", failures)
        self.assertNotIn("capture failed", failures)
        self.assertEqual(report["cases"][0]["turns"][0]["latency_seconds"]["first_audio"], 1.0)
        self.assertEqual(report["cases"][0]["turns"][0]["model_call_count"], 1)


    def test_cancelled_delegation_pairs_with_skipped_execution_error_result(self):
        messages = []
        for message_id in ("msg-1", "msg-2"):
            messages.extend([
                {
                    "type": "stream_event",
                    "event": {
                        "type": "message_start",
                        "message": {"id": message_id, "model": "claude-opus-5"},
                    },
                },
                {"type": "result"},
            ])
        messages.extend([
            {
                "type": "result",
                "subtype": "error_during_execution",
                "is_error": True,
                "result": "Synthetic cancelled delegation.",
            },
            {
                "type": "stream_event",
                "event": {
                    "type": "message_start",
                    "message": {"id": "msg-4", "model": "claude-opus-5"},
                },
            },
            {"type": "result"},
        ])
        recorded_turns = runner._recorded_turns(messages)
        traces = [
            {"turn": index, "speech_started_at": float(100 + 2 * (index - 1))}
            for index in range(1, 5)
        ]
        markers = "".join(
            json.dumps({
                "room": "room-a",
                "id": f"d{index}",
                "created_at": float(100 + 2 * (index - 1)) + 0.5,
            }) + "\n"
            for index in range(1, 5)
        )

        runner._attribute_model_calls(traces, markers, "room-a", recorded_turns)

        self.assertEqual(
            [[call["id"] for call in trace["model_calls"]] for trace in traces],
            [["msg-1"], ["msg-2"], [], ["msg-4"]],
        )
        with self.assertRaisesRegex(RuntimeError, "delegation and SDK result counts differ"):
            runner._attribute_model_calls(
                traces,
                markers + json.dumps({
                    "room": "room-a", "id": "d5", "created_at": 108.5,
                }) + "\n",
                "room-a",
                recorded_turns,
            )

    def test_recorded_turns_skip_aborted_call_free_result_and_keep_completed_turns(self):
        messages = [
            {
                "type": "result",
                "subtype": "error_during_execution",
                "is_error": True,
                "result": "Synthetic aborted turn.",
            },
        ]
        for index in range(1, 4):
            messages.extend([
                {
                    "type": "stream_event",
                    "event": {
                        "type": "message_start",
                        "message": {
                            "id": f"msg-{index}",
                            "model": "claude-opus-5-6",
                            "usage": {"service_tier": "standard"},
                        },
                    },
                },
                {
                    "type": "result",
                    "usage": {"speed": "standard", "service_tier": "standard"},
                },
            ])

        recorded = runner._recorded_turns(messages)

        self.assertEqual(
            [turn["model_calls"][0]["id"] for turn in recorded],
            ["msg-1", "msg-2", "msg-3"],
        )

    def test_recorded_turns_still_reject_successful_result_without_model_start(self):
        with self.assertRaisesRegex(RuntimeError, "no message_start model-call evidence"):
            runner._recorded_turns([{"type": "result", "usage": {"service_tier": "standard"}}])
        with self.assertRaisesRegex(RuntimeError, "no message_start model-call evidence"):
            runner._recorded_turns([{
                "type": "result",
                "subtype": "error_during_execution",
                "is_error": False,
            }])

    def test_recorded_turns_reject_trailing_call_free_execution_error(self):
        with self.assertRaisesRegex(RuntimeError, "no message_start model-call evidence"):
            runner._recorded_turns([{
                "type": "result",
                "subtype": "error_during_execution",
                "is_error": True,
            }])

    def test_recorded_turns_capture_model_and_standard_speed_service_evidence(self):
        messages = [
            {
                "type": "stream_event",
                "event": {
                    "type": "message_start",
                    "message": {
                        "id": "msg-proof",
                        "model": "claude-opus-5",
                        "usage": {"service_tier": "standard"},
                    },
                },
            },
            {
                "type": "result",
                "usage": {"speed": "standard", "service_tier": "standard"},
                "fast_mode_state": "off",
            },
        ]

        recorded = runner._recorded_turns(messages)

        self.assertEqual(recorded[0]["model_calls"], [{
            "id": "msg-proof",
            "model": "claude-opus-5",
            "service_tier": "standard",
            "speed": "standard",
            "result_service_tier": "standard",
            "fast_mode_state": "off",
        }])

    def test_recorded_sonnet_call_does_not_invent_fast_mode_evidence(self):
        messages = [
            {
                "type": "stream_event",
                "event": {
                    "type": "message_start",
                    "message": {
                        "id": "msg-sonnet",
                        "model": "claude-sonnet-5-5",
                        "usage": {"service_tier": "standard"},
                    },
                },
            },
            {
                "type": "result",
                "usage": {"service_tier": "standard", "speed": "standard"},
            },
        ]

        call = runner._recorded_turns(messages)[0]["model_calls"][0]
        provenance = runner._model_call_provenance(call, "claude-sonnet-5-5")

        self.assertNotIn("fast_mode_state", call)
        self.assertEqual(provenance["failures"], [])

    def test_sol_recorded_shape_proves_service_from_result_usage(self):
        messages = [
            {
                "type": "stream_event",
                "event": {
                    "type": "message_start",
                    "message": {
                        "id": "msg-sol",
                        "model": "gpt-6-sol",
                        "usage": {"input_tokens": 32},
                    },
                },
            },
            {
                "type": "result",
                "usage": {"service_tier": "standard", "speed": "standard"},
                "fast_mode_state": "off",
            },
        ]

        call = runner._recorded_turns(messages)[0]["model_calls"][0]
        provenance = runner._model_call_provenance(call, "chatgpt/sol-fast")

        self.assertIsNone(call["service_tier"])
        self.assertEqual(call["result_service_tier"], "standard")
        self.assertEqual(provenance["failures"], [])

    def test_printed_report_includes_per_request_provenance_and_fails_unproven_usage(self):
        import io
        import json
        from contextlib import redirect_stdout

        class Stack:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def run(self, _run_id):
                return _run_context(self)

        scenario = SimpleNamespace(name="synthetic-provenance")
        base_turn = {
            "kind": "search",
            "speech_end": 10.0,
            "speech_end_wall": 10.0,
            "first_audio": 11.0,
            "answer_at": 11.0,
            "command_received_at": None,
            "capture_started": 10.25,
            "segments": [{"start": 0.75, "end": 1.0, "text": "Synthetic provenance response."}],
            "overlap": False,
            "expect_confirmation": False,
            "confirmation": None,
            "expect_hangup": False,
            "room_deleted": None,
        }
        observations = (
            ({
                "id": "msg-ok",
                "model": "claude-opus-5-6",
                "service_tier": "standard",
                "result_service_tier": "standard",
                "speed": "standard",
                "fast_mode_state": "off",
            }, True),
            ({
                "id": "msg-unproven",
                "model": "claude-opus-5-6",
                "service_tier": "standard",
                "result_service_tier": "standard",
                "fast_mode_state": "off",
            }, False),
            ({
                "id": "msg-no-model",
                "model": None,
                "service_tier": "standard",
                "result_service_tier": "standard",
                "speed": "standard",
                "fast_mode_state": "off",
            }, False),
        )
        for call, expected_pass in observations:
            with self.subTest(call=call):
                output = io.StringIO()
                with (
                    patch.dict(os.environ, {"MENTAT_VOICE_MODEL": "claude-opus-5-6"}),
                    patch.object(runner, "SCENARIOS", [scenario]),
                    patch.object(runner, "DevStack", return_value=Stack()),
                    patch.object(runner, "observe_scenario", return_value={
                        "turns": [{**base_turn, "model_calls": [call]}],
                        "unattributed_model_calls": [{"turn": 2, **call}],
                    }),
                    redirect_stdout(output),
                ):
                    result = runner.main(["eval", "--live", "--runs", "1"])

                report = json.loads(output.getvalue())
                self.assertEqual(report["requested_model"], "claude-opus-5-6")
                self.assertEqual(report["passed"], expected_pass)
                self.assertEqual(result, 0 if expected_pass else 1)
                provenance = report["cases"][0]["turns"][0]["model_provenance"]
                self.assertEqual(provenance["requested_model"], "claude-opus-5-6")
                self.assertEqual(provenance["model_calls"][0]["observed_model"], call.get("model"))
                self.assertEqual(provenance["model_calls"][0]["speed"], call.get("speed"))
                if call.get("model") is None:
                    self.assertIn("observed model is unproven", " ".join(report["failures"]))
                self.assertEqual(provenance["model_calls"][0]["service_tier"], "standard")
                self.assertEqual(provenance["verified"], expected_pass)
                extra = report["cases"][0]["unattributed_model_calls"][0]["model_calls"][0]
                self.assertEqual(extra["turn"], 2)
                self.assertEqual(extra["observed_model"], call.get("model"))

    def test_model_provenance_report_fails_mismatched_or_unproven_requests(self):
        requested = "claude-opus-5-6"
        previous = runner._model_call_provenance({
            "id": "msg-previous", "model": "claude-opus-5-5",
            "service_tier": "standard", "result_service_tier": "standard",
            "speed": "standard", "fast_mode_state": "off",
        }, requested)
        self.assertIn("observed claude-opus-5-5", " ".join(previous["failures"]))
        wrong_model = runner._model_call_provenance({
            "id": "msg-wrong",
            "model": "claude-sonnet-5",
            "service_tier": "standard",
            "speed": "standard",
            "result_service_tier": "standard",
            "fast_mode_state": "off",
        }, requested)
        unproven_speed = runner._model_call_provenance({
            "id": "msg-unknown",
            "model": "claude-opus-5-6",
            "service_tier": "standard",
            "result_service_tier": "standard",
            "fast_mode_state": "off",
        }, requested)
        fast_mode = runner._model_call_provenance({
            "id": "msg-fast",
            "model": "claude-opus-5-6",
            "service_tier": "standard",
            "speed": "fast",
            "result_service_tier": "standard",
            "fast_mode_state": "on",
        }, requested)
        priority_tier = runner._model_call_provenance({
            "id": "msg-priority",
            "model": "claude-opus-5-6",
            "service_tier": "priority",
            "speed": "standard",
            "result_service_tier": "priority",
            "fast_mode_state": "off",
        }, requested)

        self.assertIn("observed claude-sonnet-5", " ".join(wrong_model["failures"]))
        self.assertIn("speed", " ".join(unproven_speed["failures"]))
        self.assertIn("standard", " ".join(fast_mode["failures"]))
        self.assertIn("service tier", " ".join(priority_tier["failures"]))
        dated_alias = runner._model_call_provenance({
            "id": "msg-snapshot",
            "model": "claude-opus-5-6-20260901",
            "service_tier": "standard",
            "speed": "standard",
            "result_service_tier": "standard",
            "fast_mode_state": "off",
        }, requested)
        self.assertEqual(dated_alias["failures"], [])


    def test_requested_model_comes_from_a_safe_configured_arm(self):
        for model in ("chatgpt/sol-fast", "claude-opus-5-6", "claude-sonnet-5-5"):
            with self.subTest(model=model), patch.dict(os.environ, {"MENTAT_VOICE_MODEL": model}):
                self.assertEqual(runner._requested_voice_model(), model)
        for model in ("claude-opus-5", "claude-sonnet-5"):
            with self.subTest(model=model), patch.dict(os.environ, {"MENTAT_VOICE_MODEL": model}):
                with self.assertRaisesRegex(RuntimeError, "unsupported requested voice model"):
                    runner._requested_voice_model()

    def test_sonnet_model_provenance_requires_observed_model_and_standard_tier_and_speed(self):
        requested = "claude-sonnet-5-5"
        exact = runner._model_call_provenance({
            "id": "msg-sonnet",
            "model": requested,
            "service_tier": "standard",
            "result_service_tier": "standard",
            "speed": "standard",
            "fast_mode_state": "off",
        }, requested)
        dated_alias = runner._model_call_provenance({
            "id": "msg-sonnet-snapshot",
            "model": "claude-sonnet-5-5-20260915",
            "service_tier": "standard",
            "result_service_tier": "standard",
            "speed": "standard",
        }, requested)
        mismatch = runner._model_call_provenance({
            "id": "msg-other-model",
            "model": "claude-sonnet-5",
            "service_tier": "standard",
            "result_service_tier": "standard",
            "speed": "standard",
        }, requested)
        missing_speed = runner._model_call_provenance({
            "id": "msg-no-speed",
            "model": requested,
            "service_tier": "standard",
            "result_service_tier": "standard",
        }, requested)
        missing_tier = runner._model_call_provenance({
            "id": "msg-no-tier",
            "model": requested,
            "service_tier": "standard",
            "speed": "standard",
        }, requested)
        missing_start_tier = runner._model_call_provenance({
            "id": "msg-no-start-tier",
            "model": requested,
            "result_service_tier": "standard",
            "speed": "standard",
        }, requested)
        fast_mode_on = runner._model_call_provenance({
            "id": "msg-fast-mode",
            "model": requested,
            "service_tier": "standard",
            "result_service_tier": "standard",
            "speed": "standard",
            "fast_mode_state": "on",
        }, requested)

        self.assertEqual(exact["failures"], [])
        self.assertEqual(dated_alias["failures"], [])
        self.assertIn("observed claude-sonnet-5", " ".join(mismatch["failures"]))
        self.assertIn("speed", " ".join(missing_speed["failures"]))
        self.assertIn("service tier", " ".join(missing_tier["failures"]))
        self.assertIn("service tier", " ".join(missing_start_tier["failures"]))
        self.assertIn("fast mode", " ".join(fast_mode_on["failures"]))

    def test_partial_capture_keeps_post_failure_backend_request_provenance(self):
        traces = [{
            "turn": 1,
            "speech_started_at": 100.0,
            "speech_end": 101.0,
        }]
        recorded_turns = [
            {"model_calls": [{"id": "msg-1", "model": "gpt-6-sol"}], "phone_tools": []},
            {"model_calls": [{"id": "msg-2", "model": "gpt-6-sol"}], "phone_tools": []},
        ]
        post_failure_calls = []

        runner._attribute_model_calls(
            traces,
            '{"room":"room-a","id":"d1","created_at":100.5}\n'
            '{"room":"room-a","id":"d2","created_at":101.5}\n',
            "room-a",
            recorded_turns,
            partial_capture=True,
            failure_started_at=101.0,
            failure_turn=2,
            unattributed_model_calls=post_failure_calls,
        )

        self.assertEqual(
            post_failure_calls,
            [{"turn": 2, "id": "msg-2", "model": "gpt-6-sol"}],
        )

    def test_sol_service_tier_uses_result_usage_while_opus_requires_start_proof(self):
        sol = runner._model_call_provenance({
            "id": "msg-sol",
            "model": "gpt-6-sol",
            "service_tier": None,
            "result_service_tier": "standard",
            "speed": "standard",
            "fast_mode_state": "off",
        }, "chatgpt/sol-fast")
        opus_without_start_tier = runner._model_call_provenance({
            "id": "msg-opus",
            "model": "claude-opus-5-6-20260901",
            "service_tier": None,
            "result_service_tier": "standard",
            "speed": "standard",
            "fast_mode_state": "off",
        }, "claude-opus-5-6")

        self.assertEqual(sol["failures"], [])
        self.assertIn("service tier", " ".join(opus_without_start_tier["failures"]))


if __name__ == "__main__":
    unittest.main()
