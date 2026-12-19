"""LiveKit voice worker streaming mentatd responses through direct providers."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import time
import wave
from collections.abc import AsyncGenerator, AsyncIterable, Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import aiohttp
from livekit import agents
from livekit.agents import (
    Agent,
    AgentSession,
    AudioConfig,
    BackgroundAudioPlayer,
    JobContext,
    WorkerOptions,
    get_job_context,
    tts,
)
from livekit.agents.inference import TurnDetector
from livekit.agents.voice import SpeechHandle, io, room_io
from livekit.agents.voice.transcription import TranscriptSynchronizer
from livekit.plugins import elevenlabs, silero

from house_rooms import phone_job
from preconnect import PreConnectRoomIO
from profiles import SpeechSettings, english_settings, load_persona, phone
from request import (
    END_CONVERSATION_TOOL,
    OWNER_NAMES,
    PRIVATE_CONTEXT_ENV,
    SESSION_PREFIX,
    EndingPolicy,
    PrivateContext,
    call_context,
    consult_envelope,
    load_private_context,
    owner_instructions,
    recent_turns,
    run_close_sequence,
    turn_request,
    with_private_context,
)
from stream import ToolResult, ToolStart, TurnDone, TurnError, TurnFailure, TurnStream
from voices import VoiceResolver

logger = logging.getLogger("mentat.voice")

DEFAULT_MENTAT_URL = "http://127.0.0.1:8484"
TIMEOUT = aiohttp.ClientTimeout(total=None, connect=10, sock_read=600)
WORKER_TURN_TIMEOUT = aiohttp.ClientTimeout(total=600, connect=10)
IDENTITY_TIMEOUT = aiohttp.ClientTimeout(total=3)
TURN_CONTINUATION_WINDOW = 3.0
CONSULT_FAILED = "I couldn't complete that request with Mentat. Please try again."
HERE = Path(__file__).parent
EARCON_PATH = HERE / "assets" / "earcon.wav"
# Scribe commits a transcript segment after this much silence. The turn
# detector waits for that final before ending a turn, so a shorter window let
# it end turns at ordinary mid-sentence pauses (0.6-0.8 s in live evals).
STT_SERVER_VAD = {"vad_silence_threshold_secs": 1.0}
# Scribe can stop answering mid-utterance without closing its socket; the turn
# then never ends. Past this long after speech with no final transcript, the
# worker reconnects the transcriber and asks Josh to repeat himself.
STT_STALL_TIMEOUT = 4.0
STT_STALL_REPLY = "Sorry, I missed that. Could you say it again?"
SEND_SMS_TOOL = "mcp__mentat__send_sms"
SET_VOICE_MODE_TOOL = "mcp__mentat__set_voice_mode"


@dataclass(frozen=True, repr=False)
class WorkerCall:
    """Daemon registration for one job. Only the daemon authorizes tools."""

    room: str
    origin: str
    key: str
    owner: str
    wake: bool

    @property
    def allow_private(self) -> bool:
        """Only manually opened Josh calls use his private data and eval files."""
        return self.owner == "josh" and not self.wake

    def post_options(self) -> dict[str, Any]:
        return {"headers": {"X-Mentat-Worker": self.key}, "allow_redirects": False}


def _registration(body: bytes) -> tuple[str, bool]:
    """Accept exactly one owner and one boolean wake flag."""
    def unique_fields(fields: list[tuple[str, Any]]) -> dict[str, Any]:
        result = dict(fields)
        if len(fields) != 2 or result.keys() != {"owner", "wake"}:
            raise ValueError("invalid registration fields")
        return result

    data = json.loads(body, object_pairs_hook=unique_fields)
    if (
        not isinstance(data, dict)
        or not isinstance(data["owner"], str)
        or data["owner"] not in OWNER_NAMES
        or not isinstance(data["wake"], bool)
    ):
        raise ValueError("invalid registration")
    return data["owner"], data["wake"]


def _worker_key(path: Path) -> str:
    if not path.is_file():
        raise ValueError("missing worker credential")
    with path.open("rb") as source:
        data = source.read(66)
    if not re.fullmatch(rb"[0-9a-f]{64}\n?", data):
        raise ValueError("invalid worker credential")
    return data[:64].decode("ascii")


async def resolve_worker_call(room: str, key_file: str) -> WorkerCall:
    """Resolve a minted Android room before opening any media or private context."""
    if not re.fullmatch(
        r"android-[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
        room,
    ):
        raise ValueError("invalid voice room")
    url = os.environ.get("MENTAT_URL", DEFAULT_MENTAT_URL)
    origin = re.fullmatch(r"https?://127\.0\.0\.1(?::([0-9]{1,5}))?/?", url)
    if not origin or (origin[1] and not 1 <= int(origin[1]) <= 65535):
        raise ValueError("invalid worker origin")
    url = url.removesuffix("/")
    key = _worker_key(Path(key_file))
    async with aiohttp.ClientSession(timeout=IDENTITY_TIMEOUT) as http:
        async with http.post(
            f"{url}/v1/voice/identity",
            json={"session_id": SESSION_PREFIX + room},
            headers={"X-Mentat-Worker": key},
            allow_redirects=False,
        ) as response:
            if response.status != 200 or response.content_type != "application/json":
                raise ValueError("registration unavailable")
            body = bytearray()
            async for chunk in response.content.iter_chunked(1024):
                body.extend(chunk)
                if len(body) > 1024:
                    raise ValueError("oversized registration")

    owner, wake = _registration(bytes(body))
    return WorkerCall(room, url, key, owner, wake)


def is_sms_request(text: str) -> bool:
    """Recognize an explicit request to send a text before backend speech starts."""
    return bool(
        re.search(r"\b(?:send|sending)\b.{0,60}\b(?:text|sms|message)\b", text, re.I)
        or re.search(
            r"^\s*(?:(?:please|can you|could you|would you)\s+)?"
            r"(?:text|message)\s+(?!from\b|about\b|that\b|is\b|was\b)"
            r"(?:to\s+)?[\w+][\w.'+-]*",
            text,
            re.I,
        )
        or re.search(r"\b(?:want|like|need)\s+to\s+(?:text|message)\b", text, re.I)
    )


def is_sms_followup(text: str) -> bool:
    """Recognize short consent or correction turns for an outstanding text."""
    return bool(
        re.search(
            r"^\s*(?:yes|yeah|yep|sure|okay|ok|send it|go ahead|that's right|correct)\b",
            text,
            re.I,
        )
        or re.search(
            r"\b(?:actually|change|correct|edit|replace|revise|update|instead|make it|meant)\b",
            text,
            re.I,
        )
        or re.search(r"\b(?:wrong|not what i meant)\b", text, re.I)
    )


def is_sms_decline(text: str) -> bool:
    """Recognize an explicit cancellation of the pending text."""
    return bool(
        re.search(r"^\s*(?:no|nope)(?:\s*[.!?]|\s*$)", text, re.I)
        or re.search(
            r"^\s*(?:no|nope)\s*,?\s*(?:don't send|do not send|cancel)\b", text, re.I
        )
        or re.search(r"\b(?:cancel|never mind|forget it)\b", text, re.I)
    )


class SmsCommentaryBuffer:
    """Append a complete SMS delegation after its result, retaining tool boundaries."""

    def __init__(self, append: Callable[[str | None], None]) -> None:
        self._append = append
        self._parts: list[str] = []
        self._blocks: list[str] = []
        self._send_sms_seen = False
        self._send_sms_succeeded = False
        self._finished = False

    def add(self, text: str) -> None:
        self._parts.append(text)

    def tool_boundary(self) -> None:
        if self._parts:
            self._blocks.append("".join(self._parts))
            self._parts.clear()

    def tool_result(self, name: str, *, is_error: bool) -> None:
        if name == SEND_SMS_TOOL:
            self._send_sms_seen = True
            self._send_sms_succeeded = not is_error

    def finish(self) -> None:
        if self._finished:
            return
        self._finished = True
        if self._send_sms_seen and not self._send_sms_succeeded:
            self._append("I couldn't send that text. Please try again.")
            return
        if self._parts:
            self._blocks.append("".join(self._parts))
        if len(self._blocks) < 2:
            text = "".join(self._blocks)
            if text:
                self._append(text)
            return
        for index, block in enumerate(self._blocks):
            text = block
            if index < len(self._blocks) - 1:
                ending = text.rstrip().rstrip("\\\"'”’")
                if ending and ending[-1] not in ".!?…":
                    text = text.rstrip() + "."
            if text:
                self._append(text)
                if index < len(self._blocks) - 1:
                    self._append(None)


class InputAudioRecorder:
    """Keep STT input private and publish it only after a committed transcript."""

    def __init__(self, room_name: str, output_dir: str | Path | None = None) -> None:
        self._output_dir = Path(output_dir) if output_dir else None
        self._room_name = re.sub(r"[^A-Za-z0-9._-]+", "_", room_name).strip("._-") or "room"
        self._frames: list[tuple[bytes, int, int]] = []
        self._turn_number = 0

    def begin(self) -> None:
        if self._output_dir is not None:
            self._frames.clear()

    def capture(self, frame: Any) -> None:
        if self._output_dir is None:
            return
        try:
            self._frames.append(
                (bytes(frame.data), int(frame.sample_rate), int(frame.num_channels))
            )
        except Exception:
            logger.exception("failed to capture eval STT input")

    def commit(self, transcript: str) -> None:
        if self._output_dir is None:
            return
        frames, self._frames = self._frames, []
        if not frames:
            return
        number = self._turn_number + 1
        audio_path: Path | None = None
        transcript_path: Path | None = None
        audio_fd: int | None = None
        transcript_fd: int | None = None
        audio_created = False
        transcript_created = False
        try:
            sample_rate, channels = frames[0][1:]
            if any(rate != sample_rate or count != channels for _, rate, count in frames):
                raise ValueError("STT audio format changed within a committed turn")
            self._output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            while True:
                stem = f"{self._room_name}-turn-{number:03d}"
                audio_path = self._output_dir / f"{stem}.wav"
                transcript_path = self._output_dir / f"{stem}.txt"
                try:
                    audio_fd = os.open(
                        audio_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                    )
                    audio_created = True
                except FileExistsError:
                    number += 1
                    continue
                try:
                    transcript_fd = os.open(
                        transcript_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                    )
                    transcript_created = True
                except FileExistsError:
                    os.close(audio_fd)
                    audio_fd = None
                    audio_path.unlink()
                    audio_created = False
                    number += 1
                    continue
                break
            self._turn_number = number
            with os.fdopen(audio_fd, "wb") as audio_raw:
                audio_fd = None
                with wave.open(audio_raw, "wb") as audio_file:
                    audio_file.setnchannels(channels)
                    audio_file.setsampwidth(2)
                    audio_file.setframerate(sample_rate)
                    audio_file.writeframes(b"".join(data for data, _, _ in frames))
            with os.fdopen(transcript_fd, "w", encoding="utf-8") as transcript_file:
                transcript_fd = None
                transcript_file.write(transcript)
        except Exception:
            logger.exception("failed to write private eval STT input")
            for descriptor in (audio_fd, transcript_fd):
                if descriptor is not None:
                    try:
                        os.close(descriptor)
                    except OSError:
                        logger.exception("failed to close incomplete eval evidence")
            for path, created in (
                (audio_path, audio_created),
                (transcript_path, transcript_created),
            ):
                if path is not None and created:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        logger.exception("failed to remove incomplete eval STT evidence")


def write_turn_marker(room_name: str, turn_id: str) -> None:
    """Write the opt-in private marker for a backend voice turn."""
    marker_path = os.environ.get("MENTAT_EVAL_DELEGATION_LOG")
    if not marker_path:
        return
    marker = json.dumps(
        {"room": room_name, "id": turn_id, "created_at": time.time()},
        separators=(",", ":"),
        allow_nan=False,
    )
    try:
        with Path(marker_path).open("a", encoding="utf-8") as marker_file:
            marker_file.write(marker + "\n")
    except OSError:
        logger.exception("failed to write eval delegation marker")


def write_voice_trace(room_name: str, event: str, **fields: Any) -> None:
    """Append opt-in, text-free voice configuration evidence for evals."""
    trace_path = os.environ.get("MENTAT_EVAL_VOICE_LOG")
    if not trace_path:
        return
    record = {
        "room": room_name,
        "event": event,
        **fields,
        "created_at": time.time(),
    }
    try:
        line = json.dumps(record, separators=(",", ":"), allow_nan=False)
        with Path(trace_path).open("a", encoding="utf-8") as trace_file:
            trace_file.write(line + "\n")
    except (OSError, TypeError, ValueError):
        logger.exception("failed to write eval voice trace")


class ScribeCommitController:
    """Commit the live Scribe stream every few quiet seconds, never mid-line."""

    # Scribe answers a commit with too little uncommitted audio by closing the
    # socket ("commit_throttled"), so a commit that comes due earlier waits for it.
    MIN_UNCOMMITTED_SECONDS = 0.3

    def __init__(
        self, interval: float = 5.0, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._interval = interval
        self._clock = clock
        self._stream: Any | None = None
        self._user_speaking = False
        # A line is open from the start of Josh's speech until its final
        # transcript, the turn's completion, or a stall recovery: local VAD ends
        # before Scribe's partial arrives, so listening alone never closes it.
        self._line_open = False
        self._quiet_due = clock() + interval
        self._last_commit_at: float | None = None
        self._uncommitted_seconds = 0.0
        self._closed = False
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    def set_stream(self, stream: Any) -> None:
        self._stream = stream
        self.session_started()

    def audio_sent(self, seconds: float) -> None:
        was_ready = self._uncommitted_seconds >= self.MIN_UNCOMMITTED_SECONDS
        self._uncommitted_seconds += seconds
        if not was_ready and self._uncommitted_seconds >= self.MIN_UNCOMMITTED_SECONDS:
            self._wake.set()

    def session_started(self) -> None:
        # A new Scribe session, whether a fresh stream or a same-stream reconnect,
        # counts as the worker's last commit: flushing right after it hands Scribe
        # a few hundred milliseconds of near-silence and it invents a final.
        self._last_commit_at = self._clock()
        self._uncommitted_seconds = 0.0
        self._wake.set()

    def agent_state(self, old_state: str | None, new_state: str) -> None:
        if old_state == "speaking" and new_state != "speaking":
            self._quiet_due = self._clock()
        self._wake.set()

    def user_state(self, new_state: str) -> None:
        if new_state == "speaking":
            self._user_speaking = True
            self._line_open = True
        else:
            # Quiet is counted from when Josh stops speaking, even if his line's
            # final transcript already arrived while VAD still heard him.
            self._user_speaking = False
            self._quiet_due = self._clock() + self._interval
        self._wake.set()

    def close_line(self) -> None:
        self._line_open = False
        self._quiet_due = self._clock() + self._interval
        self._wake.set()

    def _due_at(self) -> float | None:
        if self._stream is None or self._user_speaking or self._line_open:
            return None
        # Without the floor no time is due: audio_sent wakes the worker once it arrives.
        if self._uncommitted_seconds < self.MIN_UNCOMMITTED_SECONDS:
            return None
        if self._last_commit_at is None:
            return self._quiet_due
        return max(self._quiet_due, self._last_commit_at + self._interval)

    def _commit_if_due(self) -> None:
        due = self._due_at()
        if due is None or self._clock() < due:
            return
        try:
            self._stream.flush()
        except RuntimeError:
            # The stream closed under us; the next stt_node hands over a new one.
            logger.warning("Scribe stream closed before a commit; waiting for the next")
            self._stream = None
            return
        self._last_commit_at = self._clock()
        self._quiet_due = self._last_commit_at + self._interval
        self._uncommitted_seconds = 0.0

    async def _run(self) -> None:
        while not self._closed:
            self._wake.clear()
            self._commit_if_due()
            due = self._due_at()
            timeout = None if due is None else max(0.0, due - self._clock())
            try:
                await asyncio.wait_for(self._wake.wait(), timeout)
            except TimeoutError:
                continue

    async def aclose(self) -> None:
        self._closed = True
        self._stream = None
        self._wake.set()
        if self._task is not None:
            await self._task
            self._task = None


class AudioPacer:
    """Paces the audio handed to Scribe so its backlog never outruns what Scribe takes.

    The backlog is audio released minus wall time elapsed, floored at zero. A frame
    passes at once while the backlog stays at or under FREE_BACKLOG_SECONDS; past
    that, it waits until a quarter of its duration after the previous release, so
    release never runs faster than MAX_SPEED times real time.
    """

    FREE_BACKLOG_SECONDS = 5.0
    MAX_SPEED = 4.0

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self._clock = clock
        self._sleep = sleep
        self._backlog = 0.0
        self._settled_at = clock()
        self._released_at = float("-inf")
        self._engaged = False

    def _settle(self, now: float) -> None:
        self._backlog = max(0.0, self._backlog - (now - self._settled_at))
        self._settled_at = now

    async def paced(self, audio: AsyncIterable[Any]) -> AsyncGenerator[Any, None]:
        async for frame in audio:
            seconds = frame.samples_per_channel / frame.sample_rate
            now = self._clock()
            self._settle(now)
            held = self._backlog + seconds > self.FREE_BACKLOG_SECONDS
            if held and not self._engaged:
                logger.info("STT backlog %.1f s; pacing audio to Scribe", self._backlog + seconds)
            self._engaged = held
            if held:
                release = max(now, self._released_at + seconds / self.MAX_SPEED)
                if release > now:
                    await self._sleep(release - now)
                    now = self._clock()
                    self._settle(now)
            self._backlog += seconds
            self._released_at = now
            yield frame


class CommitSTT(elevenlabs.STT):
    """Scribe that hands every stream it opens to the worker's commit cadence."""

    def __init__(self, *, commits: ScribeCommitController | None, **options: Any) -> None:
        super().__init__(**options)
        self._commits = commits

    def stream(self, **kwargs: Any) -> Any:
        stream = super().stream(**kwargs)
        if self._commits is not None:
            self._commits.set_stream(stream)
        return stream


