"""Offline checks for the best-effort voice history emitter."""

import io
import json
import os
import socket
import unittest
from contextlib import redirect_stderr, redirect_stdout
from tempfile import TemporaryDirectory
from threading import Lock
from unittest.mock import ANY, patch

from voice import voice_history
from voice.voice_history import history

_UUID = "12345678-90ab-4cde-8f01-23456789abcd"
_SESSION = "voice-android-" + _UUID
_ENV = "MENTAT_HISTORY_SOCKET"


def _receive(listener):
    connection, _ = listener.accept()
    with connection:
        connection.settimeout(2)
        with connection.makefile("rb") as stream:
            return stream.read()


class HistorySocketTests(unittest.TestCase):
    def test_failed_path_is_silent_and_next_events_arrive_in_order(self):
        directory = self.enterContext(TemporaryDirectory())
        listener = self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        path = os.path.join(directory, "history.sock")
        listener.bind(path)
        listener.listen(2)
        listener.settimeout(2)

        output = io.StringIO()
        words = '  ¿Café?\t"你好"\r\n🌍  '
        metrics = {"tokens": 12, "speed_ratio": 0.25, "cached": False}
        with patch.dict(os.environ, {_ENV: path + ".missing"}), \
                redirect_stderr(output), redirect_stdout(output):
            history(_SESSION, "stt.partial", text="discard this")
            os.environ[_ENV] = path
            history(_SESSION, "stt.final", turn=_UUID.replace("-", ""), text=words,
                    model="scribe_v3_live", language="es-MX", outcome="ok", index=0, ms=0,
                    metrics=metrics)
            metrics["tokens"] = 99
            history(_SESSION, "session.close")
            line = _receive(listener)
            close = _receive(listener)

        self.assertEqual(output.getvalue(), "")
        self.assertTrue(line.endswith(b"\n"))
        self.assertEqual(line.count(b"\n"), 1)
        self.assertIn("你好".encode("utf-8"), line)
        record = json.loads(line.decode("utf-8"))
        self.assertRegex(record.pop("at"), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        self.assertEqual(record, {
            "session": _SESSION, "event": "stt.final", "turn": _UUID.replace("-", ""),
            "text": words, "model": "scribe_v3_live", "language": "es-MX",
            "outcome": "ok", "index": 0, "ms": 0,
            "metrics": {"tokens": 12, "speed_ratio": 0.25, "cached": False},
        })
        self.assertEqual(json.loads(close), {
            "session": _SESSION, "event": "session.close", "at": ANY,
        })


class HistoryEnqueueTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {_ENV: "unused.sock"}))
        self.enterContext(patch.object(voice_history, "_pending", None))
        # Keep the actual bounded queue, but never drain it or touch the filesystem.
        self.thread = self.enterContext(patch.object(voice_history, "Thread"))

    def test_disabled_does_not_start_sender(self):
        del os.environ[_ENV]
        history(_SESSION, "session.open")
        os.environ[_ENV] = ""
        history(_SESSION, "stt.final", text="ignored")
        self.assertIsNone(voice_history._pending)
        self.thread.assert_not_called()

    def test_supported_session_ids_and_optional_fields(self):
        for session in ("voice-house-v1-" + _UUID, "ha-chat_42", "wake-" + _UUID):
            with self.subTest(session=session):
                history(session, "turn.input", turn=_UUID, text="", device="kitchen-1",
                        claim=_UUID, tool="mcp__mentat__send_sms")
                _, line = voice_history._pending.get_nowait()
                self.assertEqual(json.loads(line), {
                    "session": session, "event": "turn.input", "at": ANY,
                    "turn": _UUID, "text": "", "device": "kitchen-1",
                    "claim": _UUID, "tool": "mcp__mentat__send_sms",
                })

    def test_rejects_invalid_fields_before_starting_sender(self):
        for session in ("voice-android-abc", "voice-house-v1-", "ha-", "ha-a\nb",
                        "wake-" + _UUID + "extra", "unknown-" + _UUID):
            history(session, "session.open")
        history(_SESSION, "provider.payload")
        for invalid in (
            {"turn": "bad"}, {"claim": _UUID.replace("-", "")}, {"device": "room\nname"},
            {"outcome": "raw error details"}, {"model": "model + prompt"},
            {"tool": "tool(args)"}, {"text": b"audio"}, {"text": "\ud800"},
            {"index": True}, {"ms": 1.2}, {"metrics": {"nested": {"value": 1}}},
            {"metrics": {"notSnakeCase": 1}}, {"metrics": {"value": "words"}},
            {"metrics": {"latency": float("nan")}},
        ):
            history(_SESSION, "turn.error", **invalid)
        self.thread.assert_not_called()

    def test_limit_counts_encoded_bytes_and_newline_without_truncating(self):
        history(_SESSION, "reply.final", text="")
        pending = voice_history._pending
        _, empty = pending.get_nowait()
        words = "🌍" + "a" * (262144 - len(empty) - 4)
        history(_SESSION, "reply.final", text=words)
        history(_SESSION, "reply.final", text=words + "a")
        _, line = pending.get_nowait()
        self.assertEqual(len(line), 262144)
        self.assertEqual(json.loads(line)["text"], words)
        self.assertTrue(pending.empty())

    def test_overload_drops_new_events_and_keeps_one_daemon(self):
        for index in range(voice_history._QUEUE_SIZE + 5):
            history(_SESSION, "stt.partial", index=index)
        self.thread.assert_called_once()
        self.assertTrue(self.thread.call_args.kwargs["daemon"])
        self.thread.return_value.start.assert_called_once_with()
        pending = voice_history._pending
        self.assertEqual(pending.qsize(), voice_history._QUEUE_SIZE)
        for index in range(voice_history._QUEUE_SIZE):
            _, line = pending.get_nowait()
            self.assertEqual(json.loads(line)["index"], index)

    def test_child_discards_inherited_queue_and_locked_startup_lock(self):
        history(_SESSION, "session.open")
        parent = voice_history._pending
        with patch.object(voice_history, "_start_lock", Lock()) as lock, lock:
            voice_history._after_fork()
            history(_SESSION, "session.close")
            child = voice_history._pending
            self.assertIsNot(child, parent)
            self.assertEqual(child.qsize(), 1)
            self.assertEqual(json.loads(child.get_nowait()[1])["event"], "session.close")
            self.assertEqual(self.thread.call_count, 2)
