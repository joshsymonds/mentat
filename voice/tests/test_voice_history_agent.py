"""Exercise the phone job's real event handlers and synthesis node without I/O."""

import asyncio
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    import livekit.agents
except ModuleNotFoundError as exc:
    if exc.name not in {"livekit", "livekit.agents"}:
        raise
    raise unittest.SkipTest("Run in the pinned LiveKit voice environment") from exc

import agent as worker

ROOM = "android-01234567-89ab-4cde-8fab-0123456789ab"
SESSION = "voice-" + ROOM
CHAT = SimpleNamespace(items=[
    SimpleNamespace(type="message", role="user", text_content="PRIVATE history"),
])


class Handle:
    def __init__(self, play):
        self.interrupted = False
        self.task = asyncio.create_task(play)

    def add_done_callback(self, callback):
        self.task.add_done_callback(lambda _: callback(self))

    def interrupt(self):
        if not self.task.done():
            self.interrupted = True
            self.task.cancel()

    def exception(self):
        return None if self.task.cancelled() else self.task.exception()

    async def wait_for_playout(self):
        await asyncio.wait([self.task])


class Session:
    def __init__(self):
        self.handlers = {}
        self.output = object()
        self.current_speech = None
        self.spoken = []
        self.started = asyncio.Event()
        self.pause = False
        self.fail = False

    def on(self, name, callback=None):
        def register(fn):
            self.handlers.setdefault(name, []).append(fn)
            return fn
        return register(callback) if callback else register

    def emit(self, name, **fields):
        for fn in self.handlers[name]:
            fn(SimpleNamespace(**fields))

    async def start(self, *, agent, record=True):
        self.agent = agent

    def say(self, source, *, allow_interruptions):
        assert allow_interruptions

        async def filtered():
            if isinstance(source, str):
                yield source
            else:
                async for chunk in source:
                    yield chunk.replace("**", "")

        async def play():
            async for _ in self.agent.tts_node(filtered(), None):
                pass

        self.current_speech = Handle(play())
        return self.current_speech


async def synthesize(agent, text, settings):
    session = agent.session
    async for chunk in text:
        session.spoken.append(chunk)
        session.started.set()
        if session.pause:
            await asyncio.Event().wait()
        if session.fail:
            raise RuntimeError("PRIVATE provider payload")
        yield b"PRIVATE audio"


def backend(*chunks):
    async def stream(question, turn_id, chat):
        for chunk in chunks:
            yield chunk
    return stream


class PhoneHistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "MENTAT_HISTORY_SOCKET": "fake",
            "ELEVENLABS_API_KEY": "PRIVATE key",
            "MENTAT_VOICE_TTS_VOICE": "PRIVATE voice",
        }, clear=True))
        self.enterContext(patch.object(sys, "argv", ["agent.py", "start"]))
        self.history = self.enterContext(patch.object(worker, "history", autospec=True))
        self.enterContext(patch.object(worker.Agent, "tts_node", synthesize))
        self.resolve = self.enterContext(patch.object(worker, "resolve_worker_call"))
        self.enterContext(patch.object(worker, "get_job_context"))
        self.enterContext(patch.object(worker, "load_persona", return_value=("PRIVATE prompt", "PRIVATE card")))
        self.private = worker.PrivateContext(about="PRIVATE context", keyterms=("PRIVATE bias",))
        self.enterContext(patch.object(worker, "load_private_context", return_value=self.private))
        for name in ("build_stt", "TurnDetector", "VoiceResolver", "ScribeCommitController"):
            self.enterContext(patch.object(worker, name))
        worker.ScribeCommitController.return_value.aclose = AsyncMock()
        self.enterContext(patch.object(worker.elevenlabs, "TTS"))
        self.enterContext(patch.object(worker.tts, "StreamAdapter"))
        for name in ("PreConnectRoomIO", "BackgroundAudioPlayer", "enable_early_captions"):
            resource = self.enterContext(patch.object(worker, name)).return_value
            resource.start = AsyncMock()
            resource.aclose = AsyncMock()
        self.post = Mock(side_effect=worker.aiohttp.ClientError("PRIVATE error"))
        client = self.enterContext(patch.object(worker.aiohttp, "ClientSession"))
        client.return_value.__aenter__.return_value = SimpleNamespace(post=self.post)

    async def start(self, owner="josh", wake=False):
        self.session = Session()
        self.enterContext(patch.object(worker.FrontAgent, "session", self.session))
        self.enterContext(patch.object(worker, "AgentSession", return_value=self.session))
        if owner is None:
            os.environ.pop("MENTAT_WORKER_KEY_FILE", None)
        else:
            os.environ["MENTAT_WORKER_KEY_FILE"] = "unused"
            self.resolve.return_value = worker.WorkerCall(
                ROOM, worker.DEFAULT_MENTAT_URL, "PRIVATE worker", owner, wake,
            )
        room = SimpleNamespace(name=ROOM)
        self.shutdown = []
        ctx = SimpleNamespace(
            proc=SimpleNamespace(userdata={"vad": object(), "private": self.private}),
            job=SimpleNamespace(room=room), room=room, connect=AsyncMock(),
            wait_for_participant=AsyncMock(return_value=SimpleNamespace(
                attributes={"mentat.owner": "josh", "PRIVATE metadata": "spoof"},
            )),
            add_shutdown_callback=self.shutdown.append, delete_room=AsyncMock(),
        )
        await worker.entrypoint(ctx)
        return self.session.agent

    async def close(self, error=None):
        self.session.emit("close", reason="PRIVATE reason", error=error)
        for callback in self.shutdown:
            await callback()
        self.assertNotIn("PRIVATE", repr(self.history.call_args_list))
        for call in self.history.call_args_list:
            self.assertEqual(call.args[0], SESSION)

    def events(self, event):
        return [c.kwargs for c in self.history.call_args_list if c.args[1] == event]

    async def test_manual_exact_transcripts_timeout_late_final_and_backend_failure(self):
        agent = await self.start()
        self.session.emit("user_input_transcribed", transcript="  Qué… ", is_final=False,
                          language="es", speaker_id="PRIVATE speaker")
        self.session.emit("user_transcription_timeout", speech_duration=4.2)
        await self.session.current_speech.wait_for_playout()
        self.session.emit("user_input_transcribed", transcript=" ¿Qué?\n", is_final=True,
                          language="PRIVATE provider", item_id="PRIVATE item")
        await agent.on_user_turn_completed(CHAT, SimpleNamespace(text_content="  ¿Qué? "))
        await agent._turn_task
        await self.close()
        self.assertEqual([c.args[1] for c in self.history.call_args_list], [
            "session.open", "stt.partial", "stt.timeout", "tts.input", "tts.done",
            "stt.final", "stt.commit", "turn.input", "turn.error", "tts.input",
            "tts.done", "session.close",
        ])
        self.assertEqual(self.events("stt.partial")[0]["text"], "  Qué… ")
        self.assertEqual(self.events("stt.partial")[0]["language"], "es")
        self.assertEqual(self.events("stt.final")[0]["text"], " ¿Qué?\n")
        self.assertEqual(self.events("stt.commit")[0]["text"], "  ¿Qué? ")
        for name in ("stt.partial", "stt.final", "stt.timeout", "stt.commit"):
            self.assertEqual(self.events(name)[0]["model"], worker.phone().speech.stt_model)
            self.assertFalse(self.events(name)[0].get("turn"))
        turn = self.events("turn.input")[0]
        self.assertEqual(turn["text"], "¿Qué?")
        self.assertRegex(turn["turn"], r"^[0-9a-f]{32}$")
        self.assertEqual(self.events("turn.error"), [{"turn": turn["turn"], "outcome": "backend"}])
        self.assertIn("PRIVATE history", self.post.call_args.kwargs["json"]["text"])
        self.assertEqual([(e["turn"], e["text"]) for e in self.events("tts.input")], [
            ("", worker.STT_STALL_REPLY), (turn["turn"], worker.CONSULT_FAILED),
        ])

    async def test_wake_continuation_cancels_original_and_tracks_filtered_segments(self):
        agent = await self.start(wake=True)
        agent._voice_mode = "interpreter"
        agent._voice_language = "es"
        requests = []
        started = asyncio.Event()

        async def stream(question, turn_id, chat):
            requests.append((question, turn_id))
            if len(requests) == 1:
                started.set()
                await asyncio.Event().wait()
            yield "[[es]]**Buenos** "
            yield "días."
            yield None
            yield "[[en]]Good morning."

        agent._backend_text = stream
        await agent.on_user_turn_completed(CHAT, SimpleNamespace(text_content="Please"))
        await asyncio.wait_for(started.wait(), 1)
        await agent.on_user_turn_completed(CHAT, SimpleNamespace(text_content="translate"))
        await agent._turn_task
        await self.close()
        self.assertEqual([e["text"] for e in self.events("stt.commit")], ["Please", "translate"])
        self.assertEqual([(e["text"], e["turn"]) for e in self.events("turn.input")], requests)
        self.assertEqual(requests[1][0], "Please translate")
        self.assertNotEqual(requests[0][1], requests[1][1])
        self.assertEqual(self.events("turn.cancel")[0]["turn"], requests[0][1])
        self.assertEqual([e["text"] for e in self.events("tts.input")], ["Buenos días.", "Good morning."])
        for name in ("tts.input", "tts.done"):
            self.assertEqual([(e["index"], e["language"]) for e in self.events(name)], [(0, "es"), (1, "en")])
            for event in self.events(name):
                self.assertEqual(event["model"], worker.phone().speech.tts_model)
                self.assertEqual(event["turn"], requests[1][1])

    async def test_interruption_flushes_only_the_consumed_prefix(self):
        agent = await self.start()
        self.session.pause = True
        agent._backend_text = backend("Actually sent.", "PRIVATE unread")
        turn = asyncio.create_task(agent._speak_turn("ask", CHAT))
        await asyncio.wait_for(self.session.started.wait(), 1)
        self.session.current_speech.interrupt()
        await asyncio.wait_for(turn, 1)
        await self.close()
        self.assertEqual(self.events("tts.input")[0]["text"], "Actually sent.")
        self.assertEqual(self.events("tts.interrupted")[0]["turn"], self.events("turn.cancel")[0]["turn"])
        self.assertFalse(self.events("tts.done"))

    async def test_bounded_capture_preserves_synthesis_input_and_reports_failure(self):
        agent = await self.start()
        self.session.fail = True
        text = "ñ" * worker.HISTORY_SEGMENT_CHARS + "PRIVATE overflow"
        agent._backend_text = backend(text)
        await agent._run_turn("ask", CHAT)
        await self.close()
        self.assertEqual(self.session.spoken, [text])
        self.assertEqual(self.events("tts.input")[0]["text"], "ñ" * worker.HISTORY_SEGMENT_CHARS)
        self.assertEqual(self.events("tts.input")[0]["outcome"], "truncated")
        self.assertEqual(self.events("tts.error")[0]["turn"], self.events("turn.error")[0]["turn"])
        self.assertFalse(self.events("tts.done"))

    async def test_ignored_input_and_synchronous_playback_failure_have_safe_statuses(self):
        agent = await self.start()
        await agent.on_user_turn_completed(CHAT, SimpleNamespace(text_content=" "))
        self.assertIsNone(agent._turn_task)
        self.assertEqual(self.events("stt.ignored")[0]["outcome"], "empty")
        self.assertFalse(self.events("stt.commit"))
        self.session.say = Mock(side_effect=RuntimeError("PRIVATE provider error"))
        agent._backend_text = backend("PRIVATE never synthesized")
        await agent._run_turn("ask", CHAT)
        await self.close(error=RuntimeError("PRIVATE failure"))
        self.assertFalse(self.events("tts.input"))
        self.assertEqual(self.events("tts.error")[0]["turn"], self.events("turn.error")[0]["turn"])
        self.assertEqual(self.events("session.close"), [{"outcome": "failed"}])

    async def test_no_history_for_other_owner_legacy_or_disabled_worker(self):
        for owner, wake in (("justin", False), ("justin", True), (None, False), ("josh", False)):
            with self.subTest(owner=owner, wake=wake):
                if owner == "josh":
                    del os.environ["MENTAT_HISTORY_SOCKET"]
                agent = await self.start(owner, wake)
                self.session.emit("user_input_transcribed", transcript="other", is_final=True)
                agent._backend_text = backend("reply")
                await agent.on_user_turn_completed(CHAT, SimpleNamespace(text_content="question"))
                await agent._turn_task
                await self.close()
                self.assertEqual(self.session.spoken, ["reply"])
                self.history.assert_not_called()


class UsageTest(unittest.TestCase):
    def test_usage_is_numeric_only_and_session_scoped(self):
        session = Session()
        worker.log_turn_metrics(session, SimpleNamespace(
            session=SESSION, stt_model="scribe", tts_model="flash"))
        emit = session.handlers["metrics_collected"][0]
        with patch.object(worker, "history") as record:
            emit(SimpleNamespace(type="vad_metrics"))
            record.assert_not_called()
            emit(SimpleNamespace(type="stt_metrics", audio_duration=2.4, label="private"))
            record.assert_called_once_with(SESSION, "stt.usage", model="scribe",
                                           metrics={"stt_audio_seconds": 2.4})
            emit(SimpleNamespace(metrics=SimpleNamespace(
                type="tts_metrics", characters_count=44, cancelled=True, request_id="private")))
            record.assert_called_with(SESSION, "tts.usage", model="flash",
                                      metrics={"tts_characters": 44, "cancelled": True})
