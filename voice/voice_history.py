"""Best-effort history transport for both the standalone and package voice workers."""

from __future__ import annotations

import json
import os
import re
import socket
from datetime import datetime, timezone
from queue import Queue
from threading import Lock, Thread

_MAX_LINE = 262144  # Includes the newline.
_QUEUE_SIZE = 64
_TIMEOUT = 0.2
_EVENTS = {
    "stt.usage", "tts.usage",
    "session.open", "session.close",
    "stt.partial", "stt.final", "stt.timeout", "stt.commit", "stt.ignored",
    "turn.input", "turn.cancel", "turn.error",
    "tts.input", "tts.done", "tts.interrupted", "tts.error",
    "route.local", "route.model", "reply.final",
}
_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_SESSION = re.compile(rf"(?:voice-android|voice-house-v1|wake)-{_UUID}|ha-[A-Za-z0-9_.:-]{{1,128}}")
_TURN = re.compile(rf"{_UUID}|[0-9a-f]{{32}}")
_CLAIM = re.compile(_UUID)
_IDENTIFIER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,127}")
_MODEL = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./:-]{0,127}")
_LANGUAGE = re.compile(r"[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{1,8}){0,3}")
_OUTCOME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")
_METRIC = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*")

_Pending = Queue[tuple[str, bytes]]
_pending: _Pending | None = None
_start_lock = Lock()


def _after_fork() -> None:
    # The parent's sender thread no longer exists. Even its locks may be held.
    global _pending, _start_lock
    _pending = None
    _start_lock = Lock()


os.register_at_fork(after_in_child=_after_fork)


def _send(path: str, line: bytes) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(_TIMEOUT)
        connection.connect(path)
        connection.sendall(line)


def _drain(pending: _Pending) -> None:
    while True:
        try:
            _send(*pending.get())
        except Exception:
            # Drop this record, including on a partial write. Never replay it.
            pass
        finally:
            pending.task_done()


def _enqueue(path: str, line: bytes) -> None:
    global _pending
    if _pending is None:
        if not _start_lock.acquire(blocking=False):
            return
        try:
            if _pending is None:
                pending = Queue(maxsize=_QUEUE_SIZE)
                Thread(target=_drain, args=(pending,), daemon=True).start()
                _pending = pending
        finally:
            _start_lock.release()
    _pending.put_nowait((path, line))


def history(
    session: str,
    event: str,
    *,
    turn: str = "",
    text: str | None = None,
    model: str = "",
    language: str = "",
    outcome: str = "",
    tool: str = "",
    index: int | None = None,
    ms: int | None = None,
    metrics: dict[str, int | float | bool] | None = None,
    device: str = "",
    claim: str = "",
) -> None:
    """Enqueue a voice event. Only text may contain free-form spoken words."""
    try:
        path = os.getenv("MENTAT_HISTORY_SOCKET")
        if not path or not _SESSION.fullmatch(session) or event not in _EVENTS:
            return
        record: dict[str, object] = {
            "session": session,
            "event": event,
            "at": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        }
        for key, value, pattern in (
            ("turn", turn, _TURN),
            ("model", model, _MODEL),
            ("language", language, _LANGUAGE),
            ("outcome", outcome, _OUTCOME),
            ("tool", tool, _IDENTIFIER),
            ("device", device, _IDENTIFIER),
            ("claim", claim, _CLAIM),
        ):
            if value != "":
                if not pattern.fullmatch(value):
                    return
                record[key] = value
        if text is not None:
            if type(text) is not str or len(text) > _MAX_LINE:
                return
            record["text"] = text
        for key, number in (("index", index), ("ms", ms)):
            if number is not None:
                if type(number) is not int:
                    return
                record[key] = number
        if metrics is not None:
            if type(metrics) is not dict:
                return
            snapshot = {}
            minimum_size = 0
            for key, metric in metrics.items():
                minimum_size += len(key) + 5  # Quotes, colon, value and separator.
                if (minimum_size > _MAX_LINE or not _METRIC.fullmatch(key)
                        or type(metric) not in (int, float, bool)):
                    return
                snapshot[key] = metric
            record["metrics"] = snapshot

        encoded = json.dumps(record, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        line = encoded.encode("utf-8") + b"\n"
        if len(line) <= _MAX_LINE:
            _enqueue(path, line)
    except Exception:
        # Invalid input, unavailable thread resources and a full queue are silent drops.
        pass