class FrontAgent(Agent):
    """A text-only front that streams every user turn through mentatd."""

    def __init__(
        self,
        *,
        instructions: str,
        voice_card: str,
        room_name: str,
        mentat_url: str,
        background: BackgroundAudioPlayer,
        ending_policy: EndingPolicy,
        ending_changed: Callable[[], None],
        stt: Any,
        scribe_commits: ScribeCommitController,
        tts_provider: Any,
        default_voice: str,
        voice_resolver: VoiceResolver,
        worker_call: WorkerCall | None = None,
    ) -> None:
        super().__init__(instructions=instructions)
        self._voice_card = voice_card
        self._worker_call = worker_call
        self._room_name = worker_call.room if worker_call else room_name
        self._mentat_url = worker_call.origin if worker_call else mentat_url
        self._background = background
        self._ending_policy = ending_policy
        self._ending_changed = ending_changed
        self._stt_provider = stt
        self._tts_provider = tts_provider
        self._default_voice = default_voice
        self._voice_resolver = voice_resolver
        self._voice_mode = "normal"
        self._voice_language = "en"
        self._voice_id = default_voice
        self._voice_mode_note: str | None = None
        allow_private = worker_call is None or worker_call.allow_private
        self._voice_trace_enabled = allow_private and bool(os.environ.get("MENTAT_EVAL_VOICE_LOG"))
        self._traced_voices: dict[str, str] | None = {} if self._voice_trace_enabled else None
        self._voice_reply_number = 0
        self._last_speech: SpeechHandle | None = None
        input_audio_dir = os.environ.get("MENTAT_VOICE_INPUT_RECORD_DIR") if allow_private else None
        self._input_audio = (
            InputAudioRecorder(self._room_name, input_audio_dir) if input_audio_dir else None
        )
        self._scribe_commits = scribe_commits
        self._sms_consent = False
        self._turn_task: asyncio.Task[None] | None = None
        self._turn_text = ""
        self._turn_started_at: float | None = None
        self._closed = False

    def stt_node(
        self, audio: AsyncIterable[Any], model_settings: Any
    ) -> AsyncIterable[Any]:
        """Pace frames to STT, then count each toward the commit floor and record it when opted in."""
        recorder = self._input_audio
        if recorder is not None:
            recorder.begin()

        async def sent_audio() -> AsyncGenerator[Any, None]:
            async for frame in AudioPacer().paced(audio):
                if recorder is not None:
                    recorder.capture(frame)
                self._scribe_commits.audio_sent(frame.samples_per_channel / frame.sample_rate)
                yield frame

        return super().stt_node(sent_audio(), model_settings)

    def recover_stalled_stt(self, speech_duration: float) -> None:
        """Reconnect a transcriber that heard speech but never committed it, and ask again."""
        if self._closed:
            return
        self._scribe_commits.close_line()
        logger.warning(
            "no transcript for %.1f s of speech; reconnecting STT", speech_duration
        )
        try:
            # Re-applying the current language reconnects Scribe's stream.
            self._stt_provider.update_options(
                secondary_languages=stt_secondary_languages(self._voice_language)
            )
            self._scribe_commits.session_started()
        except Exception:
            logger.exception("STT reconnect after a stall failed")
        if self._voice_mode == "interpreter":
            self._tts_provider.update_options(voice_id=self._default_voice)
        self.session.say(STT_STALL_REPLY, allow_interruptions=True)

    async def on_user_turn_completed(self, chat_ctx: Any, new_message: Any) -> None:
        """Start backend work immediately, merging only a short continuation."""
        self._scribe_commits.close_line()
        question = str(getattr(new_message, "text_content", "")).strip()
        if not question or self._closed:
            return
        input_audio = getattr(self, "_input_audio", None)
        if input_audio is not None:
            input_audio.commit(question)
        turn_started_at = time.monotonic()
        task = self._turn_task
        if task is not None and not task.done():
            started_at = self._turn_started_at
            if (
                started_at is not None
                and turn_started_at - started_at <= TURN_CONTINUATION_WINDOW
            ):
                question = f"{self._turn_text} {question}"
                turn_started_at = started_at
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self._closed:
            return
        self._turn_text = question
        self._turn_started_at = turn_started_at
        self._turn_task = asyncio.create_task(self._run_turn(question, chat_ctx))

    async def aclose(self) -> None:
        """Cancel and drain active backend and speech work before session close."""
        self._closed = True
        await self._scribe_commits.aclose()
        task = self._turn_task
        self._turn_task = None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _run_turn(self, question: str, chat_ctx: Any) -> None:
        try:
            await self._speak_turn(question, chat_ctx)
        except asyncio.CancelledError:
            raise
        except Exception:
            if getattr(self, "_worker_call", None):
                logger.error("delegation turn failed")
            else:
                logger.exception("delegation turn failed")

    async def _speak_turn(self, question: str, chat_ctx: Any) -> None:
        """Ask mentatd for this turn and speak its streamed text verbatim."""
        turn_id = uuid4().hex
        self._ending_policy.delegation_started()
        self._ending_changed()
        self._background.play(AudioConfig(str(EARCON_PATH)))
        backend_text = self._backend_text(question, turn_id, chat_ctx)
        speech_queue: asyncio.Queue[str | None] | None = None
        speech_handle: Any = None
        speech_completion: asyncio.Task[None] | None = None

        async def speech_source(
            queue: asyncio.Queue[str | None],
        ) -> AsyncGenerator[str, None]:
            while (text := await queue.get()) is not None:
                yield text

        self._voice_reply_number = getattr(self, "_voice_reply_number", 0) + 1
        reply_number = self._voice_reply_number

        interpreter = getattr(self, "_voice_mode", "normal") == "interpreter"
        utterance_prefix = ""
        utterance_tag_resolved = not interpreter
        embedded_tag_buffer = ""
        embedded_tag_boundary = False
        utterance_mode_refreshed = False
        utterance_voice = getattr(self, "_voice_id", None)
        utterance_language = getattr(self, "_voice_language", None)

        def strip_embedded_tags(text: str, *, final: bool = False) -> str:
            nonlocal embedded_tag_buffer, embedded_tag_boundary
            text = embedded_tag_buffer + text
            embedded_tag_buffer = ""
            output = ""
            while text:
                start = text.find("[[")
                if start < 0:
                    if not final and text.endswith("["):
                        embedded_tag_buffer = "["
                        text = text[:-1]
                    return output + text.replace("]]", "")
                output += text[:start]
                tag_tail = text[start:]
                end = tag_tail.find("]]", 2)
                whitespace = next(
                    (index for index, char in enumerate(tag_tail[2:], 2) if char.isspace()),
                    -1,
                )
                if end >= 0 and (whitespace < 0 or end < whitespace):
                    tag = tag_tail[2:end]
                    if tag in {"en", self._voice_language}:
                        embedded_tag_buffer = tag_tail
                        embedded_tag_boundary = True
                        return output
                    text = tag_tail[end + 2 :]
                    continue
                if whitespace >= 0 and (end < 0 or whitespace < end):
                    text = tag_tail[whitespace + 1 :]
                    continue
                if not final:
                    embedded_tag_buffer = tag_tail
                return output
            return output

        def resolve_utterance_text(text: str, *, final: bool = False) -> str:
            nonlocal utterance_prefix, utterance_tag_resolved
            nonlocal utterance_voice, utterance_language
            if not interpreter:
                return text
            if utterance_tag_resolved:
                return strip_embedded_tags(text, final=final)
            utterance_prefix += text
            if utterance_prefix.startswith("[["):
                end = utterance_prefix.find("]]", 2)
                whitespace = next(
                    (index for index, char in enumerate(utterance_prefix[2:], 2) if char.isspace()),
                    -1,
                )
                if end >= 0 and (whitespace < 0 or end < whitespace):
                    tag = utterance_prefix[2:end]
                    if tag == "en":
                        utterance_voice = self._default_voice
                        utterance_language = "en"
                    else:
                        utterance_voice = self._voice_id
                        utterance_language = self._voice_language
                    utterance_tag_resolved = True
                    text = utterance_prefix[end + 2 :]
                    utterance_prefix = ""
                    return strip_embedded_tags(text, final=final)
                if whitespace >= 0 and (end < 0 or whitespace < end):
                    utterance_voice = self._voice_id
                    utterance_language = self._voice_language
                    utterance_tag_resolved = True
                    text = utterance_prefix[whitespace + 1 :]
                    utterance_prefix = ""
                    return strip_embedded_tags(text, final=final)
                if final:
                    utterance_prefix = ""
                    utterance_tag_resolved = True
                return ""
            if utterance_prefix == "[" and not final:
                return ""
            utterance_voice = self._default_voice
            utterance_language = "en"
            utterance_tag_resolved = True
            text = utterance_prefix
            utterance_prefix = ""
            return strip_embedded_tags(text, final=final)

        def start_speech() -> tuple[
            asyncio.Queue[str | None], Any, asyncio.Task[None]
        ]:
            queue: asyncio.Queue[str | None] = asyncio.Queue()
            voice_id = utterance_voice if interpreter else getattr(self, "_voice_id", None)
            language = (
                utterance_language
                if interpreter
                else getattr(self, "_voice_language", None)
            )
            if interpreter:
                self._tts_provider.update_options(voice_id=voice_id)
            if getattr(self, "_voice_trace_enabled", False):
                write_voice_trace(
                    self._room_name,
                    "speech",
                    mode=self._voice_mode,
                    language=language,
                    voice_id=voice_id,
                    reply=reply_number,
                    turn_id=turn_id,
                )
            handle = self.session.say(speech_source(queue), allow_interruptions=True)
            self._last_speech = handle
            completion = asyncio.create_task(handle.wait_for_playout())
            return queue, handle, completion

        def reset_utterance() -> None:
            nonlocal utterance_prefix, utterance_tag_resolved, embedded_tag_buffer
            nonlocal embedded_tag_boundary
            nonlocal utterance_voice, utterance_language, utterance_mode_refreshed
            utterance_prefix = ""
            utterance_tag_resolved = not interpreter
            embedded_tag_buffer = ""
            embedded_tag_boundary = False
            utterance_mode_refreshed = False
            utterance_voice = getattr(self, "_voice_id", None)
            utterance_language = getattr(self, "_voice_language", None)

        def refresh_utterance_mode() -> None:
            nonlocal interpreter, utterance_tag_resolved, utterance_mode_refreshed
            nonlocal utterance_voice, utterance_language
            interpreter = getattr(self, "_voice_mode", "normal") == "interpreter"
            utterance_tag_resolved = not interpreter
            utterance_mode_refreshed = True
            utterance_voice = getattr(self, "_voice_id", None)
            utterance_language = getattr(self, "_voice_language", None)

        async def finish_speech() -> bool:
            nonlocal speech_queue, speech_handle, speech_completion
            if speech_queue is None or speech_handle is None or speech_completion is None:
                return False
            queue, handle, completion = speech_queue, speech_handle, speech_completion
            speech_queue = None
            speech_handle = None
            speech_completion = None
            await queue.put(None)
            try:
                await completion
            except asyncio.CancelledError:
                if handle.interrupted:
                    logger.info("delegation %s interrupted", turn_id)
                    return True
                handle.interrupt()
                raise
            if handle.interrupted:
                logger.info("delegation %s interrupted", turn_id)
                return True
            speech_exception = handle.exception()
            if speech_exception is not None:
                raise speech_exception
            return False

        async def queue_speech_text(text: str) -> bool:
            nonlocal speech_queue, speech_handle, speech_completion
            nonlocal embedded_tag_buffer, embedded_tag_boundary
            nonlocal utterance_mode_refreshed
            while True:
                if text:
                    if speech_queue is None:
                        speech_queue, speech_handle, speech_completion = start_speech()
                    await speech_queue.put(text)
                if not embedded_tag_boundary:
                    return False
                deferred_tag = embedded_tag_buffer
                embedded_tag_buffer = ""
                embedded_tag_boundary = False
                if await finish_speech():
                    return True
                reset_utterance()
                utterance_mode_refreshed = True
                text = resolve_utterance_text(deferred_tag)

        backend_iterator = backend_text.__aiter__()
        backend_next: asyncio.Task[str | None] | None = None
        try:
            while True:
                backend_next = asyncio.create_task(backend_iterator.__anext__())
                if speech_completion is None:
                    try:
                        await backend_next
                    except StopAsyncIteration:
                        backend_next = None
                        break
                else:
                    done, _ = await asyncio.wait(
                        (backend_next, speech_completion),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if speech_completion in done:
                        if speech_handle is not None and speech_handle.interrupted:
                            backend_next.cancel()
                            await asyncio.gather(backend_next, return_exceptions=True)
                            backend_next = None
                            logger.info("delegation %s interrupted", turn_id)
                            return
                        await speech_completion
                        raise RuntimeError("speech ended before the backend segment boundary")
                try:
                    text = backend_next.result()
                except StopAsyncIteration:
                    backend_next = None
                    break
                backend_next = None
                if not utterance_mode_refreshed:
                    refresh_utterance_mode()
                if text is None:
                    text = resolve_utterance_text("", final=True)
                    if await queue_speech_text(text):
                        return
                    if await finish_speech():
                        return
                    reset_utterance()
                    continue
                text = resolve_utterance_text(text)
                if await queue_speech_text(text):
                    return
            text = resolve_utterance_text("", final=True)
            if await queue_speech_text(text):
                return
            if await finish_speech():
                return
        finally:
            if backend_next is not None:
                backend_next.cancel()
                await asyncio.gather(backend_next, return_exceptions=True)
            if speech_handle is not None:
                speech_handle.interrupt()
                if speech_completion is not None:
                    await asyncio.gather(speech_completion, return_exceptions=True)
            await backend_text.aclose()

    async def _apply_voice_mode(self, content: str, *, is_error: bool = False) -> bool:
        """Apply a validated tool result to this call's STT and TTS providers."""
        if is_error:
            return False
        try:
            result = json.loads(content)
            voice_mode = result["voice_mode"]
            mode = voice_mode["mode"]
            language = voice_mode["language"]
        except (AttributeError, KeyError, TypeError, ValueError):
            return False
        if (
            not isinstance(result, dict)
            or set(result) != {"voice_mode"}
            or not isinstance(voice_mode, dict)
            or set(voice_mode) != {"mode", "language"}
            or not isinstance(mode, str)
            or mode not in {"normal", "conversation", "interpreter"}
            or not isinstance(language, str)
            or re.fullmatch(r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", language) is None
        ):
            return False

        previous_mode = self._voice_mode
        previous_language = self._voice_language
        previous_voice = self._voice_id
        previous_interpreter = previous_mode == "interpreter"
        endpointing_opts = {
            "mode": "fixed",
            "min_delay": 1.0 if mode == "interpreter" else 0.5,
            "max_delay": 5.0 if mode == "interpreter" else 3.0,
        }
        rollback_failed = False
        lookup_started = time.monotonic()
        selection = "default"
        try:
            if mode == "normal" and language == "en":
                voice_id = self._default_voice
            else:
                voice_id = self._voice_resolver.resolve(language, self._default_voice)
                if voice_id == self._default_voice:
                    selection = "fallback"
                elif self._traced_voices is not None and self._traced_voices.get(language) == voice_id:
                    selection = "reused"
                else:
                    selection = "resolved"
            lookup_ms = (time.monotonic() - lookup_started) * 1000
            self._stt_provider.update_options(
                secondary_languages=stt_secondary_languages(language)
            )
            self._scribe_commits.session_started()
            self._tts_provider.update_options(voice_id=voice_id)
            self.session.update_options(endpointing_opts=endpointing_opts)
        except Exception as error:
            logger.warning("voice mode apply failed for %s: %s", language, type(error).__name__)
            previous_endpointing_opts = {
                "mode": "fixed",
                "min_delay": 1.0 if previous_interpreter else 0.5,
                "max_delay": 5.0 if previous_interpreter else 3.0,
            }
            for provider, options in (
                (
                    self._stt_provider,
                    {"secondary_languages": stt_secondary_languages(previous_language)},
                ),
                (self._tts_provider, {"voice_id": previous_voice}),
                (self.session, {"endpointing_opts": previous_endpointing_opts}),
            ):
                try:
                    provider.update_options(**options)
                    if provider is self._stt_provider:
                        self._scribe_commits.session_started()
                except Exception as rollback_error:
                    rollback_failed = True
                    logger.error(
                        "voice mode rollback failed for %s: %s",
                        language,
                        type(rollback_error).__name__,
                    )
            if rollback_failed:
                self._voice_mode_note = (
                    f"Voice mode change to {mode}/{language} failed; previous settings "
                    "may not be fully restored."
                )
            else:
                self._voice_mode_note = (
                    f"Voice mode change to {mode}/{language} failed; remain in "
                    f"{previous_mode}/{previous_language}."
                )
            return False

        self._voice_mode = mode
        self._voice_language = language
        self._voice_id = voice_id
        self._ending_policy.set_interpreter_mode(
            mode == "interpreter", time.monotonic()
        )
        if self._traced_voices is not None:
            if voice_id != self._default_voice:
                self._traced_voices[language] = voice_id
            write_voice_trace(
                self._room_name,
                "mode",
                mode=mode,
                language=language,
                voice_id=voice_id,
                lookup_ms=lookup_ms,
                selection=selection,
            )
        return True

    async def _backend_text(
        self, question: str, turn_id: str, chat_ctx: Any
    ) -> AsyncGenerator[str | None, None]:
        sms_mode = is_sms_request(question)
        sms_declined = self._sms_consent and is_sms_decline(question)
        if self._sms_consent and (is_sms_followup(question) or sms_declined):
            sms_mode = True
        elif self._sms_consent and not sms_mode:
            self._sms_consent = False
        if is_sms_request(question):
            self._sms_consent = True
        if sms_declined:
            self._sms_consent = False

        # LiveKit omits the chat item when an interruption precedes the
        # first estimated word. Claude may still have generated a full reply.
        previous = getattr(self, "_last_speech", None)
        self._last_speech = None
        summary = ""
        if previous is not None and previous.interrupted and not previous.chat_items:
            summary = (
                "The last utterance was interrupted before any words were "
                "confirmed played. Do not assume the user heard it."
            )
        call = getattr(self, "_worker_call", None)
        owner_options = {"owner": call.owner} if call else {}
        envelope = consult_envelope(
            self._voice_card,
            summary=summary,
            last_turns=recent_turns(chat_ctx.items),
            question=question,
            **owner_options,
        )
        if self._voice_mode_note:
            envelope += "\n\n" + self._voice_mode_note
            self._voice_mode_note = None
        if call is None or call.allow_private:
            write_turn_marker(self._room_name, turn_id)
        turn = TurnStream()
        pending_sms_text: list[str | None] = []
        sms_buffer = SmsCommentaryBuffer(pending_sms_text.append) if sms_mode else None
        commentary_logged = False
        commentary_tail = ""
        saw_text = False
        end_tool_succeeded = False

        def log_first_commentary() -> None:
            nonlocal commentary_logged
            if not commentary_logged:
                logger.info("delegation %s first commentary", turn_id)
                commentary_logged = True

        timeout = WORKER_TURN_TIMEOUT if call else TIMEOUT
        try:
            async with aiohttp.ClientSession(timeout=timeout) as http:
                async with http.post(
                    f"{self._mentat_url}/v1/conversation",
                    json=turn_request(
                        self._room_name,
                        envelope,
                        voice_mode=self._voice_mode,
                        voice_language=self._voice_language,
                        **owner_options,
                    ),
                    **(call.post_options() if call else {}),
                ) as response:
                    if response.status != 200:
                        raise TurnError(f"daemon answered HTTP {response.status}")
                    done_seen = False
                    async for data in response.content.iter_any():
                        for item in turn.feed(data):
                            if isinstance(item, str):
                                saw_text = True
                                if sms_buffer is not None:
                                    sms_buffer.add(item)
                                else:
                                    commentary_tail = (commentary_tail + item)[-16:]
                                    log_first_commentary()
                                    yield item
                            elif isinstance(item, ToolStart):
                                if sms_buffer is not None:
                                    sms_buffer.tool_boundary()
                                elif commentary_tail:
                                    ending = commentary_tail.rstrip()
                                    if not re.search(r"[.!?…][\"'”’)]*$", ending):
                                        yield ". "
                                    elif ending == commentary_tail:
                                        yield " "
                                    yield None
                                    commentary_tail = ""
                            elif isinstance(item, ToolResult):
                                if item.name == SET_VOICE_MODE_TOOL:
                                    await self._apply_voice_mode(
                                        item.content, is_error=item.is_error
                                    )
                                if sms_buffer is not None:
                                    sms_buffer.tool_result(item.name, is_error=item.is_error)
                                if item.name == SEND_SMS_TOOL:
                                    self._sms_consent = False
                                if call is None:
                                    logger.info(
                                        "delegation %s: tool %s%s",
                                        turn_id,
                                        item.name,
                                        " failed" if item.is_error else "",
                                    )
                                if item.name == END_CONVERSATION_TOOL and not item.is_error:
                                    end_tool_succeeded = True
                                if item.name == END_CONVERSATION_TOOL:
                                    self._ending_policy.tool_result_seen(
                                        item.name, item.is_error, item.content
                                    )
                                else:
                                    self._ending_policy.tool_result_seen(
                                        item.name, item.is_error
                                    )
                                self._ending_changed()
                            elif isinstance(item, TurnFailure):
                                raise TurnError(item.message)
                            elif isinstance(item, TurnDone):
                                if sms_buffer is not None:
                                    sms_buffer.finish()
                                    for text in pending_sms_text:
                                        if text is None:
                                            yield None
                                        elif text:
                                            log_first_commentary()
                                            yield text
                                done_seen = True
                                break
                        if done_seen:
                            break
            if not turn.done:
                raise TurnError("stream ended without done")
            if not saw_text and not end_tool_succeeded:
                raise TurnError("turn produced no commentary")
        except asyncio.CancelledError:
            raise
        except (TurnError, aiohttp.ClientError, TimeoutError) as error:
            detail = type(error).__name__ if call else error
            logger.warning("delegation %s failed: %s", turn_id, detail)
            yield CONSULT_FAILED
            return
        self._ending_policy.turn_done(time.monotonic())
        logger.info(
            "delegation %s done: text=%s end_tool=%s; %s",
            turn_id,
            saw_text,
            end_tool_succeeded,
            self._ending_policy.describe(),
        )
        self._ending_changed()

def build_stt(
    api_key: str, keyterms: tuple[str, ...], commits: ScribeCommitController | None = None,
    *, speech: SpeechSettings | None = None,
) -> Any:
    """ElevenLabs Scribe v3 Live, English-primary, biased toward private names."""
    speech = speech or english_settings()
    return CommitSTT(
        commits=commits,
        model=speech.stt_model,
        api_key=api_key,
        language_code=speech.language,
        server_vad=STT_SERVER_VAD,
        tag_audio_events=False,
        keyterms=list(keyterms),
    )


def stt_secondary_languages(language: str) -> list[str]:
    """Scribe's language is fixed per stream, so other languages ride alongside English."""
    return [] if language == "en" else [language]


def log_turn_metrics(session: AgentSession) -> None:
    """Log the duration reported by the voice session."""

    @session.on("metrics_collected")
    def _on_metrics(event: Any) -> None:
        metrics = getattr(event, "metrics", event)
        duration = getattr(metrics, "session_duration", None)
        if duration is not None:
            logger.info("session duration %.3fs", duration)


def prewarm(proc: agents.JobProcess) -> None:
    """Load process-shared voice state before a room is assigned."""
    proc.userdata["vad"] = silero.VAD.load()
    if "MENTAT_WORKER_KEY_FILE" in os.environ:
        # Multi-owner workers must resolve the job before reading Josh's context.
        return
    private = load_private_context(os.environ.get(PRIVATE_CONTEXT_ENV))
    proc.userdata["private"] = private
    logger.info(
        "private context: about=%d words, keyterms=%d, pronunciations=%d, places=%d",
        len(private.about.split()),
        len(private.keyterms),
        len(private.pronunciations),
        len(private.places),
    )


class EarlyCaptions(io.TextOutput):
    """Publish generated text immediately while tracking playout for barge-in."""

    def __init__(self, room: io.TextOutput, playback: io.TextOutput) -> None:
        super().__init__(label="EarlyCaptions", next_in_chain=playback)
        self._room = room
        self._playback = playback

    async def capture_text(self, text: str) -> None:
        await self._playback.capture_text(text)
        await self._room.capture_text(text)

    def flush(self) -> None:
        self._playback.flush()
        self._room.flush()

    def on_attached(self) -> None:
        super().on_attached()
        self._room.on_attached()

    def on_detached(self) -> None:
        super().on_detached()
        self._room.on_detached()


def enable_early_captions(output: io.AgentOutput) -> TranscriptSynchronizer:
    # RoomIO normally puts its publisher *after* the synchronizer. Feed both
    # from the same source instead. Only the audio path supplies the estimate
    # used by AgentSession to truncate an interrupted assistant message.
    assert output.audio is not None and output.transcription is not None
    playback = TranscriptSynchronizer(
        next_in_chain_audio=output.audio, next_in_chain_text=None
    )
    output.audio = playback.audio_output
    output.transcription = EarlyCaptions(output.transcription, playback.text_output)
    return playback


async def entrypoint(ctx: JobContext) -> None:
    """Serve one room until mentatd or the close policy ends it."""
    if not phone_job(ctx.job.room.name, sys.argv[1:]):
        ctx.shutdown(reason="unsupported voice room")
        return
    call = None
    if "MENTAT_WORKER_KEY_FILE" in os.environ:
        try:
            call = await resolve_worker_call(ctx.job.room.name, os.environ["MENTAT_WORKER_KEY_FILE"])
        except Exception:
            # Errors can include request headers, response text or file paths.
            ctx.shutdown(reason="voice registration unavailable")
            return
    allow_private = call is None or call.allow_private
    scribe_commits = ScribeCommitController()
    if call is not None:
        # LiveKit assigns one job per JobProcess. Replace any prewarm value
        # before constructing STT and keep the selected context local afterwards.
        ctx.proc.userdata["private"] = (
            load_private_context(os.environ.get(PRIVATE_CONTEXT_ENV))
            if allow_private else PrivateContext()
        )
    scribe_commits.start()
    speech = phone().speech
    stt = build_stt(
        os.environ["ELEVENLABS_API_KEY"], ctx.proc.userdata["private"].keyterms, scribe_commits,
        speech=speech,
    )
    private = ctx.proc.userdata.pop("private") if call else ctx.proc.userdata["private"]
    default_voice = speech.voice_id
    tts_provider = elevenlabs.TTS(
        model=speech.tts_model,
        api_key=os.environ["ELEVENLABS_API_KEY"],
        voice_id=default_voice,
    )
    voice_resolver = VoiceResolver(os.environ.get("ELEVENLABS_API_KEY"))
    session = AgentSession(
        vad=ctx.proc.userdata["vad"],
        stt=stt,
        tts=tts.StreamAdapter(tts=tts_provider),
        turn_handling={
            "turn_detection": TurnDetector(version="v1-mini"),
            "endpointing": {"min_delay": 0.5, "max_delay": 3.0},
        },
        transcription_timeout=STT_STALL_TIMEOUT,
        use_tts_aligned_transcript=False,
    )
    record_dir = os.environ.get("MENTAT_VOICE_INPUT_RECORD_DIR")
    if not allow_private:
        record_dir = None
    voice_room_io = PreConnectRoomIO(
        agent_session=session,
        room=ctx.room,
        options=room_io.RoomOptions(
            text_output=room_io.TextOutputOptions(sync_transcription=False),
            audio_input=room_io.AudioInputOptions(
                auto_gain_control=False,
                pre_connect_audio_timeout=10.0,
            ),
        ),
        record_dir=Path(record_dir) if record_dir else None,
    )
    voice_room_io_closed = False
    playback: TranscriptSynchronizer | None = None

    async def _close_voice_room_io() -> None:
        nonlocal voice_room_io_closed
        if not voice_room_io_closed:
            try:
                try:
                    if playback is not None:
                        await playback.aclose()
                finally:
                    await voice_room_io.aclose()
            except Exception:
                logger.exception("voice RoomIO cleanup failed")
            else:
                voice_room_io_closed = True

    ctx.add_shutdown_callback(_close_voice_room_io)
    await voice_room_io.start()
    playback = enable_early_captions(session.output)
    await ctx.connect()
    if call and call.room != ctx.room.name:
        await scribe_commits.aclose()
        ctx.shutdown(reason="voice room mismatch")
        return
    instructions, voice_card = load_persona()
    owner = call.owner if call else "josh"
    instructions = owner_instructions(instructions, owner)
    voice_card = owner_instructions(voice_card, owner)
    instructions = with_private_context(instructions, private)
    # The caller's token carries call context, which the voice agent keeps for
    # the call before the first turn is handled.
    caller = await ctx.wait_for_participant()
    context = call_context(caller.attributes, private.places, datetime.now().astimezone(), owner=owner)
    if call is None:
        logger.info("%s (attributes: %s)", context, sorted(caller.attributes))
    instructions += "\n\n" + context
    ending_policy = EndingPolicy()

    log_turn_metrics(session)

    background = BackgroundAudioPlayer()
    await background.start(room=ctx.room, agent_session=session)

    timer_task: asyncio.Task[None] | None = None

    async def _wait_for_deadline(seconds: float) -> None:
        try:
            await asyncio.sleep(seconds)
        except asyncio.CancelledError:
            return
        if ending_policy.elapsed(time.monotonic()) == "close":
            logger.info("closing: window elapsed")
            session.shutdown()
        else:
            logger.info("window elapsed without close; %s", ending_policy.describe())

    def _rearm_timer() -> None:
        nonlocal timer_task
        if timer_task is not None:
            timer_task.cancel()
            timer_task = None
        remaining = ending_policy.remaining(time.monotonic())
        if remaining is not None:
            logger.info("close window armed: %.1f s left", remaining)
            timer_task = asyncio.create_task(_wait_for_deadline(remaining))

    cleanup_task: asyncio.Task[None] | None = None

    async def _delete_room() -> None:
        await ctx.delete_room()

    async def _shutdown_job() -> None:
        get_job_context().shutdown()

    agent: FrontAgent | None = None

    async def _close_audio() -> None:
        if agent is not None:
            await agent.aclose()
        await _close_voice_room_io()
        await background.aclose()

    @session.on("close")
    def _on_close(_: Any) -> None:
        nonlocal cleanup_task, timer_task
        if timer_task is not None:
            timer_task.cancel()
            timer_task = None
        if cleanup_task is None:
            logger.info("voice session closing")
            cleanup_task = asyncio.create_task(
                run_close_sequence(
                    _close_audio,
                    _delete_room,
                    _shutdown_job,
                    logger.error,
                )
            )

    async def _await_cleanup() -> None:
        if cleanup_task is not None:
            await cleanup_task

    ctx.add_shutdown_callback(_await_cleanup)

    @session.on("agent_state_changed")
    def _on_agent_state(event: Any) -> None:
        old_state = getattr(event, "old_state", None)
        new_state = getattr(event, "new_state", None)
        if new_state is not None:
            scribe_commits.agent_state(old_state, new_state)
        if new_state == "listening":
            ending_policy.agent_listening(time.monotonic())
        elif new_state in {"thinking", "speaking"}:
            ending_policy.agent_busy()
        if new_state == "speaking" and old_state != "speaking":
            ending_policy.agent_speaking()
        elif old_state == "speaking" and new_state != "speaking":
            ending_policy.agent_quiet(time.monotonic())
        logger.info("agent %s -> %s; %s", old_state, new_state, ending_policy.describe())
        _rearm_timer()

    agent = FrontAgent(
        instructions=instructions,
        voice_card=voice_card,
        room_name=ctx.room.name,
        mentat_url=os.environ.get("MENTAT_URL", DEFAULT_MENTAT_URL),
        background=background,
        ending_policy=ending_policy,
        ending_changed=_rearm_timer,
        stt=stt,
        scribe_commits=scribe_commits,
        tts_provider=tts_provider,
        default_voice=default_voice,
        voice_resolver=voice_resolver,
        worker_call=call,
    )

    @session.on("user_input_transcribed")
    def _on_user_input_transcribed(event: Any) -> None:
        if event.is_final:
            scribe_commits.close_line()

    @session.on("user_transcription_timeout")
    def _on_transcription_timeout(event: Any) -> None:
        if agent is not None:
            agent.recover_stalled_stt(event.speech_duration)

    @session.on("user_state_changed")
    def _on_user_state(event: Any) -> None:
        scribe_commits.user_state(event.new_state)
        if event.new_state == "speaking":
            ending_policy.user_spoke()
        elif event.new_state in {"listening", "away"}:
            ending_policy.user_quiet()
        logger.info(
            "user %s -> %s; %s",
            getattr(event, "old_state", None),
            event.new_state,
            ending_policy.describe(),
        )
        _rearm_timer()

    if allow_private:
        await session.start(agent=agent)
    else:
        await session.start(agent=agent, record=False)


def voice_worker_load(worker: agents.AgentServer) -> float:
    """Keep the first call available even when unrelated builds saturate the host."""
    # Keep LiveKit's moving CPU average warm. Once a call is running, normal
    # load shedding protects it from additional concurrent calls.
    load = WorkerOptions.load_fnc(worker)
    return load if worker.active_jobs else 0.0


def load_tests(loader: Any, tests: Any, pattern: str | None) -> Any:
    """Run offline worker integration tests with ``python -m unittest agent`` in voice/.

    Only unittest calls this hook. Worker startup imports no test dependencies.
    """
    import tempfile
    import unittest
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock, patch

    from request import Place

    worker = sys.modules[__name__]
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
                        self.assertEqual(payload["meta"], {
                            "surface": "voice", "user": owner, "voice_mode": "normal", "voice_language": "en",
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
            self.assertEqual(payload["session_id"], "voice-android-fixture")
            self.assertEqual(payload["meta"]["user"], "josh")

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

    tests.addTests(loader.loadTestsFromTestCase(WorkerIdentityTests))
    return tests


if __name__ == "__main__":
    agents.cli.run_app(
        WorkerOptions(
            entrypoint_fnc=entrypoint,
            prewarm_fnc=prewarm,
            load_fnc=voice_worker_load,
            host="127.0.0.1",
            port=int(os.environ.get("MENTAT_VOICE_HTTP_PORT", "8482")),
        )
    )
