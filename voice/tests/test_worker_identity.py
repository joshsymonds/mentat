"""Authenticated phone jobs with simulated media, providers and loopback HTTP."""
import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
import tempfile
import unittest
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
from agent import (
    CONSULT_FAILED, DEFAULT_MENTAT_URL, FrontAgent, PrivateContext, aiohttp,
    consult_envelope, elevenlabs, entrypoint, logger, owner_instructions,
    prewarm, silero, tts,
)
from request import Place

ROOM = "android-01234567-89ab-4cde-8fab-0123456789ab"
ORIGIN = "https://127.0.0.1:8484"
KEY = "abcdef01" * 8
TURN = b'{"kind":"text_delta","text":"Test reply."}\n{"kind":"done"}\n'

class DaemonResponse:
    def __init__(self, body, status=200, content_type="application/json"):
        self.status = status
        self.content_type = content_type
        self.body = body
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        pass

    async def iter_chunked(self, size):
        size = min(size, 17)
        for offset in range(0, len(self.body), size):
            yield self.body[offset:offset + size]

    def iter_any(self):
        return self.iter_chunked(17)

class WorkerIdentityTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the real phone job and backend requests with simulated I/O."""

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.key = root / "worker"
        self.key.write_bytes((KEY + "\n").encode())
        self.enterContext(patch.dict(os.environ, {
            "MENTAT_URL": ORIGIN + "/",
            "MENTAT_WORKER_KEY_FILE": str(self.key),
            "MENTAT_VOICE_PRIVATE": str(root / "private"),
            "MENTAT_VOICE_INPUT_RECORD_DIR": str(root),
            "MENTAT_EVAL_DELEGATION_LOG": str(root / "turns"),
            "MENTAT_EVAL_VOICE_LOG": str(root / "traces"),
            "ELEVENLABS_API_KEY": "synthetic",
        }, clear=True))
        self.enterContext(patch.object(sys, "argv", ["agent.py", "start"]))
        self.client = self.enterContext(patch.object(aiohttp, "ClientSession"))
        # ClientSession.post returns an async context manager synchronously.
        self.post = Mock()
        self.client.return_value.__aenter__.return_value = SimpleNamespace(post=self.post)
        self.load = self.enterContext(patch.object(worker, "load_private_context"))
        self.load.return_value = PrivateContext(
            about="ABOUT_SENTINEL", keyterms=("BIAS_SENTINEL",),
            pronunciations={"One": "SOUND_SENTINEL"},
            places={"PLACE_SENTINEL": Place(lat=1, lng=2, radius_m=50)},
        )
        self.enterContext(patch.object(silero.VAD, "load"))
        self.enterContext(patch.object(elevenlabs, "TTS"))
        self.enterContext(patch.object(tts, "StreamAdapter"))
        for name in ("TurnDetector", "VoiceResolver", "enable_early_captions"):
            self.enterContext(patch.object(worker, name))
        self.commits = self.enterContext(patch.object(worker, "ScribeCommitController"))
        self.commits.return_value.aclose = AsyncMock()
        self.stt = self.enterContext(patch.object(worker, "CommitSTT"))
        self.io = self.enterContext(patch.object(worker, "PreConnectRoomIO"))
        self.io.return_value.start = AsyncMock()
        background = self.enterContext(patch.object(worker, "BackgroundAudioPlayer"))
        background.return_value.start = AsyncMock()
        self.session = self.enterContext(patch.object(worker, "AgentSession")).return_value
        self.session.start = AsyncMock()
        self.proc = SimpleNamespace(userdata={"vad": object()})

    def job(self, room=ROOM):
        # Caller-supplied identity and attributes must never select a profile.
        caller = SimpleNamespace(identity="josh", attributes={
            "mentat.owner": "josh", "wake": "false", "CLIENT_SENTINEL": "spoof",
            "mentat.location": '{"lat":1,"lng":2}', "mentat.driving": "true",
        })
        return SimpleNamespace(
            proc=self.proc, job=SimpleNamespace(room=SimpleNamespace(name=room)),
            room=SimpleNamespace(name=room), shutdown=Mock(), add_shutdown_callback=Mock(),
            connect=AsyncMock(), wait_for_participant=AsyncMock(return_value=caller),
        )

    async def denied(self, room=ROOM):
        ctx = self.job(room)
        with self.assertNoLogs(logger, level="DEBUG"):
            await entrypoint(ctx)
        ctx.shutdown.assert_called_once_with(reason="voice registration unavailable")
        ctx.connect.assert_not_awaited()
        self.load.assert_not_called()
        self.commits.assert_not_called()
        self.stt.assert_not_called()
        self.io.assert_not_called()
        self.session.start.assert_not_awaited()

    async def test_rejects_malformed_room_origin_and_key_before_http(self):
        for room in ("android-call", ROOM.upper().replace("ANDROID", "android"),
                     ROOM.replace("-4cde", "-1cde"), ROOM.replace("-8fab", "-cfab"),
                     ROOM + "\n", ROOM + "-josh"):
            with self.subTest(room=room):
                await self.denied(room)
        for url in ("", "https://example.invalid", "http://127.0.0.2", "http://127.0.0.1.example",
                    "http://127.0.0.1@other", "http://user@127.0.0.1", "ftp://127.0.0.1",
                    "https://127.0.0.1:0", "http://127.0.0.1:65536", ORIGIN + "/path",
                    ORIGIN + "?query", ORIGIN + "#fragment", ORIGIN + "\n"):
            with self.subTest(url=url), patch.dict(os.environ, MENTAT_URL=url):
                await self.denied()
        for data in (b"", KEY.upper().encode(), b"a" * 63, b"1" * 65, b"x" * 64,
                     b"a" * 64 + b" ", b"f" * 64 + b"\r\n", b"a" * 64 + b"\n\n"):
            with self.subTest(data=data):
                self.key.write_bytes(data)
                await self.denied()
        self.key.unlink()
        await self.denied()
        os.environ["MENTAT_WORKER_KEY_FILE"] = ""
        await self.denied()
        self.client.assert_not_called()

    async def test_no_fallback_on_lookup_error_or_ambiguous_registration(self):
        self.key.write_bytes(KEY.encode())
        del os.environ["MENTAT_URL"]
        good = b'{"owner":"josh","wake":false}'
        for reply in (
            TimeoutError(KEY), aiohttp.ClientError(KEY),
            DaemonResponse(good, 307), DaemonResponse(good, 401), DaemonResponse(good, 500),
            DaemonResponse(good, content_type="text/plain"), DaemonResponse(good + b" " * 1024),
            DaemonResponse(b"invalid"), DaemonResponse(b"[]"), DaemonResponse(b'{"owner":"josh"}'),
            DaemonResponse(b'{"owner":"other","wake":false}'), DaemonResponse(b'{"owner":"josh","wake":0}'),
            DaemonResponse(b'{"owner":"josh","wake":"false"}'),
            DaemonResponse(b'{"owner":"justin","owner":"josh","wake":false}'),
            DaemonResponse(b'{"owner":"josh","wake":false,"token":"unexpected"}'),
        ):
            with self.subTest(reply=reply):
                self.post.reset_mock()
                self.post.side_effect = [reply]
                await self.denied()
                self.post.assert_called_once_with(
                    DEFAULT_MENTAT_URL + "/v1/voice/identity",
                    json={"session_id": "voice-" + ROOM},
                    headers={"X-Mentat-Worker": KEY}, allow_redirects=False,
                )
        self.post.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await entrypoint(self.job())

    async def start_call(self, owner, wake):
        self.post.reset_mock()
        self.session.start.reset_mock()
        self.post.side_effect = [
            DaemonResponse(json.dumps({"owner": owner, "wake": wake}).encode()),
            DaemonResponse(TURN), DaemonResponse(TURN),
        ]
        ctx = self.job()
        await entrypoint(ctx)
        ctx.shutdown.assert_not_called()
        self.post.assert_called_once_with(
            ORIGIN + "/v1/voice/identity", json={"session_id": "voice-" + ROOM},
            headers={"X-Mentat-Worker": KEY}, allow_redirects=False,
        )
        timeout = self.client.call_args.kwargs["timeout"].total
        self.assertTrue(0 < timeout <= 5)
        self.session.start.assert_awaited_once()
        return self.session.start.await_args.kwargs["agent"]

    async def test_profiles_recording_and_consult_are_job_local(self):
        prewarm(self.proc)
        self.load.assert_not_called()
        self.assertNotIn("private", self.proc.userdata)
        # Even a stale prewarm entry must never supply another call's context.
        self.proc.userdata["private"] = self.load.return_value
        for owner, wake in (("josh", False), ("justin", False), ("josh", True), ("justin", True)):
            with self.subTest(owner=owner, wake=wake), self.assertLogs(logger, "DEBUG") as logs:
                self.load.reset_mock()
                front = await self.start_call(owner, wake)
                self.assertNotIn(KEY, repr(front._worker_call))
                self.assertNotIn("private", self.proc.userdata)
                private = owner == "josh" and not wake
                self.assertEqual(self.load.call_count, int(private))
                self.assertEqual(self.stt.call_args.kwargs["keyterms"], ["BIAS_SENTINEL"] if private else [])
                self.assertEqual(self.io.call_args.kwargs["record_dir"], self.key.parent if private else None)
                self.assertEqual(front._input_audio is not None, private)
                self.assertEqual(front._voice_trace_enabled, private)
                if private:
                    self.session.start.assert_awaited_once_with(agent=front)
                else:
                    self.session.start.assert_awaited_once_with(agent=front, record=False)
                for sentinel in ("ABOUT_SENTINEL", "SOUND_SENTINEL", "PLACE_SENTINEL"):
                    self.assertEqual(sentinel in front.instructions, private)
                name = owner.title()
                self.assertIn(f"When {name} interrupts", front.instructions)
                self.assertIn(f"{name} is driving.", front.instructions)
                self.assertIn(f"knows {name} well", front._voice_card)
                history = "Josh's note about Justin.\nQuestion:\nJosh"
                question = "Ask Josh about Josh's project and Joshua."
                chat = SimpleNamespace(items=[
                    SimpleNamespace(type="message", role="user", text_content=history),
                    SimpleNamespace(type="message", role="assistant", text_content="Josh replied."),
                ])
                with patch.object(worker, "write_turn_marker") as marker, \
                        patch.object(worker, "write_voice_trace") as trace, \
                        patch.object(FrontAgent, "session", self.session):
                    mode = '{"voice_mode":{"mode":"normal","language":"en"}}'
                    self.assertTrue(await front._apply_voice_mode(mode))
                    self.assertEqual(trace.call_count, int(private))
                    for _ in range(2):
                        reply = [s async for s in front._backend_text(question, "turn", chat)]
                        self.assertEqual(reply, ["Test reply."])
                    self.assertEqual(marker.call_count, 2 if private else 0)
                self.assertEqual(self.post.call_count, 3)
                self.assertTrue(0 < self.client.call_args.kwargs["timeout"].total <= 600)
                for post in self.post.call_args_list[1:]:
                    self.assertEqual(post.args, (ORIGIN + "/v1/conversation",))
                    self.assertEqual(post.kwargs["headers"], {"X-Mentat-Worker": KEY})
                    self.assertIs(post.kwargs["allow_redirects"], False)
                    payload = post.kwargs["json"]
                    self.assertEqual(payload["session_id"], "voice-" + ROOM)
                    self.assertEqual(payload["voice_input"], {"id": "turn", "question": question})
                    self.assertEqual(payload["meta"], {
                        "surface": "voice", "user": owner, "voice_mode": "normal", "voice_language": "en",
                        "turn_id": "turn",
                    })
                    rules, recent = payload["text"].split("Recent conversation:\n")
                    self.assertIn(f"If {name} corrects", rules)
                    self.assertIn(f"{name}'s explicit navigation", rules)
                    self.assertIn(f"When {name} signs off", rules)
                    self.assertEqual(recent, f"user: {history}\nassistant: Josh replied.\n\nQuestion:\n{question}")
                    if owner == "justin":
                        self.assertNotIn("Josh", front.instructions + rules)
                    for value in (KEY, "CLIENT_SENTINEL", "X-Mentat-Worker"):
                        self.assertNotIn(value, front.instructions + json.dumps(payload))
                for value in (KEY, "SENTINEL", ROOM, "Josh", "Justin", owner):
                    self.assertNotIn(value, str(logs.output))

    async def test_voice_input_uses_current_speech_turn_id_and_question_only(self):
        front = await self.start_call("josh", False)
        spoken = []

        def say(source, *, allow_interruptions):
            async def playout():
                async for text in source:
                    spoken.append(text)

            return SimpleNamespace(
                interrupted=False, wait_for_playout=playout, exception=lambda: None,
            )

        self.session.say.side_effect = say
        chat = SimpleNamespace(items=[])
        first = "What time is it in Paris?"
        second = "And in São Paulo?"
        with patch.object(FrontAgent, "session", self.session), \
                patch.object(worker, "write_turn_marker") as marker, \
                patch.object(worker, "write_voice_trace"), self.assertLogs(logger, "DEBUG") as logs:
            await front._speak_turn(first, chat)
            chat.items.append(SimpleNamespace(type="message", role="user", text_content=first))
            front._last_speech = SimpleNamespace(interrupted=True, chat_items=[])
            await front._speak_turn(second, chat)
        self.assertEqual(spoken, ["Test reply.", "Test reply."])
        ids = [call.args[1] for call in marker.call_args_list]
        self.assertEqual(len(set(ids)), 2)
        for turn_id, question, post in zip(ids, (first, second), self.post.call_args_list[1:], strict=True):
            self.assertRegex(turn_id, r"^[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}$")
            self.assertEqual(post.kwargs["json"]["meta"]["turn_id"], turn_id)
            self.assertEqual(post.kwargs["json"]["voice_input"], {"id": turn_id, "question": question})
            self.assertNotIn(question, str(logs.output))
        envelope = self.post.call_args.kwargs["json"]["text"]
        self.assertIn("The last utterance was interrupted", envelope)
        self.assertIn(first, envelope)
        self.assertTrue(envelope.endswith("Question:\n" + second))

    async def test_followups_do_not_replay_a_dispatched_turn_without_voice_input(self):
        front = await self.start_call("josh", False)
        self.addAsyncCleanup(front.aclose)
        self.post.reset_mock()
        posted = asyncio.Event()

        @asynccontextmanager
        async def pending_post(*args, **kwargs):
            posted.set()
            await asyncio.Event().wait()
            yield

        self.post.side_effect = pending_post
        chat = SimpleNamespace(items=[])
        # Repeating the same follow-up deliberately must still start a new turn.
        questions = ["Switch to Apple TV.", "Louder.", "Louder."]
        with patch.object(worker, "write_turn_marker") as marker:
            for words in questions:
                posted.clear()
                await front.on_user_turn_completed(chat, SimpleNamespace(text_content=words))
                await asyncio.wait_for(posted.wait(), 1)

        payloads = [post.kwargs["json"] for post in self.post.call_args_list]
        self.assertNotIn("voice_input", payloads[0])
        ids = [call.args[1] for call in marker.call_args_list]
        self.assertEqual(len(set(ids)), len(questions))
        for words, payload in zip(questions, payloads, strict=True):
            self.assertTrue(payload["text"].endswith("Question:\n" + words))
        self.assertEqual([payload["meta"]["turn_id"] for payload in payloads], ids)
        self.assertEqual(payloads[1]["voice_input"], {"id": ids[1], "question": questions[1]})

    async def post_turn(self, front, question):
        self.post.side_effect = [DaemonResponse(TURN)]
        stream = front._backend_text(question, "turn", SimpleNamespace(items=[]))
        self.assertEqual([part async for part in stream], ["Test reply."])
        payload = self.post.call_args.kwargs["json"]
        self.assertIn("Question:\n" + question, payload["text"])
        self.assertEqual(payload["meta"]["turn_id"], "turn")
        return payload

    async def test_switch_to_apple_tv_keeps_turn_id_without_optional_question(self):
        front = await self.start_call("justin", False)
        payload = await self.post_turn(front, "Switch to Apple TV.")
        self.assertNotIn("voice_input", payload)
        self.assertTrue(payload["text"].endswith("Question:\nSwitch to Apple TV."))

    async def test_voice_input_skips_unsafe_questions_without_rewriting_text(self):
        front = await self.start_call("justin", False)
        for question in ("", "   ", "a\rb", "a\nb", "a\tb", "a\x00b", "a\x7fb", "a\x85b", "x" * 501):
            with self.subTest(question=question):
                payload = await self.post_turn(front, question)
                self.assertNotIn("voice_input", payload)
                self.assertTrue(payload["text"].endswith("Question:\n" + question))
        question = " " + "é" * 498 + " "
        payload = await self.post_turn(front, question)
        self.assertEqual(payload["voice_input"], {"id": "turn", "question": question})

    async def test_voice_input_skips_sms_consent_until_cancelled(self):
        front = await self.start_call("justin", False)
        for question in (
            "SMS Alex we're leaving.", "Text Alex we're leaving.",
            "Actually, make it tomorrow.", "Yes.", "No, don't send it.",
        ):
            with self.subTest(question=question):
                self.assertNotIn("voice_input", await self.post_turn(front, question))
        question = "What time is it?"
        payload = await self.post_turn(front, question)
        self.assertEqual(payload["voice_input"], {"id": "turn", "question": question})

    async def test_pending_sms_only_suppresses_voice_input_in_its_own_call(self):
        first = await self.start_call("justin", False)
        await self.post_turn(first, "Text Alex I'll be there at six.")
        second = await self.start_call("josh", True)
        question = "Seven would be better."
        self.assertIn("voice_input", await self.post_turn(second, question))
        self.assertNotIn("voice_input", await self.post_turn(first, question))

    async def test_voice_input_skips_other_languages_modes_and_transitions(self):
        front = await self.start_call("justin", False)
        for question in ("Can we continue in Spanish, please?", "Please interpret for me."):
            self.assertNotIn("voice_input", await self.post_turn(front, question))
        front._voice_mode_note = "Voice mode change failed."
        question = "Set a timer for five minutes."
        payload = await self.post_turn(front, question)
        self.assertNotIn("voice_input", payload)
        self.assertTrue(payload["text"].endswith(question + "\n\nVoice mode change failed."))
        self.assertIn("voice_input", await self.post_turn(front, question))
        with patch.object(FrontAgent, "session", self.session):
            for mode, language in (("normal", "fr"), ("conversation", "en"), ("interpreter", "es")):
                setting = {"mode": mode, "language": language}
                self.assertTrue(await front._apply_voice_mode(json.dumps({"voice_mode": setting})))
                payload = await self.post_turn(front, question)
                self.assertNotIn("voice_input", payload)
                self.assertEqual(payload["meta"]["voice_mode"], mode)
                self.assertEqual(payload["meta"]["voice_language"], language)

    async def test_conversation_errors_and_redirects_are_not_logged_or_retried(self):
        front = await self.start_call("justin", False)
        error = json.dumps({"kind": "error", "message": KEY + " justin"}) + "\n"
        self.post.side_effect = [
            DaemonResponse(TURN, 307), DaemonResponse(error.encode()), aiohttp.ClientError(KEY),
        ]
        with self.assertLogs(logger, "WARNING") as logs:
            for _ in range(3):
                result = [s async for s in front._backend_text("ask", "turn", SimpleNamespace(items=[]))]
                self.assertEqual(result, [CONSULT_FAILED])
        self.assertEqual(self.post.call_count, 4)
        self.assertNotIn(KEY, str(logs.output))
        self.assertNotIn("justin", str(logs.output))

    async def test_registration_is_bound_to_the_original_room_and_origin(self):
        self.post.return_value = DaemonResponse(b'{"owner":"justin","wake":false}')
        ctx = self.job()
        ctx.room.name = ROOM[:-1] + "c"
        await entrypoint(ctx)
        ctx.shutdown.assert_called_once_with(reason="voice room mismatch")
        self.session.start.assert_not_awaited()

        ctx = self.job()
        ctx.connect.side_effect = lambda: os.environ.update(MENTAT_URL="https://other.invalid")
        await entrypoint(ctx)
        front = self.session.start.await_args.kwargs["agent"]
        self.post.return_value = DaemonResponse(TURN)
        reply = [s async for s in front._backend_text("ask", "turn", SimpleNamespace(items=[]))]
        self.assertEqual(reply, ["Test reply."])
        self.assertEqual(self.post.call_args.args, (ORIGIN + "/v1/conversation",))

    async def test_unconfigured_worker_keeps_legacy_room_and_request(self):
        del os.environ["MENTAT_WORKER_KEY_FILE"]
        os.environ["MENTAT_URL"] = "http://legacy.invalid"
        prewarm(self.proc)
        self.load.assert_called_once()
        await entrypoint(self.job("android-fixture"))
        self.post.assert_not_called()
        front = self.session.start.await_args.kwargs["agent"]
        self.session.start.assert_awaited_once_with(agent=front)
        self.assertIn("ABOUT_SENTINEL", front.instructions)
        self.assertIsNotNone(front._input_audio)
        self.post.return_value = DaemonResponse(TURN)
        result = [s async for s in front._backend_text("ask", "turn", SimpleNamespace(items=[]))]
        self.assertEqual(result, ["Test reply."])
        payload = self.post.call_args.kwargs["json"]
        self.post.assert_called_once_with("http://legacy.invalid/v1/conversation", json=payload)
        self.assertEqual(set(payload), {"session_id", "text", "meta", "effort"})
        self.assertEqual(payload["session_id"], "voice-android-fixture")
        self.assertEqual(payload["meta"]["user"], "josh")
        self.assertEqual(payload["meta"]["turn_id"], "turn")

    def test_owner_changes_only_fixed_instructions(self):
        card = owner_instructions("Speak to Josh.", "justin")
        prompt = consult_envelope(
            card, "Josh called.", [("user", "Josh's note")],
            "Ask Josh about Joshua.", owner="justin",
        )
        rules, history = prompt.split("Conversation so far:\n")
        self.assertIn("Speak to Justin.", rules)
        self.assertIn("When Justin signs off", rules)
        self.assertNotIn("Josh", rules)
        self.assertEqual(
            history,
            "Josh called.\n\nRecent conversation:\nuser: Josh's note"
            "\n\nQuestion:\nAsk Josh about Joshua.",
        )
