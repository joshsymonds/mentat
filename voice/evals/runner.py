"""Remote scripted caller capture for isolated voice evaluations."""

from __future__ import annotations

import asyncio
import concurrent.futures
import ipaddress
import json
import math
import os
import re
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import wave
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import caller
from evals.dev_stack import (
    DevStack,
    NamedCapacityFailure,
    RemoteCommandError,
    _redact_diagnostics,
)
if TYPE_CHECKING:
    from evals.judge import Judge

from evals.report import (
    MISSING_WORD_TIMESTAMPS_FAILURE,
    NO_ANSWER_FAILURE,
    TRANSCRIPTION_FAILURE_DETAIL,
    is_transcription_failure,
    score_observations,
)
from evals.scenarios import (
    SCENARIOS,
    _expectation_sms,
    _spoken_number,
    build_turn_questions,
    judge_turn,
)

RATE = caller.RATE
FRAME_SAMPLES = caller.FRAME_SAMPLES
PARTICIPANT_DEADLINE_SECONDS = 30.0
ANSWER_CAPTURE_DEADLINE_SECONDS = caller.MAX_CAPTURE_SECONDS + 30.0
ANSWER_TRANSCRIPTION_DEADLINE_SECONDS = 30.0
ROOM_DELETE_DEADLINE_SECONDS = 60.0
REMOTE_OPERATION_DEADLINE_SECONDS = 30.0
ROOM_POLL_INTERVAL_SECONDS = 0.25
BARGE_IN_POLL_SECONDS = 0.02
# voice/caller.py's message when the agent's reply never starts before its deadline.
REPLY_NOT_STARTED_FAILURE = "agent audio response did not start before its deadline"
# voice/caller.py's messages when the agent's audio track ends before any speech is heard.
NO_REPLY_AUDIO_FAILURES = frozenset({
    "agent audio track produced no speech",
    "agent audio track produced no frames",
})
# The voice closed the room after the final scripted line's reply; a scenario without close_after_final_line_optional fails on it.
ROOM_DELETED_AFTER_FINAL_LINE_FAILURE = "room was deleted after the final scripted line was captured"
TOKEN_REQUEST_DEADLINE_SECONDS = 10.0
FAKE_PHONE_LOG = "evals/phone.jsonl"
SMS_AUDIO_SCENARIOS = frozenset({"sms-say-back-yes", "sms-correction-new-yes"})
DEFAULT_VOICE_MODEL = "chatgpt/sol-fast"
DEFAULT_CONCURRENCY = 8
_SCHEDULER_DRAIN_TIMEOUT_SECONDS = 1.0
_PROVIDER_CONCURRENCY_REFUSAL = re.compile(r"Too many concurrent requests", re.IGNORECASE)
_LOG_RECORD_START = re.compile(
    r"^ {0,20}(?:\d{2}:\d{2}:\d{2}\.\d{3}\s+)?(?:DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+(\S+)\s*(.*)$"
)
_USER_STATE_CHANGE = re.compile(r"^user \w+ -> (\w+);")
_PRECONNECT_CUT = re.compile(r"^pre-connect cut: path=(aligned|timing|none) dropped=\d+\.\d{2} s(?=\s|$)")


def _read_retained_voice_log(stack: Any) -> str | None:
    """Read this run's retained worker log; None when it is unavailable."""
    evidence_dir = getattr(stack, "retained_evidence_dir", None)
    if not isinstance(evidence_dir, Path):
        return None
    try:
        return (evidence_dir / "voice.log").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _log_records(log_text: str) -> list[tuple[str, str]]:
    """Group Rich console lines into (logger, message) records."""
    records: list[list[str]] = []
    for line in log_text.splitlines():
        start = _LOG_RECORD_START.match(line)
        if start is not None:
            records.append([start.group(1), start.group(2).strip()])
        elif records and line.strip():
            records[-1][1] = f"{records[-1][1]} {line.strip()}".strip()
    return [(logger, message) for logger, message in records]


def _phantom_final_count(stack: Any) -> int | None:
    """Count finals logged with no user speech since the previous final."""
    log_text = _read_retained_voice_log(stack)
    if log_text is None:
        return None
    speaking = False
    spoke_since_final = False
    phantoms = 0
    for logger, message in _log_records(log_text):
        if logger == "mentat.voice":
            change = _USER_STATE_CHANGE.match(message)
            if change is not None:
                speaking = change.group(1) == "speaking"
                spoke_since_final = spoke_since_final or speaking
        elif logger == "livekit.agents" and message.startswith("received user transcript"):
            if not spoke_since_final:
                phantoms += 1
            spoke_since_final = speaking
    return phantoms


def _preconnect_cut_failure(scenario_name: str, stack: Any) -> str | None:
    """Name why a first-line run's worker log lacks the aligned pre-connect cut; None when it has it."""
    log_text = _read_retained_voice_log(stack)
    if log_text is None:
        return f"{scenario_name}: no retained worker log to confirm the pre-connect cut"
    paths = []
    for logger, message in _log_records(log_text):
        if logger == "mentat.voice":
            cut = _PRECONNECT_CUT.match(message)
            if cut is not None:
                paths.append(cut.group(1))
    if "aligned" in paths:
        return None
    if not paths:
        return f"{scenario_name}: worker log has no pre-connect cut line; first line must be path=aligned"
    return f"{scenario_name}: worker log shows pre-connect cut path={paths[-1]}; first line must be path=aligned"


def _named_capacity_failures(error: BaseException | None = None, stack: Any = None) -> list[dict[str, str]]:
    """Collect typed producer evidence and this run's retained provider log."""
    found: dict[tuple[str, str], dict[str, str]] = {}
    if isinstance(error, NamedCapacityFailure):
        item = error.capacity_failure
        found[(item["source"], item["cause"])] = item
    elif isinstance(error, RemoteCommandError):
        for item in error.capacity_failures:
            found[(item["source"], item["cause"])] = item
    voice_log = _read_retained_voice_log(stack) or ""
    if _PROVIDER_CONCURRENCY_REFUSAL.search(voice_log):
        item = {
            "source": "provider session concurrency refusal",
            "cause": "provider refused a session: Too many concurrent requests",
        }
        found[(item["source"], item["cause"])] = item
    return [found[key] for key in sorted(found)]


def _retain_sms_audio(
    evidence_dir: Path,
    scenario: str,
    room_name: str,
    turn: int,
    transcript: str,
    pcm: bytes,
    sample_rate: int,
    channels: int,
) -> None:
    """Atomically retain one completed SMS turn outside the staged repository."""
    if scenario not in SMS_AUDIO_SCENARIOS:
        raise ValueError("audio retention is restricted to the SMS say-back scenarios")
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", room_name) is None:
        raise RuntimeError("SMS audio retention received an invalid room name")
    if not isinstance(pcm, bytes) or not pcm or len(pcm) % (channels * 2):
        raise RuntimeError("SMS audio retention received invalid PCM")

    evidence_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if evidence_dir.is_symlink() or not evidence_dir.is_dir():
        raise RuntimeError("SMS audio evidence directory is not a private directory")
    if evidence_dir.stat().st_mode & 0o077:
        raise RuntimeError("SMS audio evidence directory is not a private directory")
    audio_dir = evidence_dir / "sms-audio"
    audio_dir.mkdir(mode=0o700, exist_ok=True)
    if audio_dir.is_symlink() or not audio_dir.is_dir():
        raise RuntimeError("SMS audio evidence directory is not a private directory")
    os.chmod(audio_dir, 0o700)

    filename = f"{room_name}-turn-{turn:03d}.wav"
    destination = audio_dir / filename
    temporary_name = None
    try:
        with tempfile.NamedTemporaryFile(dir=audio_dir, prefix=".audio-", suffix=".tmp", delete=False) as temporary:
            temporary_name = temporary.name
        with wave.open(temporary_name, "wb") as output:
            output.setnchannels(channels)
            output.setsampwidth(2)
            output.setframerate(sample_rate)
            output.writeframes(pcm)
        os.chmod(temporary_name, 0o600)
        os.replace(temporary_name, destination)
        temporary_name = None
    finally:
        if temporary_name is not None:
            Path(temporary_name).unlink(missing_ok=True)

    metadata_path = audio_dir / "transcripts.jsonl"
    metadata = json.dumps({
        "scenario": scenario,
        "room": room_name,
        "turn": turn,
        "transcript": transcript,
        "filename": filename,
    }, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
    descriptor = os.open(
        metadata_path,
        os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    with os.fdopen(descriptor, "a", encoding="utf-8") as output:
        os.fchmod(output.fileno(), 0o600)
        output.write(metadata)
        output.flush()
        os.fsync(output.fileno())


def _atomic_private_write(destination: Path, content: bytes) -> None:
    temporary_name = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=destination.parent, prefix=".caller-", suffix=".tmp", delete=False
        ) as temporary:
            temporary_name = temporary.name
            temporary.write(content)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.chmod(temporary_name, 0o600)
        os.replace(temporary_name, destination)
        temporary_name = None
    finally:
        if temporary_name is not None:
            Path(temporary_name).unlink(missing_ok=True)


def _retain_caller_audio(
    evidence_dir: Path,
    room_name: str,
    turn: int,
    line: str,
    speech: caller.TTSResponse,
    pushed_pcm: bytes,
    pushed_frames: int,
    pushed_samples: int,
    *,
    attempt: int = 1,
    content_check_passed: bool | None = None,
) -> None:
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", room_name) is None:
        raise RuntimeError("caller audio retention received an invalid room name")
    if not isinstance(speech.pcm, bytes) or not isinstance(pushed_pcm, bytes):
        raise RuntimeError("caller audio retention received invalid PCM")
    if evidence_dir.is_symlink() or not evidence_dir.is_dir():
        raise RuntimeError("caller audio evidence directory is not a private directory")
    if evidence_dir.stat().st_mode & 0o077:
        raise RuntimeError("caller audio evidence directory is not a private directory")
    audio_dir = evidence_dir / "caller-audio"
    audio_dir.mkdir(mode=0o700, exist_ok=True)
    if audio_dir.is_symlink() or not audio_dir.is_dir():
        raise RuntimeError("caller audio evidence directory is not a private directory")
    os.chmod(audio_dir, 0o700)

    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
        raise RuntimeError("caller audio retention received an invalid attempt")
    stem = f"{room_name}-turn-{turn:03d}-attempt-{attempt:02d}"
    rendered_filename = f"{stem}-rendered.pcm"
    pushed_filename = f"{stem}-pushed.pcm"
    _atomic_private_write(audio_dir / rendered_filename, speech.pcm)
    _atomic_private_write(audio_dir / pushed_filename, pushed_pcm)
    metadata = json.dumps({
        "turn": turn,
        "line": line,
        "attempt": attempt,
        "content_check_passed": content_check_passed,
        "tts_http_status": speech.http_status,
        "tts_response_bytes": speech.response_bytes,
        "pushed_frames": pushed_frames,
        "pushed_samples": pushed_samples,
        "rendered_filename": rendered_filename,
        "pushed_filename": pushed_filename,
    }, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    _atomic_private_write(audio_dir / f"{stem}.json", metadata)


PRECONNECT_TOPIC = "lk.agent.pre-connect-audio-buffer"
PRECONNECT_SAMPLE_RATE = 48000
PRECONNECT_WRITE_BYTES = 16000


def _upsample_2x(pcm: bytes) -> bytes:
    """Double a 16-bit mono PCM rate by repeating each sample."""
    doubled = bytearray(len(pcm) * 2)
    for lane in (0, 1):
        doubled[lane::4] = pcm[lane::2]
        doubled[lane + 2 :: 4] = pcm[lane::2]
    return bytes(doubled)


OPUS_MODELS = frozenset({"claude-opus-5-5", "claude-opus-5-6"})
SUPPORTED_VOICE_MODELS = OPUS_MODELS | {DEFAULT_VOICE_MODEL, "claude-sonnet-5-5"}
SCRIPTED_TTS_TIMEOUT_PATTERN = re.compile(
    r"scripted speech synthesis for line ([1-9][0-9]*) exceeded its deadline"
)
SCRIPTED_TTS_RENDER_FAILURE_PATTERN = re.compile(
    r"scripted speech sample count mismatch for line ([1-9][0-9]*)"
)
SCRIPTED_CONTENT_FAILURE_PATTERN = re.compile(
    r"scripted speech content verification failed for line ([1-9][0-9]*)"
)
CONTENT_STOP_WORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in",
    "is", "it", "of", "on", "or", "the", "to", "was", "were", "will", "with",
})
NUMBER_WORDS = {
    "zero": "0", "oh": "0", "one": "1", "two": "2", "three": "3",
    "four": "4", "five": "5", "six": "6", "seven": "7", "eight": "8",
    "nine": "9",
}
SPOKEN_NUMBER_WORDS = frozenset({
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
    "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
    "seventeen", "eighteen", "nineteen", "twenty", "thirty", "forty", "fifty",
    "sixty", "seventy", "eighty", "ninety",
})
SPANISH_NUMBER_WORDS = {
    "cero": "0", "uno": "1", "dos": "2", "tres": "3", "cuatro": "4",
    "cinco": "5", "seis": "6", "siete": "7", "ocho": "8", "nueve": "9",
    "diez": "10", "once": "11", "doce": "12", "trece": "13", "catorce": "14",
    "quince": "15", "dieciseis": "16", "diecisiete": "17", "dieciocho": "18",
    "diecinueve": "19", "veinte": "20", "veintiuno": "21", "veintidos": "22",
    "veintitres": "23", "veinticuatro": "24", "veinticinco": "25",
    "veintiseis": "26", "veintisiete": "27", "veintiocho": "28",
    "veintinueve": "29", "treinta": "30", "cuarenta": "40", "cincuenta": "50",
    "sesenta": "60",
}
SPANISH_TENS_COMPOUND_PATTERN = re.compile(
    r"\b(treinta|cuarenta|cincuenta)\s+y\s+(uno|dos|tres|cuatro|cinco|seis|siete|ocho|nueve)\b"
)
TIME_UNIT_FORMS = {
    form: unit
    for unit, forms in {
        "minute": ("minutes", "min", "mins", "minuto", "minutos"),
        "second": ("seconds", "sec", "secs", "segundo", "segundos", "seg"),
        "hour": ("hours", "hr", "hrs", "hora", "horas"),
    }.items()
    for form in forms
}
SCRIPTED_TRANSCRIPTION_FAILURE_PATTERN = re.compile(
    r"scripted speech transcription rejected for line ([1-9][0-9]*) "
    rf"\({TRANSCRIPTION_FAILURE_DETAIL}\)"
)
PHONE_TOOL_KINDS = {
    "send_sms": "sms",
    "open_on_phone": "open",
    "list_conversations": "conversations",
    "read_conversation": "messages",
    "search_messages": "search",
    "find_places": "location",
    "navigate_to": "navigate",
    "dial": "dial",
    "set_alarm": "alarm",
    "set_timer": "timer",
    "get_location": "location",
    "get_current_location": "location",
}


class DeadlineExceeded(RuntimeError):
    """A bounded capture operation did not complete before its deadline."""


def _scripted_tts_timeout_line(message: Any) -> int | None:
    if not isinstance(message, str):
        return None
    match = SCRIPTED_TTS_TIMEOUT_PATTERN.fullmatch(message)
    return int(match.group(1)) if match is not None else None


def _scripted_tts_failure_line(message: Any) -> int | None:
    timeout_line = _scripted_tts_timeout_line(message)
    if timeout_line is not None:
        return timeout_line
    if not isinstance(message, str):
        return None
    content_match = SCRIPTED_CONTENT_FAILURE_PATTERN.fullmatch(message)
    if content_match is not None:
        return int(content_match.group(1))
    transcription_match = SCRIPTED_TRANSCRIPTION_FAILURE_PATTERN.fullmatch(message)
    if transcription_match is not None:
        return int(transcription_match.group(1))
    match = SCRIPTED_TTS_RENDER_FAILURE_PATTERN.fullmatch(message)
    if match is None:
        return None
    return int(match.group(1))


def _is_scripted_tts_timeout(message: Any) -> bool:
    return _scripted_tts_timeout_line(message) is not None


def _transcription_failure_detail(error: caller.TranscriptionError) -> str:
    if isinstance(error, caller.TranscriptionTimestampError):
        return str(error.code)
    suffix = f"; {error.code}" if error.code else ""
    return f"HTTP {error.status}{suffix}"


class PartialCaptureFailure(RuntimeError):
    """A scripted turn failed after earlier turns were captured completely."""

    def __init__(
        self,
        turns: list[dict[str, Any]],
        turn: int,
        message: str,
        speech_started_at: float | None = None,
        segments: list[dict[str, Any]] | None = None,
        *,
        line: int | None = None,
        retry_count: int | None = None,
        capacity_failure: dict[str, str] | None = None,
    ):
        super().__init__(message)
        self.turns = turns
        self.failure = {"turn": turn, "message": message}
        if speech_started_at is not None:
            self.failure["speech_started_at"] = speech_started_at
        if segments is not None:
            self.failure["segments"] = segments
        if line is not None:
            self.failure["line"] = line
        if retry_count is not None:
            self.failure["retry_count"] = retry_count
        if capacity_failure is not None:
            self.failure["capacity_failure"] = capacity_failure


@dataclass(frozen=True)
class CaptureDependencies:
    """Live services and caller primitives, injectable for offline tests."""

    api: Any
    rtc: Any
    http: Any
    tts: Callable[..., Any]
    transcribe: Callable[..., Any]
    capture_factory: Callable[..., Any]
    monotonic: Callable[[], float] = time.monotonic
    wall_time: Callable[[], float] = time.time
    sleep: Callable[[float], Any] = asyncio.sleep


def _dependencies(http: Any) -> CaptureDependencies:
    from livekit import api, rtc

    return CaptureDependencies(
        api=api,
        rtc=rtc,
        http=http,
        tts=caller._tts,
        transcribe=caller._transcribe,
        capture_factory=caller.ContinuousCapture,
    )


async def _with_deadline(awaitable: Any, timeout: float, label: str) -> Any:
    try:
        return await asyncio.wait_for(awaitable, timeout=timeout)
    except TimeoutError as error:
        raise DeadlineExceeded(f"{label} exceeded its deadline") from error


def _finite_timestamp(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuntimeError(f"{label} timestamp is missing or invalid")
    try:
        result = float(value)
    except (OverflowError, ValueError) as error:
        raise RuntimeError(f"{label} timestamp is missing or invalid") from error
    if not math.isfinite(result):
        raise RuntimeError(f"{label} timestamp is missing or invalid")
    return result


def _segment_start(segments: list[dict[str, Any]]) -> float:
    starts = []
    for segment in segments:
        if not isinstance(segment, dict):
            raise RuntimeError("transcription segment is not an object")
        start = _finite_timestamp(segment.get("start"), "transcription segment start")
        end = _finite_timestamp(segment.get("end"), "transcription segment end")
        if start < 0 or end < start:
            raise RuntimeError("transcription segment has invalid timestamp bounds")
        if not isinstance(segment.get("text"), str):
            raise RuntimeError("transcription segment has no text")
        starts.append(start)
    if not starts:
        raise RuntimeError("transcription returned no segments")
    return min(starts)


PCM_WINDOW_SECONDS = 0.020
PCM_RMS_THRESHOLD = 200


def _first_audio_after(
    answer_pcm: bytes,
    sample_rate: int,
    channels: int,
    capture_started: float,
    speech_end: float,
) -> tuple[float, bool]:
    """Find sustained agent speech from signed 16-bit little-endian PCM."""
    capture_started = _finite_timestamp(capture_started, "capture start")
    speech_end = _finite_timestamp(speech_end, "speech_end")
    if (
        not isinstance(answer_pcm, bytes)
        or isinstance(sample_rate, bool)
        or not isinstance(sample_rate, int)
        or sample_rate < 50
        or sample_rate % 50 != 0
        or isinstance(channels, bool)
        or not isinstance(channels, int)
        or channels < 1
    ):
        raise RuntimeError(NO_ANSWER_FAILURE)

    window_frames = sample_rate // 50
    window_values = window_frames * channels
    window_bytes = window_values * 2
    sample_frame_bytes = channels * 2
    if (
        window_frames < 1
        or not answer_pcm
        or len(answer_pcm) % sample_frame_bytes != 0
    ):
        raise RuntimeError(NO_ANSWER_FAILURE)

    rms_values = []
    window_count = len(answer_pcm) // window_bytes
    for window_index in range(window_count):
        offset = window_index * window_bytes
        window = answer_pcm[offset : offset + window_bytes]
        values = struct.unpack(f"<{window_values}h", window)
        rms_values.append(math.sqrt(sum(value * value for value in values) / len(values)))

    first_audio = None
    overlap = False
    run_start = None
    for index, rms in enumerate(rms_values):
        if rms >= PCM_RMS_THRESHOLD:
            if run_start is None:
                run_start = index
            continue
        if run_start is not None and index - run_start >= 2:
            run_end = index
            run_start_time = capture_started + run_start * PCM_WINDOW_SECONDS
            overlap = overlap or run_start_time < speech_end
            for qualifying_index in range(run_start, run_end):
                window_start = capture_started + qualifying_index * PCM_WINDOW_SECONDS
                if window_start >= speech_end:
                    first_audio = window_start if first_audio is None else min(first_audio, window_start)
            run_start = None
        else:
            run_start = None
    if run_start is not None and len(rms_values) - run_start >= 2:
        run_end = len(rms_values)
        run_start_time = capture_started + run_start * PCM_WINDOW_SECONDS
        overlap = overlap or run_start_time < speech_end
        for qualifying_index in range(run_start, run_end):
            window_start = capture_started + qualifying_index * PCM_WINDOW_SECONDS
            if window_start >= speech_end:
                first_audio = window_start if first_audio is None else min(first_audio, window_start)

    if first_audio is None:
        raise RuntimeError(NO_ANSWER_FAILURE)
    return first_audio, overlap


def _pcm_utterances(
    answer_pcm: bytes,
    sample_rate: int,
    channels: int,
) -> list[tuple[float, float, bytes]]:
    """Split signed 16-bit PCM at sustained speech and 300 ms quiet boundaries."""
    if (
        not isinstance(answer_pcm, bytes)
        or isinstance(sample_rate, bool)
        or not isinstance(sample_rate, int)
        or sample_rate < 50
        or sample_rate % 50 != 0
        or isinstance(channels, bool)
        or not isinstance(channels, int)
        or channels < 1
        or not answer_pcm
        or len(answer_pcm) % (channels * 2) != 0
    ):
        raise RuntimeError(NO_ANSWER_FAILURE)

    window_frames = sample_rate // 50
    window_values = window_frames * channels
    window_bytes = window_values * 2
    window_count = len(answer_pcm) // window_bytes
    rms_values = []
    for window_index in range(window_count):
        offset = window_index * window_bytes
        values = struct.unpack(f"<{window_values}h", answer_pcm[offset : offset + window_bytes])
        rms_values.append(math.sqrt(sum(value * value for value in values) / len(values)))

    ranges = []
    utterance_start = None
    speech_run_start = None
    quiet_run_start = None
    quiet_windows = round(0.300 / PCM_WINDOW_SECONDS)
    for index, rms in enumerate(rms_values):
        if rms >= PCM_RMS_THRESHOLD:
            if speech_run_start is None:
                speech_run_start = index
            quiet_run_start = None
            continue

        if utterance_start is None:
            if speech_run_start is not None and index - speech_run_start >= 2:
                utterance_start = speech_run_start
                quiet_run_start = index
            speech_run_start = None
            continue

        if quiet_run_start is None:
            quiet_run_start = index
        if index - quiet_run_start + 1 >= quiet_windows:
            ranges.append((utterance_start, quiet_run_start))
            utterance_start = None
            speech_run_start = None
            quiet_run_start = None

    if utterance_start is None and speech_run_start is not None and window_count - speech_run_start >= 2:
        utterance_start = speech_run_start
    if utterance_start is not None:
        ranges.append((utterance_start, window_count))

    return [
        (
            start * PCM_WINDOW_SECONDS,
            end * PCM_WINDOW_SECONDS,
            answer_pcm[start * window_bytes : end * window_bytes],
        )
        for start, end in ranges
    ]


def _validated_words(words: Any) -> list[dict[str, Any]]:
    if not isinstance(words, list):
        raise RuntimeError("transcription returned invalid segments")
    for word in words:
        if not isinstance(word, dict) or not isinstance(word.get("text"), str):
            raise RuntimeError("transcription segment has no text")
        for field in ("start", "end"):
            value = word.get(field)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise RuntimeError("transcription word has no timestamp")
    return words


def _window_segments(
    windows: list[tuple[float, float, bytes]], words: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Place each word in the pause window holding its midpoint, else the nearest.

    Window start and end stay the timing authority; a word only chooses a window.
    """
    window_texts: list[list[str]] = [[] for _window in windows]
    for word in words:
        midpoint = (word["start"] + word["end"]) / 2
        nearest = min(
            range(len(windows)),
            key=lambda position: max(
                windows[position][0] - midpoint, midpoint - windows[position][1], 0.0
            ),
        )
        text = word["text"].strip()
        if text:
            window_texts[nearest].append(text)
    return [
        {"start": start, "end": end, "text": " ".join(texts)}
        for (start, end, _pcm), texts in zip(windows, window_texts, strict=True)
        if texts
    ]


def _heard_after_playout(
    segments: list[dict[str, Any]], capture_started: float, speech_end: float
) -> list[dict[str, Any]]:
    """Keep the segments that start at or after the caller's playout end, in capture time.

    A segment that starts before the playout end is the interrupted reply's tail, even when
    it runs past the end, so it never counts as the caller hearing an answer.
    """
    return [
        segment for segment in segments
        if segment["start"] >= speech_end - capture_started
    ]


def _trace_text(segments: list[dict[str, Any]]) -> str:
    return " ".join(str(segment.get("text", "")).strip() for segment in segments).strip()


def _content_tokens(text: str) -> list[str]:
    normalized = "".join(
        character
        for character in unicodedata.normalize("NFKD", text)
        if not unicodedata.combining(character)
    )
    normalized = re.sub(
        r"(?<![a-z])([ap])\s*\.?\s*m\.?(?![a-z])",
        lambda match: f"{match.group(1).lower()}m",
        normalized,
        flags=re.IGNORECASE,
    )
    expanded = re.sub(r"\bi'll\b", "i will", normalized, flags=re.IGNORECASE)
    expanded = SPANISH_TENS_COMPOUND_PATTERN.sub(
        lambda match: str(
            int(SPANISH_NUMBER_WORDS[match.group(1)])
            + int(SPANISH_NUMBER_WORDS[match.group(2)])
        ),
        expanded.lower(),
    )
    matches = list(re.finditer(r"[a-z0-9]+", expanded))
    tokens = [
        SPANISH_NUMBER_WORDS.get(word, TIME_UNIT_FORMS.get(word, word))
        for word in (match.group() for match in matches)
    ]
    result = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if not token.isdigit() and token not in SPOKEN_NUMBER_WORDS and token != "oh":
            result.append(token)
            index += 1
            continue
        end = index + 1
        while end < len(tokens):
            next_token = tokens[end]
            separator = expanded[matches[end - 1].end():matches[end].start()]
            if (
                not re.fullmatch(r"[\s+().,/-]*", separator)
                or not (
                    next_token.isdigit()
                    or next_token in SPOKEN_NUMBER_WORDS
                    or next_token == "oh"
                )
            ):
                break
            end += 1
        number_run = tokens[index:end]
        if all(part.isdigit() for part in number_run):
            result.append("".join(number_run))
        elif all(part in NUMBER_WORDS or part.isdigit() for part in number_run):
            result.append("".join(NUMBER_WORDS.get(part, part) for part in number_run))
        elif all(part in SPOKEN_NUMBER_WORDS for part in number_run):
            number = _spoken_number(" ".join(number_run))
            result.append(str(number) if number is not None else " ".join(number_run))
        else:
            result.extend(NUMBER_WORDS.get(part, part) for part in number_run)
        index = end
    return result


def _collapsed_phone_digits(text: str) -> str:
    without_phone_fillers = re.sub(r"\b(?:plus|dash)\b", " ", text, flags=re.IGNORECASE)
    return "".join(
        token for token in _content_tokens(without_phone_fillers) if token.isdigit()
    )


def _one_edit_apart(left: str, right: str) -> bool:
    if abs(len(left) - len(right)) > 1:
        return False
    left_index = right_index = edits = 0
    while left_index < len(left) and right_index < len(right):
        if left[left_index] == right[right_index]:
            left_index += 1
            right_index += 1
            continue
        edits += 1
        if edits > 1:
            return False
        if len(left) > len(right):
            left_index += 1
        elif len(right) > len(left):
            right_index += 1
        else:
            left_index += 1
            right_index += 1
    edits += (len(left) - left_index) + (len(right) - right_index)
    return edits <= 1


def _words_equivalent(expected: str, observed: str) -> bool:
    expected_word = expected[:-1] if len(expected) > 3 and expected.endswith("s") else expected
    observed_word = observed[:-1] if len(observed) > 3 and observed.endswith("s") else observed
    if expected_word == observed_word:
        return True
    return (
        max(len(expected_word), len(observed_word)) >= 4
        and _one_edit_apart(expected_word, observed_word)
    )


def _matched_word_count(expected: list[str], observed: list[str]) -> int:
    remaining = list(observed)
    unmatched = []
    matched = 0
    for expected_word in expected:
        exact_index = next(
            (
                index for index, observed_word in enumerate(remaining)
                if _words_equivalent(expected_word, observed_word)
                and (
                    expected_word == observed_word
                    or (
                        expected_word.endswith("s")
                        and len(expected_word) > 3
                        and expected_word[:-1] == observed_word
                    )
                    or (
                        observed_word.endswith("s")
                        and len(observed_word) > 3
                        and observed_word[:-1] == expected_word
                    )
                )
            ),
            None,
        )
        if exact_index is None:
            unmatched.append(expected_word)
        else:
            remaining.pop(exact_index)
            matched += 1
    for expected_word in unmatched:
        fuzzy_index = next(
            (
                index for index, observed_word in enumerate(remaining)
                if _words_equivalent(expected_word, observed_word)
            ),
            None,
        )
        if fuzzy_index is not None:
            remaining.pop(fuzzy_index)
            matched += 1
    return matched


def _rendered_content_matches(line: str, segments: Any) -> bool:
    if not isinstance(segments, list):
        return False
    transcript_parts = []
    for segment in segments:
        if not isinstance(segment, dict) or not isinstance(segment.get("text"), str):
            return False
        transcript_parts.append(segment["text"])
    transcript = " ".join(transcript_parts)
    observed = _content_tokens(transcript)
    expected = _content_tokens(line)
    sms_prefix = re.match(r"^(?:text\b.*?|correction)\s*:", line, re.IGNORECASE)
    phone_match = re.match(
        r"^\s*text\s+(?P<number>\+?[0-9\s().,/-]+)\s*:",
        line,
        re.IGNORECASE,
    )
    if phone_match is not None:
        expected_phone = re.sub(r"\D", "", phone_match.group("number"))
        transcript_digits = _collapsed_phone_digits(transcript)
        if not expected_phone or expected_phone not in transcript_digits:
            return False
    else:
        content_words = [token for token in expected if token not in CONTENT_STOP_WORDS]
        observed_words = [token for token in observed if token not in CONTENT_STOP_WORDS]
        matched_words = _matched_word_count(content_words, observed_words)
        if (
            not content_words
            or matched_words / len(content_words) < 0.75
            or _matched_word_count([content_words[-1]], observed_words) != 1
        ):
            return False

    if sms_prefix is not None:
        body = line[sms_prefix.end():]
        expected_body = _content_tokens(body)
        for token in set(expected_body):
            if observed.count(token) < expected_body.count(token):
                return False
    return True


async def _room_exists(
    api_client: Any, api: Any, room_name: str, *, timeout: float = REMOTE_OPERATION_DEADLINE_SECONDS
) -> bool:
    response = await _with_deadline(
        api_client.room.list_rooms(api.ListRoomsRequest(names=[room_name])),
        timeout,
        "LiveKit room listing",
    )
    return any(room.name == room_name for room in response.rooms)


async def _wait_for_room_deletion(
    api_client: Any,
    api: Any,
    room_name: str,
    *,
    deadline: float,
    poll_interval: float,
    monotonic: Callable[[], float],
    sleep: Callable[[float], Any],
) -> float:
    while True:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise RuntimeError("room deletion was not observed before deadline")
        exists = await _room_exists(
            api_client,
            api,
            room_name,
            timeout=min(REMOTE_OPERATION_DEADLINE_SECONDS, remaining),
        )
        if not exists:
            break
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise RuntimeError("room deletion was not observed before deadline")
        try:
            await asyncio.wait_for(
                sleep(min(poll_interval, remaining)),
                timeout=min(REMOTE_OPERATION_DEADLINE_SECONDS, remaining),
            )
        except TimeoutError as error:
            raise RuntimeError("room deletion was not observed before deadline") from error
    return _finite_timestamp(monotonic(), "room deletion")


def _validated_barge_in(barge_in: dict[int, float] | None, line_count: int) -> dict[int, float]:
    """Return the barge-in turns, each a later line that starts over the previous reply."""
    validated: dict[int, float] = {}
    for turn, seconds in (barge_in or {}).items():
        if isinstance(turn, bool) or not isinstance(turn, int) or not 2 <= turn <= line_count:
            raise ValueError("barge_in must name scripted turns from 2 to the last line")
        if (
            isinstance(seconds, bool)
            or not isinstance(seconds, (int, float))
            or not math.isfinite(seconds)
            or seconds <= 0
        ):
            raise ValueError("barge_in seconds must be finite and positive")
        validated[turn] = float(seconds)
    return validated


async def capture_script(
    room_name: str,
    raw_steps: list[str],
    *,
    dependencies: CaptureDependencies,
    room_delete_deadline: float = ROOM_DELETE_DEADLINE_SECONDS,
    poll_interval: float = ROOM_POLL_INTERVAL_SECONDS,
    room_close_after: int | None = None,
    retain_sms_audio_dir: Path | None = None,
    retain_sms_audio_scenario: str | None = None,
    retain_caller_audio_dir: Path | None = None,
    preconnect_timing: tuple[float, float, float] | None = None,
    barge_in: dict[int, float] | None = None,
    reply_language: str | None = None,
) -> list[dict[str, Any]]:
    """Capture every script turn and enforce its expected room-close policy.

    With preconnect_timing=(repeat, send_lag, lead) line 1 streams live as soon as the mic is
    published, the way the Pixel's does, but from its LEAD-second sample on: the pre-connect
    buffer records the mic audio from line 1's first sample, so the line's first LEAD seconds
    reach the worker only through the buffer. The buffer records until REPEAT seconds after
    the agent subscribes to the live track, then opens its stream SEND_LAG seconds later.

    With barge_in={turn: seconds} line TURN starts that many seconds after the agent
    begins speaking its reply to line TURN-1, over the reply instead of after it; the
    line's own delay is ignored and the interrupted reply is captured up to that point.
    """
    if not raw_steps:
        raise ValueError("at least one scripted line is required")
    if not math.isfinite(room_delete_deadline) or room_delete_deadline <= 0:
        raise ValueError("room deletion deadline must be finite and positive")
    if not math.isfinite(poll_interval) or poll_interval <= 0:
        raise ValueError("room poll interval must be finite and positive")
    if room_close_after is not None and (
        isinstance(room_close_after, bool)
        or not isinstance(room_close_after, int)
        or not 1 <= room_close_after <= len(raw_steps)
    ):
        raise ValueError("room_close_after must name a scripted turn or be None")
    barge_in = _validated_barge_in(barge_in, len(raw_steps))
    if (retain_sms_audio_dir is None) != (retain_sms_audio_scenario is None):
        raise ValueError("SMS audio retention directory and scenario must be provided together")
    if retain_sms_audio_scenario is not None and retain_sms_audio_scenario not in SMS_AUDIO_SCENARIOS:
        raise ValueError("audio retention is restricted to the SMS say-back scenarios")
    steps = [
        caller.ScriptStep(
            *caller.parse_step(value),
            language=caller.parse_step_language(value),
        )
        for value in raw_steps
    ]

    api_key = os.environ["LIVEKIT_API_KEY"]
    api_secret = os.environ["LIVEKIT_API_SECRET"]
    token = os.environ.get("MENTAT_VOICE_TOKEN", "")
    token_parts = token.split(".")
    if len(token_parts) != 3 or any(not part for part in token_parts):
        raise RuntimeError("endpoint-issued voice token is missing or invalid")
    livekit_url = os.environ.get("LIVEKIT_URL", "")
    parsed_livekit_url = urlsplit(livekit_url)
    if parsed_livekit_url.scheme not in ("ws", "wss") or parsed_livekit_url.hostname is None:
        raise RuntimeError("endpoint-issued LiveKit URL is missing or invalid")

    synthesized: list[tuple[caller.TTSResponse, int, int]] = []
    for index, step in enumerate(steps):
        attempts = 0
        while attempts < 3:
            try:
                attempts += 1
                speech = await _with_deadline(
                    dependencies.tts(
                        dependencies.http,
                        step.line,
                        **({"language": step.language} if step.language != "en" else {}),
                    ),
                    REMOTE_OPERATION_DEADLINE_SECONDS,
                    "scripted speech synthesis",
                )
            except DeadlineExceeded as error:
                if str(error) != "scripted speech synthesis exceeded its deadline":
                    raise
                try:
                    if attempts >= 3:
                        raise error
                    attempts += 1
                    speech = await _with_deadline(
                        dependencies.tts(
                            dependencies.http,
                            step.line,
                            **({"language": step.language} if step.language != "en" else {}),
                        ),
                        REMOTE_OPERATION_DEADLINE_SECONDS,
                        "scripted speech synthesis",
                    )
                except DeadlineExceeded as retry_error:
                    if str(retry_error) != "scripted speech synthesis exceeded its deadline":
                        raise
                    raise PartialCaptureFailure(
                        [],
                        1,
                        f"scripted speech synthesis for line {index + 1} exceeded its deadline",
                        line=index + 1,
                        retry_count=attempts - 1,
                    ) from retry_error
            if isinstance(speech, bytes):
                speech = caller.TTSResponse(speech, None, len(speech))
            if not isinstance(speech, caller.TTSResponse):
                raise PartialCaptureFailure(
                    [], 1, f"scripted speech sample count mismatch for line {index + 1}",
                    line=index + 1, retry_count=attempts - 1,
                )
            pcm = speech.pcm
            if isinstance(pcm, bytes) and retain_caller_audio_dir is not None:
                _retain_caller_audio(
                    retain_caller_audio_dir,
                    room_name,
                    index + 1,
                    step.line,
                    speech,
                    b"",
                    0,
                    0,
                    attempt=attempts,
                    content_check_passed=None,
                )
            if not isinstance(pcm, bytes) or len(pcm) % 2:
                raise PartialCaptureFailure(
                    [], 1, f"scripted speech sample count mismatch for line {index + 1}",
                    line=index + 1, retry_count=attempts - 1,
                )
            try:
                rendered_segments = await _with_deadline(
                    dependencies.transcribe(dependencies.http, pcm, RATE, 1),
                    REMOTE_OPERATION_DEADLINE_SECONDS,
                    "scripted speech content transcription",
                )
            except caller.TranscriptionCapacityError as error:
                raise NamedCapacityFailure(
                    error.capacity_failure["source"], error.capacity_failure["cause"]
                ) from error
            except caller.TranscriptionError as error:
                if retain_caller_audio_dir is not None:
                    _retain_caller_audio(
                        retain_caller_audio_dir,
                        room_name,
                        index + 1,
                        step.line,
                        speech,
                        b"",
                        0,
                        0,
                        attempt=attempts,
                        content_check_passed=False,
                    )
                raise PartialCaptureFailure(
                    [], 1,
                    f"scripted speech transcription rejected for line {index + 1} "
                    f"({_transcription_failure_detail(error)})",
                    line=index + 1, retry_count=attempts - 1,
                ) from error
            except Exception as error:
                if retain_caller_audio_dir is not None:
                    _retain_caller_audio(
                        retain_caller_audio_dir,
                        room_name,
                        index + 1,
                        step.line,
                        speech,
                        b"",
                        0,
                        0,
                        attempt=attempts,
                        content_check_passed=False,
                    )
                raise PartialCaptureFailure(
                    [], 1,
                    f"scripted speech content verification failed for line {index + 1}",
                    line=index + 1, retry_count=attempts - 1,
                ) from error
            content_matches = _rendered_content_matches(step.line, rendered_segments)
            if retain_caller_audio_dir is not None:
                _retain_caller_audio(
                    retain_caller_audio_dir,
                    room_name,
                    index + 1,
                    step.line,
                    speech,
                    b"",
                    0,
                    0,
                    attempt=attempts,
                    content_check_passed=content_matches,
                )
            if content_matches:
                synthesized.append((speech, attempts - 1, attempts))
                break
            if attempts >= 3:
                raise PartialCaptureFailure(
                    [], 1,
                    f"scripted speech content verification failed for line {index + 1}",
                    line=index + 1, retry_count=attempts - 1,
                )

    room = dependencies.rtc.Room()
    answer_tracks: asyncio.Queue[Any] = asyncio.Queue()
    capture_end: asyncio.Event | None = None

    @room.on("track_subscribed")
    def track_subscribed(track: Any, publication: Any, participant: Any) -> None:
        if caller.is_agent_audio_track(
            participant.kind,
            track.kind,
            publication.source,
            dependencies.rtc.ParticipantKind.PARTICIPANT_KIND_AGENT,
            dependencies.rtc.TrackKind.KIND_AUDIO,
            dependencies.rtc.TrackSource.SOURCE_MICROPHONE,
        ):
            answer_tracks.put_nowait(track)

    @room.on("track_unsubscribed")
    def track_unsubscribed(track: Any, publication: Any, participant: Any) -> None:
        if capture_end is not None and caller.is_agent_audio_track(
            participant.kind,
            track.kind,
            publication.source,
            dependencies.rtc.ParticipantKind.PARTICIPANT_KIND_AGENT,
            dependencies.rtc.TrackKind.KIND_AUDIO,
            dependencies.rtc.TrackSource.SOURCE_MICROPHONE,
        ):
            capture_end.set()

    @room.on("disconnected")
    def disconnected(*_args: Any) -> None:
        if capture_end is not None:
            capture_end.set()

    api_client = dependencies.api.LiveKitAPI(livekit_url, api_key, api_secret)
    traces: list[dict[str, Any]] = []
    deletion_task: asyncio.Task[float] | None = None
    pending_finish: asyncio.Task[None] | None = None
    try:
        await _with_deadline(
            room.connect(livekit_url, token),
            REMOTE_OPERATION_DEADLINE_SECONDS,
            "LiveKit room connection",
        )
        source = dependencies.rtc.AudioSource(RATE, 1)

        local_track = dependencies.rtc.LocalAudioTrack.create_audio_track("mic", source)
        publish_options: dict[str, Any] = {
            "source": dependencies.rtc.TrackSource.SOURCE_MICROPHONE
        }
        if preconnect_timing is not None:
            publish_options["preconnect_buffer"] = True
        publication = await _with_deadline(
            room.local_participant.publish_track(
                local_track,
                dependencies.rtc.TrackPublishOptions(**publish_options),
            ),
            REMOTE_OPERATION_DEADLINE_SECONDS,
            "LiveKit microphone publication",
        )

        def agent_identity() -> str | None:
            for participant in room.remote_participants.values():
                if participant.kind == dependencies.rtc.ParticipantKind.PARTICIPANT_KIND_AGENT:
                    return participant.identity
            return None

        if preconnect_timing is None:
            participant_deadline = dependencies.monotonic() + PARTICIPANT_DEADLINE_SECONDS
            while not room.remote_participants:
                if dependencies.monotonic() >= participant_deadline:
                    raise RuntimeError(
                        "voice worker did not join the selected room before deadline"
                    )
                await _with_deadline(
                    source.capture_frame(
                        dependencies.rtc.AudioFrame(
                            bytes(FRAME_SAMPLES * 2), RATE, 1, FRAME_SAMPLES,
                        )
                    ),
                    REMOTE_OPERATION_DEADLINE_SECONDS,
                    "LiveKit participant wait audio",
                )
                await _with_deadline(
                    dependencies.sleep(0.2),
                    REMOTE_OPERATION_DEADLINE_SECONDS,
                    "voice worker join polling",
                )
            try:
                await caller.wait_for_microphone_ready(
                    publication,
                    deadline=participant_deadline,
                    monotonic=dependencies.monotonic,
                    sleep=dependencies.sleep,
                )
            except TimeoutError as error:
                raise DeadlineExceeded(str(error)) from error

        async def send_preconnect_buffer(
            speech: caller.TTSResponse, started: float, sent: asyncio.Event,
            timing: tuple[float, float, float],
        ) -> float:
            """Send the mic audio from line 1's first sample to REPEAT seconds past subscription.

            Like the phone, the buffer stops recording REPEAT seconds after the agent subscribes
            to the live track, and its stream opens SEND_LAG seconds after that. The buffer
            also holds the LEAD seconds the live track starts in, so it runs from the line's
            first sample to LEAD plus the live time elapsed at recording stop. Mic audio past
            the end of the line is silence. Returns the buffer's seconds.
            """
            repeat_seconds, send_lag_seconds, lead_seconds = timing
            deadline = dependencies.monotonic() + PARTICIPANT_DEADLINE_SECONDS
            while agent_identity() is None:
                if dependencies.monotonic() >= deadline:
                    raise RuntimeError("voice worker did not join the selected room before deadline")
                await _with_deadline(
                    dependencies.sleep(0.2),
                    REMOTE_OPERATION_DEADLINE_SECONDS,
                    "voice worker join polling",
                )
            try:
                await asyncio.wait_for(
                    publication.wait_for_subscription(),
                    timeout=deadline - dependencies.monotonic(),
                )
            except TimeoutError as error:
                raise DeadlineExceeded(
                    "caller microphone subscription exceeded its deadline"
                ) from error
            await _with_deadline(
                dependencies.sleep(repeat_seconds),
                REMOTE_OPERATION_DEADLINE_SECONDS,
                "pre-connect repeat",
            )
            lead_samples = round(lead_seconds * RATE)
            samples = lead_samples + round((dependencies.monotonic() - started) * RATE)
            mic = speech.pcm[: samples * 2].ljust(samples * 2, b"\x00")
            await _with_deadline(
                dependencies.sleep(send_lag_seconds),
                REMOTE_OPERATION_DEADLINE_SECONDS,
                "pre-connect send lag",
            )
            identity = agent_identity()
            if identity is None:
                raise RuntimeError("voice worker left the room before the pre-connect buffer")
            writer = await _with_deadline(
                room.local_participant.stream_bytes(
                    "preconnect",
                    mime_type="audio/pcm",
                    topic=PRECONNECT_TOPIC,
                    destination_identities=[identity],
                    attributes={
                        "trackId": publication.sid,
                        "sampleRate": str(PRECONNECT_SAMPLE_RATE),
                        "channels": "1",
                    },
                ),
                REMOTE_OPERATION_DEADLINE_SECONDS,
                "pre-connect buffer stream open",
            )
            buffered = _upsample_2x(mic)
            for offset in range(0, len(buffered), PRECONNECT_WRITE_BYTES):
                await _with_deadline(
                    writer.write(buffered[offset : offset + PRECONNECT_WRITE_BYTES]),
                    REMOTE_OPERATION_DEADLINE_SECONDS,
                    "pre-connect buffer write",
                )
            await _with_deadline(
                writer.aclose(),
                REMOTE_OPERATION_DEADLINE_SECONDS,
                "pre-connect buffer close",
            )
            sent.set()
            return samples / RATE

        async def push(
            speech: caller.TTSResponse, step: caller.ScriptStep, line_number: int,
            attempt: int, skip_samples: int = 0,
        ) -> None:
            pcm = speech.pcm[skip_samples * 2 :]
            rendered_samples = len(pcm) // 2
            pushed_pcm = bytearray()
            pushed_frames = 0
            pushed_samples = 0
            try:
                for offset in range(0, len(pcm), FRAME_SAMPLES * 2):
                    chunk = pcm[offset : offset + FRAME_SAMPLES * 2]
                    frame_samples = len(chunk) // 2
                    await _with_deadline(
                        source.capture_frame(
                            dependencies.rtc.AudioFrame(chunk, RATE, 1, frame_samples)
                        ),
                        REMOTE_OPERATION_DEADLINE_SECONDS,
                        "LiveKit speech audio playout",
                    )
                    pushed_pcm.extend(chunk)
                    pushed_frames += 1
                    pushed_samples += frame_samples
            finally:
                if retain_caller_audio_dir is not None:
                    _retain_caller_audio(
                        retain_caller_audio_dir,
                        room_name,
                        line_number,
                        step.line,
                        speech,
                        bytes(pushed_pcm),
                        pushed_frames,
                        pushed_samples,
                        attempt=attempt,
                        content_check_passed=True,
                    )
            if pushed_samples != rendered_samples:
                raise PartialCaptureFailure(
                    traces,
                    line_number,
                    f"scripted speech sample count mismatch for line {line_number}",
                )

        async def measure_playout_end() -> tuple[float, float, float]:
            speech_end = _finite_timestamp(
                await _with_deadline(
                    caller._speech_end_after_playout(source),
                    REMOTE_OPERATION_DEADLINE_SECONDS,
                    "speech playout completion",
                ),
                "speech_end",
            )
            paired_monotonic = _finite_timestamp(
                dependencies.monotonic(), "paired monotonic speech end"
            )
            paired_wall_time = _finite_timestamp(
                dependencies.wall_time(), "paired wall speech end"
            )
            return speech_end, paired_monotonic, paired_wall_time

        async def push_with_preconnect_buffer(
            speech: caller.TTSResponse, step: caller.ScriptStep, line_number: int,
            attempt: int, timing: tuple[float, float, float],
        ) -> tuple[float, tuple[float, float, float]]:
            """Stream line 1 live from its LEAD-second sample while its pre-connect buffer is sent.

            Like the phone, the live track carries the line and then silence until the buffer
            has been sent, so the worker hears the buffer and the live head in the order it
            expects. The live track omits the line's first LEAD seconds, which only the buffer
            carries. Returns the buffer's seconds and line 1's playout end. A failure on either
            side cancels the other before the capture fails.
            """
            sent = asyncio.Event()
            started = dependencies.monotonic()

            async def stream_live() -> tuple[float, float, float]:
                await push(speech, step, line_number, attempt, round(timing[2] * RATE))
                playout = await measure_playout_end()
                while not sent.is_set():
                    await _with_deadline(
                        source.capture_frame(
                            dependencies.rtc.AudioFrame(silence, RATE, 1, FRAME_SAMPLES)
                        ),
                        REMOTE_OPERATION_DEADLINE_SECONDS,
                        "LiveKit silence playout",
                    )
                return playout

            live = asyncio.ensure_future(stream_live())
            buffer = asyncio.ensure_future(send_preconnect_buffer(speech, started, sent, timing))
            try:
                playout, buffer_seconds = await asyncio.gather(live, buffer)
            except BaseException:
                live.cancel()
                buffer.cancel()
                await asyncio.gather(live, buffer, return_exceptions=True)
                raise
            return buffer_seconds, playout

        silence = bytes(FRAME_SAMPLES * 2)

        async def quiet(seconds: float) -> None:
            deadline = dependencies.monotonic() + seconds
            while dependencies.monotonic() < deadline:
                await _with_deadline(
                    source.capture_frame(
                        dependencies.rtc.AudioFrame(silence, RATE, 1, FRAME_SAMPLES)
                    ),
                    REMOTE_OPERATION_DEADLINE_SECONDS,
                    "LiveKit silence playout",
                )
                await _with_deadline(
                    dependencies.sleep(min(0.01, max(0.0, deadline - dependencies.monotonic()))),
                    REMOTE_OPERATION_DEADLINE_SECONDS,
                    "silence timing",
                )

        async def hold_for_barge_in(capture: Any, seconds: float) -> None:
            """Keep the mic quiet until SECONDS after the reply starts, then end its capture."""
            voice = asyncio.ensure_future(capture.wait_for_voice())
            deadline = dependencies.monotonic() + ANSWER_CAPTURE_DEADLINE_SECONDS
            try:
                while not voice.done():
                    if dependencies.monotonic() >= deadline:
                        raise RuntimeError("agent audio capture exceeded its deadline")
                    await quiet(BARGE_IN_POLL_SECONDS)
                onset = _finite_timestamp(voice.result(), "reply onset")
            finally:
                voice.cancel()
            await quiet(onset + seconds - dependencies.monotonic())
            capture.stop()

        async def finish_turn(
            index: int,
            step: caller.ScriptStep,
            retry_count: int,
            preconnect: dict[str, float] | None,
            barge_after: float | None,
            speech_started_at: float,
            speech_end: float,
            speech_end_wall: float,
            answer: tuple[bytes, int, int, float],
            after: asyncio.Task[None] | None,
        ) -> None:
            if after is not None:
                await after
            answer_pcm, sample_rate, channels, capture_started = answer
            capture_started = _finite_timestamp(capture_started, "capture start")
            try:
                first_audio, overlap = _first_audio_after(
                    answer_pcm, sample_rate, channels, capture_started, speech_end
                )
            except RuntimeError as error:
                if str(error) == NO_ANSWER_FAILURE:
                    raise PartialCaptureFailure(
                        traces,
                        index + 1,
                        str(error),
                        speech_started_at=speech_started_at,
                    ) from error
                raise
            utterances = _pcm_utterances(answer_pcm, sample_rate, channels)
            raw_segments = []
            segments = []
            transcription_failure: caller.TranscriptionError | None = None
            if (
                not math.isfinite(ANSWER_TRANSCRIPTION_DEADLINE_SECONDS)
                or ANSWER_TRANSCRIPTION_DEADLINE_SECONDS <= 0
            ):
                raise RuntimeError("answer transcription deadline must be finite and positive")
            transcription_deadline = (
                dependencies.monotonic() + ANSWER_TRANSCRIPTION_DEADLINE_SECONDS
            )
            transcribe_options = {} if reply_language is None else {"language_code": reply_language}

            async def transcribe_by_deadline(clip: bytes) -> list[dict[str, Any]] | None:
                """Words for CLIP, or None when the turn's transcription deadline passes first."""
                transcription_task = asyncio.create_task(
                    dependencies.transcribe(
                        dependencies.http, clip, sample_rate, channels, **transcribe_options
                    )
                )
                remaining = transcription_deadline - dependencies.monotonic()
                if remaining > 0:
                    _done, pending = await asyncio.wait(
                        {transcription_task},
                        timeout=remaining,
                        return_when=asyncio.ALL_COMPLETED,
                    )
                else:
                    pending = {transcription_task}
                if pending:
                    transcription_task.cancel()
                    await asyncio.gather(transcription_task, return_exceptions=True)
                    return None
                return transcription_task.result()

            transcription_overdue = False
            try:
                if utterances:
                    words = await transcribe_by_deadline(answer_pcm)
                    if words is None:
                        transcription_overdue = True
                    else:
                        raw_segments = _validated_words(words)
                        segments = _window_segments(utterances, raw_segments)
                        if barge_after is not None and not _heard_after_playout(
                            segments, capture_started, speech_end
                        ):
                            # The whole clip missed the reply, so transcribe the audio from the
                            # playout end on and place its words on the whole clip's timeline.
                            playout_frame = max(
                                0, math.ceil((speech_end - capture_started) * sample_rate)
                            )
                            playout_words = await transcribe_by_deadline(
                                answer_pcm[playout_frame * channels * 2 :]
                            )
                            if playout_words is None:
                                transcription_overdue = True
                            else:
                                playout_offset = playout_frame / sample_rate
                                raw_segments = [
                                    *raw_segments,
                                    *(
                                        {
                                            **word,
                                            "start": word["start"] + playout_offset,
                                            "end": word["end"] + playout_offset,
                                        }
                                        for word in _validated_words(playout_words)
                                    ),
                                ]
                                segments = _window_segments(utterances, raw_segments)
            except caller.TranscriptionError as error:
                transcription_failure = error
            finally:
                if retain_sms_audio_dir is not None and retain_sms_audio_scenario is not None:
                    _retain_sms_audio(
                        retain_sms_audio_dir,
                        retain_sms_audio_scenario,
                        room_name,
                        index + 1,
                        _trace_text(segments),
                        answer_pcm,
                        sample_rate,
                        channels,
                    )
            if transcription_failure is not None:
                error = transcription_failure
                failure = PartialCaptureFailure(
                    traces,
                    index + 1,
                    f"Transcription rejected reply clip ({_transcription_failure_detail(error)})",
                    speech_started_at=speech_started_at,
                    segments=(
                        [{
                            "start": 0.0,
                            "end": len(answer_pcm) / (sample_rate * channels * 2),
                            "text": error.text,
                        }]
                        if isinstance(error, caller.TranscriptionTimestampError)
                        else None
                    ),
                    capacity_failure=(
                        error.capacity_failure
                        if isinstance(error, caller.TranscriptionCapacityError)
                        else None
                    ),
                )
                raise failure from error
            if transcription_overdue:
                raise PartialCaptureFailure(
                    traces,
                    index + 1,
                    "answer transcription exceeded its deadline",
                    speech_started_at=speech_started_at,
                )
            if barge_after is not None:
                segments = _heard_after_playout(segments, capture_started, speech_end)
            if not segments:
                raise PartialCaptureFailure(
                    traces,
                    index + 1,
                    NO_ANSWER_FAILURE,
                    speech_started_at=speech_started_at,
                    segments=raw_segments or None,
                )
            transcript = _trace_text(segments)
            trace = {
                "turn": index + 1,
                "room": room_name,
                "line": step.line,
                "script_line": index + 1,
                "tts_retry_count": retry_count,
                "transcript": transcript,
                "speech_started_at": speech_started_at,
                "speech_end": speech_end,
                "speech_end_wall": speech_end_wall,
                "capture_started": capture_started,
                "first_audio": first_audio,
                "overlap": overlap,
                "segments": segments,
                "raw_segments": raw_segments,
                "room_deleted": None,
            }
            if preconnect is not None:
                trace["preconnect"] = preconnect
            if barge_after is not None:
                trace["barge_in_after"] = barge_after
            traces.append(trace)

            if room_close_after == index + 1:
                if deletion_task is None:
                    raise RuntimeError("room deletion observer was not started")
                try:
                    trace["room_deleted"] = await deletion_task
                except RuntimeError as error:
                    if str(error) == "room deletion was not observed before deadline":
                        raise PartialCaptureFailure(
                            traces,
                            index + 1,
                            str(error),
                        ) from error
                    raise
                if trace["room_deleted"] < speech_end:
                    raise RuntimeError("room deletion timestamp precedes speech end")
                if index < len(steps) - 1:
                    raise PartialCaptureFailure(
                        traces,
                        index + 2,
                        "room was deleted before all scripted lines were captured",
                    )
            elif not await _room_exists(api_client, dependencies.api, room_name):
                if index < len(steps) - 1:
                    raise PartialCaptureFailure(
                        traces,
                        index + 2,
                        "room was deleted before all scripted lines were captured",
                    )
                raise PartialCaptureFailure(
                    traces,
                    index + 1,
                    ROOM_DELETED_AFTER_FINAL_LINE_FAILURE,
                )

        async def await_reply(index: int, speech_started_at: float, reply: Awaitable[Any]) -> Any:
            """Await turn INDEX + 1's reply, failing that turn if the agent never starts it.

            In a barge-in run, an agent audio track that ends without speech is also a reply
            that never started.
            """
            try:
                return await reply
            except RuntimeError as error:
                never_started = str(error) == REPLY_NOT_STARTED_FAILURE or (
                    bool(barge_in) and str(error) in NO_REPLY_AUDIO_FAILURES
                )
                if not never_started:
                    raise
                if pending_finish is not None:
                    await pending_finish
                raise PartialCaptureFailure(
                    traces,
                    index + 1,
                    REPLY_NOT_STARTED_FAILURE,
                    speech_started_at=speech_started_at,
                ) from error

        for index, (step, rendered) in enumerate(zip(steps, synthesized, strict=True)):
            speech, retry_count, attempt = rendered
            barge_after = barge_in.get(index + 1)
            if barge_after is None:
                await quiet(step.delay)
            capture_end = asyncio.Event()
            capture = dependencies.capture_factory(answer_tracks, capture_end)
            await _with_deadline(
                capture.start(),
                REMOTE_OPERATION_DEADLINE_SECONDS,
                "continuous answer capture start",
            )
            preconnect: dict[str, float] | None = None
            speech_started_at = time.time()
            if preconnect_timing is not None and index == 0:
                buffer_seconds, playout = await push_with_preconnect_buffer(
                    speech, step, index + 1, attempt, preconnect_timing,
                )
                preconnect = {
                    "buffer_seconds": buffer_seconds,
                    "repeat_seconds": preconnect_timing[0],
                    "send_lag_seconds": preconnect_timing[1],
                    "lead_seconds": preconnect_timing[2],
                }
            else:
                await push(speech, step, index + 1, attempt)
                playout = await measure_playout_end()
            speech_end, paired_monotonic, paired_wall_time = playout
            speech_end_wall = _finite_timestamp(
                paired_wall_time + speech_end - paired_monotonic,
                "speech_end_wall",
            )
            if room_close_after == index + 1:
                deletion_task = asyncio.create_task(
                    _wait_for_room_deletion(
                        api_client,
                        dependencies.api,
                        room_name,
                        deadline=speech_end + room_delete_deadline,
                        poll_interval=poll_interval,
                        monotonic=dependencies.monotonic,
                        sleep=dependencies.sleep,
                    )
                )
            next_barge_after = barge_in.get(index + 2)
            if next_barge_after is not None:
                await await_reply(
                    index, speech_started_at, hold_for_barge_in(capture, next_barge_after)
                )
            try:
                answer = await await_reply(
                    index,
                    speech_started_at,
                    asyncio.wait_for(capture.result(), timeout=ANSWER_CAPTURE_DEADLINE_SECONDS),
                )
            except TimeoutError as error:
                raise RuntimeError("agent audio capture exceeded its deadline") from error
            turn = finish_turn(
                index, step, retry_count, preconnect, barge_after,
                speech_started_at, speech_end, speech_end_wall, answer, pending_finish,
            )
            if next_barge_after is None:
                await turn
            else:
                pending_finish = asyncio.create_task(turn)
        return traces
    finally:
        if pending_finish is not None:
            if not pending_finish.done():
                pending_finish.cancel()
                try:
                    await pending_finish
                except asyncio.CancelledError:
                    pass
            elif not pending_finish.cancelled():
                pending_finish.exception()
        if deletion_task is not None:
            if not deletion_task.done():
                deletion_task.cancel()
                try:
                    await deletion_task
                except asyncio.CancelledError:
                    pass
            elif not deletion_task.cancelled():
                deletion_task.exception()
        try:
            await _with_deadline(
                room.disconnect(),
                REMOTE_OPERATION_DEADLINE_SECONDS,
                "LiveKit room disconnect",
            )
        finally:
            close = getattr(api_client, "aclose", None)
            if close is not None:
                await _with_deadline(
                    close(),
                    REMOTE_OPERATION_DEADLINE_SECONDS,
                    "LiveKit API client close",
                )


def _json_lines(text: str, label: str) -> list[dict[str, Any]]:
    if not isinstance(text, str):
        raise RuntimeError(f"{label} log is missing or invalid")
    if not text.strip():
        if label in {"fake phone", "delegation marker"}:
            return []
        raise RuntimeError(f"{label} log is missing or empty")
    records = []
    for index, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            raise RuntimeError(f"{label} log contains an empty line at {index}")
        try:
            value = json.loads(line)
        except json.JSONDecodeError as error:
            raise RuntimeError(f"{label} log contains malformed JSON at line {index}") from error
        if not isinstance(value, dict):
            raise RuntimeError(f"{label} log line {index} is not an object")
        records.append(value)
    return records


def _requested_voice_model() -> str:
    model = os.environ.get("MENTAT_VOICE_MODEL", DEFAULT_VOICE_MODEL)
    if model not in SUPPORTED_VOICE_MODELS:
        raise RuntimeError(f"unsupported requested voice model: {model!r}")
    return model


def _eval_delegations(marker_log: str, room_name: str) -> list[dict[str, Any]]:
    records = _json_lines(marker_log, "delegation marker")
    delegations = []
    seen_ids = set()
    for line_number, marker in enumerate(records, 1):
        if set(marker) != {"room", "id", "created_at"}:
            raise RuntimeError(f"delegation marker line {line_number} has an invalid shape")
        marker_room = marker.get("room")
        if not isinstance(marker_room, str) or not marker_room:
            raise RuntimeError(f"delegation marker line {line_number} has an invalid room")
        delegation_id = marker.get("id")
        if not isinstance(delegation_id, str) or not delegation_id:
            raise RuntimeError(f"delegation marker line {line_number} has an invalid id")
        created_at = _finite_timestamp(marker.get("created_at"), "delegation creation")
        if marker_room != room_name:
            continue
        if delegation_id in seen_ids:
            raise RuntimeError("delegation marker file has a missing or repeated delegation id")
        if delegations and created_at <= delegations[-1]["created_at"]:
            raise RuntimeError("delegation marker timestamps are ambiguous or out of order")
        seen_ids.add(delegation_id)
        delegations.append({"id": delegation_id, "created_at": created_at})
    return delegations


def _attribute_model_calls(
    traces: list[dict[str, Any]],
    marker_log: str,
    room_name: str,
    recorded_turns: list[dict[str, Any]],
    *,
    partial_capture: bool = False,
    failure_started_at: float | None = None,
    failure_turn: int | None = None,
    unattributed_model_calls: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    all_delegations = _eval_delegations(marker_log, room_name)
    starts = []
    for index, trace in enumerate(traces, 1):
        if not isinstance(trace, dict) or trace.get("turn") != index:
            raise RuntimeError(f"captured turn {index} has invalid turn identity")
        started_at = _finite_timestamp(trace.get("speech_started_at"), "caller speech start")
        if starts and started_at <= starts[-1]:
            raise RuntimeError("captured caller speech start timestamps are ambiguous or out of order")
        starts.append(started_at)
        trace["model_calls"] = []
    if failure_started_at is not None:
        failure_started_at = _finite_timestamp(
            failure_started_at, "failed caller speech start"
        )
        if starts and failure_started_at <= starts[-1]:
            raise RuntimeError("partial failure speech start is ambiguous or out of order")

    start_boundary = starts[0] if starts else failure_started_at
    delegations = [
        marker
        for marker in all_delegations
        if start_boundary is not None and marker["created_at"] >= start_boundary
    ]
    aligned_turns = []
    for recorded in recorded_turns:
        if not isinstance(recorded, dict):
            raise RuntimeError("recorded SDK result has invalid model-call evidence")
        skipped_results = recorded.get("skipped_execution_errors_before", 0)
        if (
            isinstance(skipped_results, bool)
            or not isinstance(skipped_results, int)
            or skipped_results < 0
        ):
            raise RuntimeError("recorded SDK result has invalid skipped-result evidence")
        aligned_turns.extend([None] * skipped_results)
        aligned_turns.append(recorded)
    if len(delegations) != len(aligned_turns):
        raise RuntimeError("delegation and SDK result counts differ")

    for delegation, recorded in zip(delegations, aligned_turns, strict=True):
        created_at = delegation["created_at"]
        if recorded is None:
            recorded = {"model_calls": [], "phone_tools": []}
        if created_at in starts:
            raise RuntimeError("ambiguous delegation timestamp coincides with caller speech start")
        model_calls = recorded.get("model_calls") if isinstance(recorded, dict) else None
        if not isinstance(model_calls, list):
            raise RuntimeError("recorded SDK result has invalid model-call evidence")
        if not starts:
            if partial_capture:
                continue
            raise RuntimeError("no captured turn precedes delegation")
        if partial_capture:
            turn_index = next(
                (
                    index
                    for index in range(len(starts) - 1, -1, -1)
                    if starts[index] < created_at
                    and (
                        (index + 1 < len(starts) and created_at < starts[index + 1])
                        or (index + 1 == len(starts) and (
                            failure_started_at is None or created_at < failure_started_at
                        ))
                    )
                ),
                None,
            )
            if turn_index is None:
                if failure_started_at is not None and created_at >= failure_started_at:
                    if model_calls or recorded.get("phone_tools", []):
                        if (
                            isinstance(failure_turn, bool)
                            or not isinstance(failure_turn, int)
                            or failure_turn != len(starts) + 1
                        ):
                            raise RuntimeError("failed-turn SDK evidence has no valid turn attribution")
                    if model_calls:
                        if unattributed_model_calls is None:
                            raise RuntimeError("failed-turn model calls have no provenance destination")
                        for call in model_calls:
                            if not isinstance(call, dict):
                                raise RuntimeError("recorded SDK result has invalid model-call evidence")
                            unattributed_model_calls.append({**call, "turn": failure_turn})
                    for tool in recorded.get("phone_tools", []):
                        if not isinstance(tool, dict):
                            raise RuntimeError("recorded SDK result has invalid phone-tool evidence")
                        tool["turn"] = failure_turn
                    continue
                raise RuntimeError("no captured turn precedes delegation")
        else:
            turn_index = next(
                (index for index in range(len(starts) - 1, -1, -1) if starts[index] < created_at),
                None,
            )
            if turn_index is None:
                raise RuntimeError("no captured turn precedes delegation")
        traces[turn_index]["model_calls"].extend(model_calls)
        for tool in recorded.get("phone_tools", []):
            tool["turn"] = turn_index + 1
    return traces


def _recorded_turns(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    turns: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = []
    skipped_since_success = 0
    skipped_total = 0
    for message_index, message in enumerate(messages):
        current.append(message)
        if message.get("type") != "result":
            continue
        calls = []
        tools = []
        for raw in current:
            if raw.get("type") == "stream_event":
                event = raw.get("event")
                if isinstance(event, dict) and event.get("type") == "message_start":
                    started = event.get("message")
                    if not isinstance(started, dict):
                        raise RuntimeError("recorded message_start has no message object")
                    model = started.get("model")
                    message_id = started.get("id")
                    if not isinstance(message_id, str) or not message_id:
                        raise RuntimeError("recorded message_start has no finite model-call evidence")
                    usage = started.get("usage")
                    calls.append({
                        "id": message_id,
                        "model": model if isinstance(model, str) and model else None,
                        "service_tier": usage.get("service_tier") if isinstance(usage, dict) else None,
                    })
            if raw.get("type") == "assistant":
                assistant_message = raw.get("message")
                blocks = assistant_message.get("content") if isinstance(assistant_message, dict) else None
                if not isinstance(blocks, list):
                    raise RuntimeError("recorded assistant message has no content blocks")
                for block in blocks:
                    if not isinstance(block, dict) or block.get("type") != "tool_use":
                        continue
                    name = block.get("name")
                    arguments = block.get("input")
                    if not isinstance(name, str) or not isinstance(arguments, dict):
                        raise RuntimeError("recorded tool use has invalid name or arguments")
                    tool_kind = PHONE_TOOL_KINDS.get(name.rsplit("__", 1)[-1])
                    if tool_kind is not None:
                        tools.append({
                            "turn": len(turns) + skipped_total + 1,
                            "name": name,
                            "kind": tool_kind,
                            "input": arguments,
                        })
        if not calls:
            later_model_call_result = False
            later_result_has_start = False
            if (
                message.get("subtype") == "error_during_execution"
                and message.get("is_error") is True
            ):
                for later in messages[message_index + 1:]:
                    if later.get("type") == "stream_event":
                        event = later.get("event")
                        if isinstance(event, dict) and event.get("type") == "message_start":
                            later_result_has_start = True
                    if later.get("type") == "result":
                        if later_result_has_start:
                            later_model_call_result = True
                            break
                        later_result_has_start = False
            if later_model_call_result:
                skipped_since_success += 1
                skipped_total += 1
                current = []
                continue
            raise RuntimeError("recorded assistant result has no message_start model-call evidence")
        result_usage = message.get("usage")
        result_usage = result_usage if isinstance(result_usage, dict) else {}
        for call in calls:
            call["speed"] = result_usage.get("speed")
            call["result_service_tier"] = result_usage.get("service_tier")
            if "fast_mode_state" in message:
                call["fast_mode_state"] = message["fast_mode_state"]
        recorded = {"model_calls": calls, "phone_tools": tools}
        if skipped_since_success:
            recorded["skipped_execution_errors_before"] = skipped_since_success
            skipped_since_success = 0
        turns.append(recorded)
        current = []
    if any(
        item.get("type") in ("assistant", "user")
        or (item.get("type") == "stream_event" and isinstance(item.get("event"), dict)
            and item["event"].get("type") == "message_start")
        for item in current
    ):
        raise RuntimeError("recorded SDK turn is missing its top-level result boundary")
    return turns


def _model_call_provenance(
    call: dict[str, Any], requested_model: str
) -> dict[str, Any]:
    evidence = {
        "id": call.get("id"),
        "requested_model": requested_model,
        "observed_model": call.get("model"),
        "service_tier": call.get("service_tier"),
        "result_service_tier": call.get("result_service_tier"),
        "speed": call.get("speed"),
        "fast_mode_state": call.get("fast_mode_state"),
    }
    failures = []
    observed_model = evidence["observed_model"]
    model_matches = observed_model == requested_model
    if requested_model == "chatgpt/sol-fast":
        model_matches = model_matches or observed_model == "gpt-6-sol"
    elif requested_model in SUPPORTED_VOICE_MODELS and isinstance(observed_model, str):
        model_matches = model_matches or re.fullmatch(
            rf"{re.escape(requested_model)}-[0-9]{{8}}", observed_model
        ) is not None
    if not isinstance(observed_model, str) or not observed_model:
        failures.append(f"observed model is unproven (requested {requested_model})")
    elif not model_matches:
        failures.append(
            f"requested model {requested_model} but observed {observed_model}"
        )
    if evidence["result_service_tier"] != "standard":
        failures.append(
            f"result usage service tier is unproven or nonstandard: "
            f"{evidence['result_service_tier']!r}"
        )
    if requested_model in OPUS_MODELS:
        if evidence["service_tier"] != "standard":
            failures.append(
                f"message_start service tier is unproven or nonstandard: "
                f"{evidence['service_tier']!r}"
            )
        if evidence["speed"] != "standard":
            failures.append(
                f"result usage speed is unproven or nonstandard: {evidence['speed']!r}"
            )
        if evidence["fast_mode_state"] != "off":
            failures.append(
                f"fast mode is unproven or enabled: {evidence['fast_mode_state']!r}"
            )
    elif requested_model == "claude-sonnet-5-5":
        if evidence["service_tier"] != "standard":
            failures.append(
                f"message_start service tier is unproven or nonstandard: "
                f"{evidence['service_tier']!r}"
            )
        if evidence["speed"] != "standard":
            failures.append(
                f"result usage speed is unproven or nonstandard: {evidence['speed']!r}"
            )
        if "fast_mode_state" in call and evidence["fast_mode_state"] != "off":
            failures.append(
                f"fast mode is unproven or enabled: {evidence['fast_mode_state']!r}"
            )
    elif evidence["service_tier"] not in (None, "standard"):
        failures.append(
            f"message_start service tier is nonstandard: {evidence['service_tier']!r}"
        )
    evidence["failures"] = failures
    return evidence


def _add_model_provenance(
    report: dict[str, Any], observations: dict[str, Any], requested_model: str
) -> None:
    observation_cases = observations.get("cases")
    if not isinstance(observation_cases, list):
        return
    for case_index, case_report in enumerate(report.get("cases", [])):
        if case_index >= len(observation_cases):
            continue
        case_observation = observation_cases[case_index]
        if not isinstance(case_observation, dict):
            continue
        runs = case_observation.get("runs")
        if not isinstance(runs, list):
            continue
        for run_index, run in enumerate(runs):
            if not isinstance(run, dict):
                continue
            run_turns = run.get("turns")
            if not isinstance(run_turns, list):
                run_turns = []
            for turn_index, turn in enumerate(run_turns, 1):
                if not isinstance(turn, dict):
                    continue
                calls = turn.get("model_calls")
                calls = calls if isinstance(calls, list) else []
                proven_calls = [
                    _model_call_provenance(call, requested_model)
                    for call in calls
                    if isinstance(call, dict)
                ]
                provenance_failures = [
                    failure
                    for call in proven_calls
                    for failure in call["failures"]
                ]
                if len(proven_calls) != len(calls):
                    provenance_failures.append("model-call evidence is invalid")
                if not proven_calls:
                    provenance_failures.append("model-call evidence is missing")
                provenance = {
                    "requested_model": requested_model,
                    "model_calls": proven_calls,
                    "verified": not provenance_failures,
                }
                case_turn = next(
                    (
                        item for item in case_report.get("turns", [])
                        if item.get("run") == run_index + 1
                        and item.get("turn") == turn_index
                    ),
                    None,
                )
                if case_turn is not None:
                    case_turn["model_provenance"] = provenance
                for failure in dict.fromkeys(provenance_failures):
                    message = (
                        f"{case_report['name']} run {run_index + 1} turn {turn_index}: "
                        f"model provenance failure: {failure}"
                    )
                    case_report["failures"].append(message)
                    report["failures"].append(message)
            extra_calls = run.get("unattributed_model_calls", [])
            if not isinstance(extra_calls, list):
                extra_calls = [{"turn": 1, "invalid": True}]
            extra_provenance = []
            for call in extra_calls:
                turn_number = call.get("turn") if isinstance(call, dict) else None
                if (
                    isinstance(turn_number, bool)
                    or not isinstance(turn_number, int)
                    or turn_number <= 0
                    or not isinstance(call, dict)
                ):
                    evidence = {"turn": turn_number, "failures": ["model-call evidence is invalid"]}
                else:
                    evidence = {
                        "turn": turn_number,
                        **_model_call_provenance(call, requested_model),
                    }
                extra_provenance.append(evidence)
                for failure in evidence["failures"]:
                    message = (
                        f"{case_report['name']} run {run_index + 1} turn {evidence['turn']}: "
                        f"model provenance failure: {failure}"
                    )
                    case_report["failures"].append(message)
                    report["failures"].append(message)
            if extra_provenance:
                case_report.setdefault("unattributed_model_calls", []).append({
                    "run": run_index + 1,
                    "model_calls": extra_provenance,
                })
    report["passed"] = not report["failures"]


def _phone_commands(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    commands: list[dict[str, Any]] = []
    results: dict[str, dict[str, Any]] = {}
    for entry in entries:
        event = entry.get("event")
        payload = entry.get("command") if event == "command" else entry.get("result")
        if event not in ("command", "result") or not isinstance(payload, dict):
            raise RuntimeError("fake phone log contains an invalid event")
        command_id = payload.get("id")
        if not isinstance(command_id, str) or not command_id:
            raise RuntimeError("fake phone log event has no command id")
        if event == "command":
            if command_id in results or any(command.get("id") == command_id for command in commands):
                raise RuntimeError("fake phone log repeats a command id")
            if not isinstance(payload.get("kind"), str):
                raise RuntimeError("fake phone command has no kind")
            received_at = entry.get("received_at")
            try:
                received_at = _finite_timestamp(received_at, "fake phone command receipt")
            except RuntimeError as error:
                raise RuntimeError(
                    "fake phone command receipt timestamp is missing or invalid"
                ) from error
            commands.append({**payload, "received_at": received_at})
        else:
            if command_id in results:
                raise RuntimeError("fake phone log repeats a command result")
            results[command_id] = dict(payload)
    command_ids = {command["id"] for command in commands}
    if command_ids != set(results):
        raise RuntimeError("fake phone log has a missing or unmatched command result")
    if any(result.get("status") != "ok" for result in results.values()):
        raise RuntimeError("fake phone reported a failed command")
    return commands


def _match_phone_tools(
    commands: list[dict[str, Any]], recorded_turns: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    tools = [tool for turn in recorded_turns for tool in turn["phone_tools"]]
    if len(commands) != len(tools):
        raise RuntimeError(
            f"fake phone observed {len(commands)} commands but SDK recording has {len(tools)} phone tool uses"
        )
    matched = []
    for index, (command, tool) in enumerate(zip(commands, tools, strict=True), 1):
        if command["kind"] != tool["kind"]:
            raise RuntimeError(f"fake phone command {index} does not match its recorded phone tool")
        arguments = tool["input"]
        for key, value in command.items():
            if key in ("id", "kind", "expires_at", "received_at"):
                continue
            if arguments.get(key) != value:
                raise RuntimeError(f"fake phone command {index} does not match its recorded phone tool arguments")
        matched.append({**command, "turn": tool["turn"]})
    return matched


class _JudgeTimingUnavailable(RuntimeError):
    """Preserve one accumulated-reply judge failure for the captured turn."""

    def __init__(self, evidence: dict[str, Any]):
        self.evidence = evidence
        super().__init__(evidence["unavailable"] or "judge unavailable")


def _answer_time(
    trace: dict[str, Any],
    expectation: Any,
    *,
    judge: Judge,
    context: str = "",
) -> float | None:
    """Return the first post-speech segment whose accumulated reply passes the judge."""
    capture_started = _finite_timestamp(trace.get("capture_started"), "capture start")
    speech_end = _finite_timestamp(trace.get("speech_end"), "speech end")
    segments = trace.get("segments")
    if not isinstance(segments, list) or not segments:
        raise RuntimeError("answer segment timestamp evidence is missing")
    transcript_parts = []
    for index, segment in enumerate(segments):
        if not isinstance(segment, dict) or not isinstance(segment.get("text"), str):
            raise RuntimeError("answer segment timestamp evidence is malformed")
        if index:
            transcript_parts.append(" ")
        transcript_parts.append(segment["text"])
        segment_end = _finite_timestamp(segment.get("end"), "answer segment timestamp")
        segment_start = _finite_timestamp(segment.get("start"), "answer segment timestamp")
        if segment_start < 0 or segment_end < segment_start:
            raise RuntimeError("answer segment timestamp bounds are invalid")
        if segment_start < speech_end - capture_started:
            continue
        evidence = judge_turn(expectation, "".join(transcript_parts), judge, context=context)
        if evidence["unavailable"] is not None:
            raise _JudgeTimingUnavailable(evidence)
        if all(
            question["verdict"] is True for question in evidence["questions"]
        ):
            return capture_started + segment_start
    return None


def _spanish_switch_evidence_failures(
    scenario: Any,
    room: str,
    entries: list[dict[str, Any]],
    transcript_sidecars: list[str | None],
) -> tuple[list[str], float | None]:
    """Require exact caller STT, mode transitions, and synthesized voice evidence."""
    failures: list[str] = []
    caller_lines = getattr(scenario, "caller_lines", ())
    caller_languages = getattr(scenario, "caller_languages", ())
    reply_languages = getattr(scenario, "reply_languages", ())
    expected_transitions = getattr(scenario, "voice_mode_expectations", ())
    if (
        not isinstance(caller_lines, tuple)
        or not isinstance(caller_languages, tuple)
        or len(caller_lines) != len(caller_languages)
        or not isinstance(reply_languages, tuple)
        or len(reply_languages) != len(caller_lines)
        or not isinstance(expected_transitions, tuple)
        or len(transcript_sidecars) != len(caller_lines)
    ):
        return ["spanish-language-switch: incomplete voice evidence expectations"], None

    for turn, (expected, observed) in enumerate(
        zip(caller_lines, transcript_sidecars, strict=True), 1
    ):
        if not isinstance(observed, str) or _content_tokens(expected) != _content_tokens(observed):
            failures.append(
                f"spanish-language-switch: input STT sidecar turn {turn} did not match its scripted line"
            )

    room_entries = [entry for entry in entries if entry.get("room") == room]
    mode_entries = [entry for entry in room_entries if entry.get("event") == "mode"]
    speech_entries = [entry for entry in room_entries if entry.get("event") == "speech"]
    if len(mode_entries) != len(expected_transitions):
        failures.append(
            f"spanish-language-switch: expected {len(expected_transitions)} mode transitions, got {len(mode_entries)}"
        )
    first_lookup_ms: float | None = None
    first_spanish_transition_seen = False
    previous_created_at: float | None = None
    spanish_mode_voice: str | None = None
    english_default_voice: str | None = None
    for index, (entry, expected_language) in enumerate(
        zip(mode_entries, expected_transitions), 1
    ):
        language = entry.get("language")
        expected_mode = "conversation" if expected_language == "es" else "normal"
        if language != expected_language or entry.get("mode") != expected_mode:
            failures.append(
                f"spanish-language-switch: mode transition {index} did not select {expected_mode}/{expected_language}"
            )
        voice_id = entry.get("voice_id")
        if not isinstance(voice_id, str) or not voice_id.strip():
            failures.append(f"spanish-language-switch: mode transition {index} has no selected voice")
        elif expected_language == "es":
            expected_selection = "resolved" if spanish_mode_voice is None else "reused"
            if entry.get("selection") != expected_selection:
                if spanish_mode_voice is None:
                    failures.append("spanish-language-switch: first Spanish switch did not select a library voice")
                else:
                    failures.append("spanish-language-switch: second Spanish switch did not reuse the saved voice")
            if spanish_mode_voice is None:
                spanish_mode_voice = voice_id
            elif voice_id != spanish_mode_voice:
                failures.append("spanish-language-switch: saved Spanish voice was not reused")
        else:
            if entry.get("selection") != "default":
                failures.append("spanish-language-switch: English transition did not restore Mentat's voice")
            if english_default_voice is not None and voice_id != english_default_voice:
                failures.append("spanish-language-switch: English default voice was not restored")
            english_default_voice = voice_id
        created_at = entry.get("created_at")
        if (
            not isinstance(created_at, (int, float))
            or isinstance(created_at, bool)
            or not math.isfinite(created_at)
            or created_at < 0
        ):
            failures.append(f"spanish-language-switch: mode transition {index} has invalid timestamp")
        elif previous_created_at is not None and created_at <= previous_created_at:
            failures.append("spanish-language-switch: mode transition timestamps are out of order")
        else:
            previous_created_at = float(created_at)
        if expected_language == "es" and not first_spanish_transition_seen:
            first_spanish_transition_seen = True
            lookup_ms = entry.get("lookup_ms")
            if (
                not isinstance(lookup_ms, (int, float))
                or isinstance(lookup_ms, bool)
                or not math.isfinite(lookup_ms)
                or lookup_ms < 0
            ):
                failures.append("spanish-language-switch: first Spanish voice lookup duration is missing or invalid")
            else:
                first_lookup_ms = float(lookup_ms)

    observed_replies: dict[int, list[dict[str, Any]]] = {}
    observed_turn_ids: dict[int, set[str]] = {}
    seen_reply_groups: set[int] = set()
    previous_reply_group: int | None = None
    for entry in speech_entries:
        reply_order = entry.get("reply")
        if isinstance(reply_order, bool) or not isinstance(reply_order, int) or reply_order < 1:
            failures.append("spanish-language-switch: speech observation has invalid reply order")
            continue
        if reply_order > len(reply_languages):
            failures.append(f"spanish-language-switch: unexpected speech reply order {reply_order}")
            continue
        turn_id = entry.get("turn_id")
        if not isinstance(turn_id, str) or not turn_id:
            failures.append(f"spanish-language-switch: speech reply order {reply_order} has no turn id")
        else:
            observed_turn_ids.setdefault(reply_order, set()).add(turn_id)
        if reply_order != previous_reply_group:
            if reply_order in seen_reply_groups:
                failures.append(f"spanish-language-switch: duplicate speech reply order group {reply_order}")
            if previous_reply_group is not None and reply_order <= previous_reply_group:
                failures.append("spanish-language-switch: speech reply groups are out of order")
            seen_reply_groups.add(reply_order)
            previous_reply_group = reply_order
        observed_replies.setdefault(reply_order, []).append(entry)

    turn_replies: dict[str, int] = {}
    for reply_order, turn_ids in observed_turn_ids.items():
        if len(turn_ids) != 1:
            failures.append(f"spanish-language-switch: speech reply order {reply_order} has mismatched turn ids")
        for turn_id in turn_ids:
            other_reply = turn_replies.get(turn_id)
            if other_reply is not None and other_reply != reply_order:
                failures.append(f"spanish-language-switch: turn id is shared by replies {other_reply} and {reply_order}")
            turn_replies[turn_id] = reply_order

    valid_mode_timeline = []
    for entry in mode_entries:
        created_at = entry.get("created_at")
        language = entry.get("language")
        voice_id = entry.get("voice_id")
        if (
            isinstance(created_at, (int, float))
            and not isinstance(created_at, bool)
            and math.isfinite(created_at)
            and created_at >= 0
            and isinstance(language, str)
            and isinstance(voice_id, str)
            and voice_id.strip()
        ):
            valid_mode_timeline.append((float(created_at), language, voice_id))

    speech_spanish_voice: str | None = None
    previous_speech_at: float | None = None
    for turn, expected_language in enumerate(reply_languages, 1):
        segments = observed_replies.get(turn)
        if not segments:
            failures.append(f"spanish-language-switch: speech reply order {turn} is missing")
            continue
        for segment_index, entry in enumerate(segments, 1):
            voice_id = entry.get("voice_id")
            language = entry.get("language")
            created_at = entry.get("created_at")
            if (
                not isinstance(created_at, (int, float))
                or isinstance(created_at, bool)
                or not math.isfinite(created_at)
                or created_at < 0
            ):
                failures.append(f"spanish-language-switch: speech reply order {turn} segment {segment_index} has invalid timestamp")
                continue
            if previous_speech_at is not None and created_at <= previous_speech_at:
                failures.append("spanish-language-switch: speech reply timestamps are out of order")
            else:
                previous_speech_at = float(created_at)

            active_language = "en"
            active_voice = english_default_voice
            for mode_at, mode_language, mode_voice in valid_mode_timeline:
                if mode_at > created_at:
                    break
                active_language, active_voice = mode_language, mode_voice
            if language != active_language:
                failures.append(
                    f"spanish-language-switch: speech reply order {turn} segment {segment_index} used the wrong active language"
                )
            if not isinstance(voice_id, str) or not voice_id.strip():
                failures.append(f"spanish-language-switch: speech reply order {turn} segment {segment_index} has no synthesized voice")
            elif active_voice is not None and voice_id != active_voice:
                failures.append(
                    f"spanish-language-switch: speech reply order {turn} segment {segment_index} used the wrong active voice"
                )

            if language == "es" and isinstance(voice_id, str) and voice_id.strip():
                if speech_spanish_voice is None:
                    speech_spanish_voice = voice_id
                elif voice_id != speech_spanish_voice:
                    failures.append("spanish-language-switch: saved Spanish voice was not reused")
                if spanish_mode_voice is not None and voice_id != spanish_mode_voice:
                    failures.append(f"spanish-language-switch: Spanish reply {turn} did not use the selected library voice")

        final_segment = segments[-1]
        final_voice = final_segment.get("voice_id")
        if final_segment.get("language") != expected_language:
            failures.append(f"spanish-language-switch: speech reply order {turn} used the wrong final language")
        expected_voice = spanish_mode_voice if expected_language == "es" else english_default_voice
        if not isinstance(final_voice, str) or not final_voice.strip():
            failures.append(f"spanish-language-switch: speech reply order {turn} has no synthesized voice")
        elif expected_voice is not None and final_voice != expected_voice:
            if expected_language == "es":
                failures.append(f"spanish-language-switch: Spanish reply {turn} did not use the selected library voice")
            else:
                failures.append(f"spanish-language-switch: English reply {turn} did not use the default voice")
    if spanish_mode_voice is None or speech_spanish_voice != spanish_mode_voice:
        failures.append("spanish-language-switch: Spanish synthesis voice is not proven by the mode trace")
    return failures, first_lookup_ms


def _spanish_interpreter_evidence_failures(
    scenario: Any,
    room: str,
    entries: list[dict[str, Any]],
    transcript_sidecars: list[str | None],
    phone_commands: list[dict[str, Any]],
) -> tuple[list[str], float | None]:
    """Require live interpreter STT, mode, per-reply voice, and phone evidence."""
    failures: list[str] = []
    caller_lines = getattr(scenario, "caller_lines", ())
    caller_languages = getattr(scenario, "caller_languages", ())
    reply_languages = getattr(scenario, "reply_languages", ())
    expected_transitions = getattr(scenario, "voice_mode_expectations", ())
    if (
        not isinstance(caller_lines, tuple)
        or len(caller_lines) != 6
        or not isinstance(caller_languages, tuple)
        or caller_languages != ("en", "es", "en", "es", "es", "en")
        or not isinstance(reply_languages, tuple)
        or reply_languages != ("es", "en", "es", "en", "en", "en")
        or not isinstance(expected_transitions, tuple)
        or expected_transitions != ("es", "en")
        or len(transcript_sidecars) != len(caller_lines)
    ):
        return ["spanish-interpreter: incomplete voice evidence expectations"], None

    for turn, (expected, observed) in enumerate(
        zip(caller_lines, transcript_sidecars, strict=True), 1
    ):
        if not isinstance(observed, str) or _content_tokens(expected) != _content_tokens(observed):
            failures.append(
                f"spanish-interpreter: input STT sidecar turn {turn} did not match its scripted line"
            )

    room_entries = [entry for entry in entries if entry.get("room") == room]
    mode_entries = [entry for entry in room_entries if entry.get("event") == "mode"]
    speech_entries = [entry for entry in room_entries if entry.get("event") == "speech"]
    expected_modes = (("interpreter", "es"), ("normal", "en"))
    if len(mode_entries) != len(expected_modes):
        failures.append(
            f"spanish-interpreter: expected exactly 2 mode transitions, got {len(mode_entries)}"
        )
    mode_times: list[float] = []
    interpreter_at: float | None = None
    normal_at: float | None = None
    spanish_voice: str | None = None
    english_voice: str | None = None
    first_lookup_ms: float | None = None
    for index, (entry, (expected_mode, expected_language)) in enumerate(
        zip(mode_entries, expected_modes), 1
    ):
        if (entry.get("mode"), entry.get("language")) != (expected_mode, expected_language):
            failures.append(
                f"spanish-interpreter: mode transition {index} did not select {expected_mode}/{expected_language}"
            )
        voice_id = entry.get("voice_id")
        if not isinstance(voice_id, str) or not voice_id.strip():
            failures.append(f"spanish-interpreter: mode transition {index} has no selected voice")
        elif index == 1:
            spanish_voice = voice_id
        else:
            english_voice = voice_id
        expected_selection = "resolved" if index == 1 else "default"
        if entry.get("selection") != expected_selection:
            failures.append(
                f"spanish-interpreter: mode transition {index} did not select the expected voice"
            )
        created_at = entry.get("created_at")
        if (
            not isinstance(created_at, (int, float))
            or isinstance(created_at, bool)
            or not math.isfinite(created_at)
            or created_at < 0
        ):
            failures.append(f"spanish-interpreter: mode transition {index} has invalid timestamp")
        else:
            if mode_times and created_at <= mode_times[-1]:
                failures.append("spanish-interpreter: mode transition timestamps are out of order")
            mode_times.append(float(created_at))
            if index == 1:
                interpreter_at = float(created_at)
            else:
                normal_at = float(created_at)
        if index == 1:
            lookup_ms = entry.get("lookup_ms")
            if (
                not isinstance(lookup_ms, (int, float))
                or isinstance(lookup_ms, bool)
                or not math.isfinite(lookup_ms)
                or lookup_ms < 0
            ):
                failures.append("spanish-interpreter: Spanish voice lookup duration is missing or invalid")
            else:
                first_lookup_ms = float(lookup_ms)

    observed_replies: dict[int, list[dict[str, Any]]] = {}
    observed_turn_ids: dict[int, set[str]] = {}
    seen_reply_groups: set[int] = set()
    previous_reply_group: int | None = None
    previous_speech_at: float | None = None
    for entry in speech_entries:
        reply_order = entry.get("reply")
        if isinstance(reply_order, bool) or not isinstance(reply_order, int) or reply_order < 1:
            failures.append("spanish-interpreter: speech observation has invalid reply order")
            continue
        if reply_order > len(reply_languages):
            failures.append(f"spanish-interpreter: unexpected speech reply order {reply_order}")
            continue
        turn_id = entry.get("turn_id")
        if not isinstance(turn_id, str) or not turn_id:
            failures.append(f"spanish-interpreter: speech reply order {reply_order} has no turn id")
        else:
            observed_turn_ids.setdefault(reply_order, set()).add(turn_id)
        if reply_order != previous_reply_group:
            if reply_order in seen_reply_groups:
                failures.append(f"spanish-interpreter: duplicate speech reply order group {reply_order}")
            if previous_reply_group is not None and reply_order <= previous_reply_group:
                failures.append("spanish-interpreter: speech reply groups are out of order")
            seen_reply_groups.add(reply_order)
            previous_reply_group = reply_order
        observed_replies.setdefault(reply_order, []).append(entry)
        created_at = entry.get("created_at")
        if (
            not isinstance(created_at, (int, float))
            or isinstance(created_at, bool)
            or not math.isfinite(created_at)
            or created_at < 0
        ):
            failures.append(f"spanish-interpreter: speech reply order {reply_order} has invalid timestamp")
        elif previous_speech_at is not None and created_at <= previous_speech_at:
            failures.append("spanish-interpreter: speech reply timestamps are out of order")
        else:
            previous_speech_at = float(created_at)

    turn_replies: dict[str, int] = {}
    for reply_order, turn_ids in observed_turn_ids.items():
        if len(turn_ids) != 1:
            failures.append(f"spanish-interpreter: speech reply order {reply_order} has mismatched turn ids")
        for turn_id in turn_ids:
            other_reply = turn_replies.get(turn_id)
            if other_reply is not None and other_reply != reply_order:
                failures.append(
                    f"spanish-interpreter: turn id is shared by replies {other_reply} and {reply_order}"
                )
            turn_replies[turn_id] = reply_order

    for reply_order, expected_language in enumerate(reply_languages, 1):
        segments = observed_replies.get(reply_order)
        if not segments:
            failures.append(f"spanish-interpreter: speech reply {reply_order} is missing")
            continue
        post_mode_spanish_seen = False
        for entry in segments:
            created_at = entry.get("created_at")
            before_interpreter = (
                reply_order == 1
                and interpreter_at is not None
                and isinstance(created_at, (int, float))
                and not isinstance(created_at, bool)
                and math.isfinite(created_at)
                and created_at < interpreter_at
            )
            post_mode_english_meta = (
                reply_order == 1
                and not before_interpreter
                and not post_mode_spanish_seen
                and entry.get("language") == "en"
            )
            segment_language = (
                "en" if before_interpreter or post_mode_english_meta else expected_language
            )
            expected_voice = spanish_voice if segment_language == "es" else english_voice
            if reply_order == 1 and not before_interpreter and entry.get("language") == "es":
                post_mode_spanish_seen = True
            if entry.get("language") != segment_language:
                failures.append(
                    f"spanish-interpreter: speech reply {reply_order} used the wrong language"
                )
            voice_id = entry.get("voice_id")
            if not isinstance(voice_id, str) or not voice_id.strip():
                failures.append(f"spanish-interpreter: speech reply {reply_order} has no synthesized voice")
            elif expected_voice is not None and voice_id != expected_voice:
                failures.append(f"spanish-interpreter: speech reply {reply_order} used the wrong voice")

    first_reply = observed_replies.get(1, [])
    fifth_reply = observed_replies.get(5, [])
    sixth_reply = observed_replies.get(6, [])
    if interpreter_at is not None and first_reply:
        if not any(
            entry.get("language") == "es"
            and isinstance(entry.get("created_at"), (int, float))
            and not isinstance(entry.get("created_at"), bool)
            and math.isfinite(entry["created_at"])
            and entry["created_at"] > interpreter_at
            for entry in first_reply
        ):
            failures.append("spanish-interpreter: reply 1 has no Spanish speech after interpreter mode")
    if normal_at is not None and fifth_reply and sixth_reply:
        reply_five_at = fifth_reply[-1].get("created_at")
        if (
            isinstance(reply_five_at, (int, float))
            and not isinstance(reply_five_at, bool)
            and not reply_five_at < normal_at
        ):
            failures.append("spanish-interpreter: normal/en transition does not follow the quoted line")
        if not any(
            isinstance(entry.get("created_at"), (int, float))
            and not isinstance(entry.get("created_at"), bool)
            and math.isfinite(entry["created_at"])
            and entry["created_at"] > normal_at
            for entry in sixth_reply
        ):
            failures.append("spanish-interpreter: final reply has no post-normal English segment")

    if phone_commands:
        failures.append(
            f"spanish-interpreter: fake phone recorded {len(phone_commands)} command(s) during interpretation"
        )
    return failures, first_lookup_ms


def _scenario_steps(scenario: Any) -> list[str]:
    caller_lines = getattr(scenario, "caller_lines", None)
    expectations = getattr(scenario, "turns", None)
    if not isinstance(caller_lines, tuple) or not isinstance(expectations, tuple) or len(caller_lines) != len(expectations):
        raise RuntimeError("scenario scripts and turn expectations are missing or mismatched")
    caller_languages = getattr(scenario, "caller_languages", ())
    if caller_languages and (
        not isinstance(caller_languages, tuple)
        or len(caller_languages) != len(caller_lines)
        or any(language not in {"en", "es"} for language in caller_languages)
    ):
        raise RuntimeError("scenario has invalid scripted-caller languages")
    raw_steps = []
    for index, (line, expectation) in enumerate(zip(caller_lines, expectations, strict=True)):
        if not isinstance(line, str) or not line:
            raise RuntimeError("scenario has a missing caller line")
        try:
            build_turn_questions(expectation)
        except (TypeError, ValueError) as error:
            raise RuntimeError("scenario has invalid judge question declarations") from error
        language = caller_languages[index] if caller_languages else "en"
        prefix = f"[[{language}]]" if language != "en" else ""
        raw_step = f"{prefix}{line}@0::.*"
        try:
            caller.parse_step(raw_step)
        except (TypeError, ValueError) as error:
            raise RuntimeError(f"scenario caller line cannot be scripted: {line!r}") from error
        raw_steps.append(raw_step)
    return raw_steps


def _turn_kind(scenario: Any, turn_index: int) -> str:
    if getattr(scenario, "place_query", None) is not None and turn_index == 1:
        return "search"
    if any(
        isinstance(command, dict) and command.get("turn") == turn_index
        for command in getattr(scenario, "commands", ())
    ):
        return "action"
    return "search"


def _confirmation_time(
    trace: dict[str, Any],
    expectation: Any,
    *,
    judge: Judge,
    context: str = "",
) -> float | None:
    """Return the first segment end where the full accumulated SMS turn passes."""
    segments = trace.get("segments")
    capture_started = _finite_timestamp(trace.get("capture_started"), "capture start")
    speech_end = _finite_timestamp(trace.get("speech_end"), "speech end")
    if not isinstance(segments, list) or not segments:
        raise RuntimeError("SMS confirmation has no transcript segment timestamps")
    transcript_parts = []
    for index, segment in enumerate(segments):
        if not isinstance(segment, dict) or not isinstance(segment.get("text"), str):
            raise RuntimeError("SMS confirmation has an invalid transcript segment")
        if index:
            transcript_parts.append(" ")
        transcript_parts.append(segment["text"])
        segment_start = _finite_timestamp(segment.get("start"), "transcription segment start")
        segment_end = _finite_timestamp(segment.get("end"), "transcription segment end")
        if segment_end < segment_start:
            raise RuntimeError("SMS confirmation segment timestamp bounds are invalid")
        if segment_start < speech_end - capture_started:
            continue
        evidence = judge_turn(expectation, "".join(transcript_parts), judge, context=context)
        if evidence["unavailable"] is not None:
            raise _JudgeTimingUnavailable(evidence)
        if all(question["verdict"] is True for question in evidence["questions"]):
            return capture_started + segment_end
    return None


def _completed_stdout(result: Any, label: str) -> str:
    if getattr(result, "returncode", None) != 0:
        stderr = _redact_diagnostics(getattr(result, "stderr", ""))
        raise RuntimeError(f"{label} failed: {stderr}")
    stdout = getattr(result, "stdout", None)
    if not isinstance(stdout, str):
        raise RuntimeError(f"{label} returned no output")
    return stdout


def _remote_artifact_text(
    stack: Any, path: str, label: str, *, allow_missing: bool = False
) -> str | None:
    try:
        result = stack.run_remote(["sudo", "cat", path])
    except subprocess.CalledProcessError as error:
        stderr = _redact_diagnostics(error.stderr).strip()
        if (
            allow_missing
            and error.returncode == 1
            and stderr == f"cat: {path}: No such file or directory"
        ):
            return None
        detail = stderr or f"remote command exited with status {error.returncode}"
        raise RuntimeError(f"{label} at {path} read failed: {detail}") from error
    return _completed_stdout(result, f"{label} at {path} read")


def _is_transcription_capacity_failure(capacity: Any) -> bool:
    return (
        isinstance(capacity, dict)
        and set(capacity) == {"source", "cause"}
        and capacity.get("source") == "audio transcription"
        and isinstance(capacity.get("cause"), str)
        and capacity["cause"].startswith("ElevenLabs ")
        and bool(capacity["cause"].removeprefix("ElevenLabs ").strip())
    )


def _transcription_capacity_message(cause: str) -> str:
    """Rebuild the rejection detail, since the capacity envelope carries no HTTP status.

    Scribe answers concurrency with 429 and every other capacity rejection with 401.
    """
    code = cause.removeprefix("ElevenLabs ")
    if code.startswith("HTTP "):
        detail = code
    else:
        status = 429 if code == "concurrent_limit_exceeded" else 401
        detail = f"HTTP {status}; {code}"
    return f"scripted speech transcription rejected for line 1 ({detail})"


def _capture_envelope(text: str, expected_turns: int) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as error:
        raise RuntimeError("remote scripted capture returned malformed JSON") from error
    if not isinstance(payload, dict) or set(payload) not in (
        {"turns"}, {"turns", "failure"}, {"turns", "capacity_failure"}
    ):
        raise RuntimeError("remote scripted capture returned an invalid envelope")
    if "capacity_failure" in payload:
        capacity = payload["capacity_failure"]
        if not _is_transcription_capacity_failure(capacity):
            raise RuntimeError("remote scripted capture returned invalid capacity failure metadata")
        payload = {
            "turns": payload["turns"],
            "failure": {
                "turn": 1,
                "message": _transcription_capacity_message(capacity["cause"]),
                "capacity_failure": capacity,
            },
        }
    traces = payload.get("turns")
    if not isinstance(traces, list) or len(traces) > expected_turns:
        raise RuntimeError("remote scripted capture returned missing or invalid turns")
    if "failure" not in payload:
        if len(traces) != expected_turns or not traces:
            raise RuntimeError("remote scripted capture returned missing or incomplete turns")
        return traces, None
    failure = payload["failure"]
    allowed_failure_fields = (
        {"turn", "message"},
        {"turn", "message", "speech_started_at"},
        {"turn", "message", "speech_started_at", "segments"},
        {"turn", "message", "line", "retry_count"},
        {"turn", "message", "capacity_failure"},
        {"turn", "message", "speech_started_at", "capacity_failure"},
    )
    preflight_tts_line = _scripted_tts_failure_line(
        failure.get("message") if isinstance(failure, dict) else None
    )
    preflight_tts_failure = (
        preflight_tts_line is not None and preflight_tts_line <= expected_turns
    )
    same_turn_hangup_timeout = (
        isinstance(failure, dict)
        and failure.get("message") == "room deletion was not observed before deadline"
        and isinstance(failure.get("turn"), int)
        and not isinstance(failure.get("turn"), bool)
        and failure["turn"] == len(traces)
        and bool(traces)
        and isinstance(traces[-1], dict)
        and traces[-1].get("turn") == failure["turn"]
        and traces[-1].get("room_deleted") is None
    )
    final_line_room_deleted = (
        isinstance(failure, dict)
        and failure.get("message") == ROOM_DELETED_AFTER_FINAL_LINE_FAILURE
        and len(traces) == expected_turns
        and bool(traces)
        and failure.get("turn") == len(traces)
    )
    if (
        not isinstance(failure, dict)
        or set(failure) not in allowed_failure_fields
        or isinstance(failure.get("turn"), bool)
        or not isinstance(failure.get("turn"), int)
        or not (
            same_turn_hangup_timeout
            or final_line_room_deleted
            or (
                failure.get("message") not in {
                    "room deletion was not observed before deadline",
                    ROOM_DELETED_AFTER_FINAL_LINE_FAILURE,
                }
                and (
                    (preflight_tts_failure and not traces and failure["turn"] == 1)
                    or (
                        not preflight_tts_failure
                        and failure["turn"] == len(traces) + 1
                    )
                )
            )
        )
        or failure["turn"] > expected_turns
        or not (
            preflight_tts_failure
            or failure.get("message") in {
                "answer transcription exceeded its deadline",
                NO_ANSWER_FAILURE,
                REPLY_NOT_STARTED_FAILURE,
                "room was deleted before all scripted lines were captured",
                ROOM_DELETED_AFTER_FINAL_LINE_FAILURE,
                "room deletion was not observed before deadline",
            }
            or is_transcription_failure(failure.get("message"))
        )
        or (
            failure.get("message") in {
                NO_ANSWER_FAILURE,
                REPLY_NOT_STARTED_FAILURE,
                "answer transcription exceeded its deadline",
            }
            or is_transcription_failure(failure.get("message"))
        ) != ("speech_started_at" in failure)
        or (
            failure.get("message") == "room was deleted before all scripted lines were captured"
            and not traces
        )
    ):
        raise RuntimeError("remote scripted capture returned invalid partial failure metadata")
    if "capacity_failure" in failure:
        capacity = failure.get("capacity_failure")
        if (
            not _is_transcription_capacity_failure(capacity)
            or not (
                is_transcription_failure(failure.get("message"))
                or SCRIPTED_TRANSCRIPTION_FAILURE_PATTERN.fullmatch(
                    failure.get("message")
                    if isinstance(failure.get("message"), str)
                    else ""
                ) is not None
            )
        ):
            raise RuntimeError("remote scripted capture returned invalid capacity failure metadata")
    if "line" in failure or "retry_count" in failure:
        line = failure.get("line")
        retry_count = failure.get("retry_count")
        if (
            not preflight_tts_failure
            or isinstance(line, bool)
            or not isinstance(line, int)
            or not 1 <= line <= expected_turns
            or isinstance(retry_count, bool)
            or not isinstance(retry_count, int)
            or not 0 <= retry_count <= 2
        ):
            raise RuntimeError("remote scripted capture returned invalid partial failure metadata")
    if "segments" in failure and (
        not (
            failure.get("message") in {
                NO_ANSWER_FAILURE,
                "answer transcription exceeded its deadline",
            }
            or failure.get("message") == MISSING_WORD_TIMESTAMPS_FAILURE
        )
        or not isinstance(failure["segments"], list)
    ):
        raise RuntimeError("remote scripted capture returned invalid partial failure metadata")
    if "speech_started_at" in failure:
        failure_started_at = _finite_timestamp(
            failure["speech_started_at"], "failed caller speech start"
        )
        if traces and not isinstance(traces[-1], dict):
            raise RuntimeError("remote scripted capture returned invalid partial turn metadata")
        if traces and failure_started_at <= _finite_timestamp(
            traces[-1].get("speech_started_at"), "caller speech start"
        ):
            raise RuntimeError("partial failure speech start is ambiguous or out of order")
    return traces, failure


def _is_preflight_tts_capture_failure(
    traces: list[dict[str, Any]], failure: dict[str, Any] | None
) -> bool:
    return (
        not traces
        and isinstance(failure, dict)
        and failure.get("turn") == 1
        and _scripted_tts_failure_line(failure.get("message")) is not None
        and "speech_started_at" not in failure
    )


def _voice_token(base_url: str) -> dict[str, Any]:
    parsed = urlsplit(base_url)
    try:
        is_loopback = parsed.hostname is not None and ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        is_loopback = False
    if (
        parsed.scheme != "http"
        or not is_loopback
        or parsed.username
        or parsed.password
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise RuntimeError("dev voice-token endpoint must be an HTTP loopback origin")
    request = Request(
        f"{base_url.rstrip('/')}/v1/voice/token",
        data=b"{}",
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=TOKEN_REQUEST_DEADLINE_SECONDS) as response:
            if response.status != 200:
                if response.status in (429, 503):
                    raise NamedCapacityFailure(
                        "room dispatch",
                        f"voice-token endpoint returned HTTP {response.status}",
                    )
                raise RuntimeError(f"voice-token endpoint returned HTTP {response.status}")
            grant = json.loads(response.read())
    except HTTPError as error:
        if error.code in (429, 503):
            raise NamedCapacityFailure(
                "room dispatch",
                f"voice-token endpoint returned HTTP {error.code}",
            ) from error
        raise RuntimeError("dev voice-token request failed") from error
    except (OSError, TimeoutError) as error:
        raise NamedCapacityFailure(
            "room dispatch",
            f"voice-token request failed: {type(error).__name__}: {error}",
        ) from error
    except json.JSONDecodeError as error:
        raise RuntimeError("dev voice-token request failed") from error
    if not isinstance(grant, dict):
        raise RuntimeError("voice-token response is not an object")
    token = grant.get("token")
    room = grant.get("room")
    url = grant.get("url")
    expires_at = grant.get("expires_at")
    token_parts = token.split(".") if isinstance(token, str) else []
    if (
        len(token_parts) != 3
        or any(not part for part in token_parts)
        or not isinstance(room, str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", room) is None
    ):
        raise RuntimeError("voice-token response is missing a valid token or room")
    if not isinstance(url, str):
        raise RuntimeError("voice-token response is missing a valid LiveKit URL")
    try:
        livekit_url = urlsplit(url)
    except ValueError as error:
        raise RuntimeError("voice-token response has an invalid LiveKit URL") from error
    if livekit_url.scheme not in ("ws", "wss") or livekit_url.hostname is None:
        raise RuntimeError("voice-token response is missing a valid LiveKit URL")
    if not isinstance(expires_at, str):
        raise RuntimeError("voice-token response is missing token expiry")
    try:
        expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except ValueError as error:
        raise RuntimeError("voice-token response has an invalid expiry") from error
    if expiry.tzinfo is None:
        raise RuntimeError("voice-token response expiry has no timezone")
    return grant


def _english_replies(scenario: Any) -> bool:
    return all(language == "en" for language in getattr(scenario, "reply_languages", ()))


def _capture_command(scenario: Any, room: str, raw_steps: list[str]) -> list[str]:
    close_after = getattr(scenario, "room_close_after", None)
    close_arg = "none" if close_after is None else str(close_after)
    command = [
        "evals/runner.py", "--fake-phone", "--retain-caller-audio",
        "--room-close-after", close_arg,
    ]
    if getattr(scenario, "name", None) in SMS_AUDIO_SCENARIOS:
        command.extend(("--retain-sms-audio", scenario.name))
    if getattr(scenario, "preconnect_first_line", False):
        command.extend((
            "--preconnect-first-line",
            f"{scenario.preconnect_repeat_seconds:g}:{scenario.preconnect_send_lag_seconds:g}"
            f":{scenario.preconnect_lead_seconds:g}",
        ))
    for turn, seconds in enumerate(getattr(scenario, "barge_in_after", ()), 1):
        if seconds is not None:
            command.extend(("--barge-in", f"{turn}:{seconds}"))
    if _english_replies(scenario):
        command.extend(("--reply-language", "en"))
    command.extend((room, *raw_steps))
    return command


def _input_stt_sidecar(stack: Any, room: str, index: int) -> str | None:
    sidecar_path = (
        f"voice/evals/retained-evidence/input-audio/"
        f"{room}-turn-{index:03d}.txt"
    )
    return _remote_artifact_text(
        stack, sidecar_path, "input STT transcript", allow_missing=True
    )


def _input_stt_sidecars(stack: Any, room: str, count: int) -> list[str | None]:
    return [_input_stt_sidecar(stack, room, index) for index in range(1, count + 1)]


def _input_stt_sidecars_through_commits(
    stack: Any, room: str, scripted_count: int
) -> list[str | None]:
    """Read every scripted turn's sidecar, then any committed turn past them.

    The scripted turns always get a slot, None when missing. A sidecar past the
    last scripted turn exists only if the caller committed another turn, so
    reading stops at the first missing one.
    """
    sidecars = _input_stt_sidecars(stack, room, scripted_count)
    index = scripted_count + 1
    sidecar = _input_stt_sidecar(stack, room, index)
    while sidecar is not None:
        sidecars.append(sidecar)
        index += 1
        sidecar = _input_stt_sidecar(stack, room, index)
    return sidecars


def _caller_stt_failure_turn(
    scripted_lines: tuple[str, ...], sidecars: list[str | None]
) -> int | None:
    """Return the turn where the whole-call caller-STT check first fails.

    The sidecars' content tokens, concatenated in turn order, must equal the
    scripted lines' content tokens concatenated. The failure is the first turn
    whose sidecar is missing or after which the transcript stops being a prefix
    of the scripted tokens, clamped to the last scripted turn so a phantom
    sidecar past the last line is reported there. If every sidecar is present
    but the transcript falls short, the failure is the last scripted turn.
    """
    last_line = len(scripted_lines)
    expected = _content_tokens(" ".join(scripted_lines))
    heard: list[str] = []
    for turn, sidecar in enumerate(sidecars, 1):
        if sidecar is None:
            return min(turn, last_line)
        heard.append(sidecar)
        heard_tokens = _content_tokens(" ".join(heard))
        if heard_tokens != expected[: len(heard_tokens)]:
            return min(turn, last_line)
    if _content_tokens(" ".join(heard)) != expected:
        return last_line
    return None


def observe_scenario(
    scenario: Any,
    stack: Any,
    *,
    judge: Judge | None = None,
) -> dict[str, Any]:
    """Run and strictly evaluate one scenario against the isolated DevStack."""
    if judge is None:
        from evals.judge import JevJudge

        judge = JevJudge()
    raw_steps = _scenario_steps(scenario)
    close_after = getattr(scenario, "room_close_after", None)
    if close_after is not None and (
        isinstance(close_after, bool)
        or not isinstance(close_after, int)
        or not 1 <= close_after <= len(raw_steps)
    ):
        raise RuntimeError("scenario has an invalid room-close turn")
    base_url = getattr(stack, "base_url", None)
    if not isinstance(base_url, str) or not base_url:
        raise RuntimeError("dev stack has no base URL")
    grant = _voice_token(base_url)
    room = grant["room"]
    stack.start_worker(room)
    command = _capture_command(scenario, room, raw_steps)
    remote_capacity_failures: list[dict[str, str]] = []
    try:
        capture = stack.run_voice(
            command,
            token=grant["token"],
            livekit_url=grant["url"],
        )
    except RemoteCommandError as error:
        if error.returncode not in {1, 127} or not isinstance(error.output, str):
            raise
        try:
            traces, capture_failure = _capture_envelope(error.output, len(scenario.turns))
        except RuntimeError:
            raise error
        if error.returncode == 127 and capture_failure is not None:
            capacity = capture_failure.get("capacity_failure")
            if not isinstance(capacity, dict):
                raise error
            remote_capacity_failures = [capacity]
            capture_returncode = 0
        elif error.returncode == 1 and _is_preflight_tts_capture_failure(
            traces, capture_failure
        ):
            capture_returncode = error.returncode
        else:
            raise error
    else:
        capture_text = getattr(capture, "stdout", None)
        if not isinstance(capture_text, str):
            raise RuntimeError("remote scripted capture returned no output")
        traces, capture_failure = _capture_envelope(capture_text, len(scenario.turns))
        capture_returncode = getattr(capture, "returncode", None)
        if capture_failure is not None and isinstance(
            capture_failure.get("capacity_failure"), dict
        ):
            remote_capacity_failures = [capture_failure["capacity_failure"]]

    if not traces and remote_capacity_failures:
        return {
            "turns": [],
            "failure": "scripted speech transcription exhausted provider capacity "
            f"({remote_capacity_failures[0]['cause']})",
            "capacity_failures": remote_capacity_failures,
        }
    if capture_returncode != 0 and not _is_preflight_tts_capture_failure(
        traces, capture_failure
    ):
        raise RuntimeError(
            f"remote scripted capture failed: {getattr(capture, 'stderr', '')}"
        )

    language_evidence_failures: list[str] = []
    first_spanish_lookup_ms: float | None = None
    interpreter_transcript_sidecars: list[str | None] | None = None
    voice_entries: list[dict[str, Any]] = []
    if getattr(scenario, "reply_languages", ()):
        voice_log_path = "voice/evals/voice-modes.jsonl"
        voice_log_text = _remote_artifact_text(
            stack, voice_log_path, "voice mode trace", allow_missing=True
        )
        voice_entries = (
            []
            if voice_log_text is None
            else _json_lines(voice_log_text, "voice mode trace")
        )
        transcript_sidecars = _input_stt_sidecars(
            stack, room, len(scenario.caller_lines)
        )
        if getattr(scenario, "name", None) == "spanish-interpreter":
            interpreter_transcript_sidecars = transcript_sidecars
        else:
            language_evidence_failures, first_spanish_lookup_ms = (
                _spanish_switch_evidence_failures(
                    scenario, room, voice_entries, transcript_sidecars
                )
            )

    caller_stt: list[str | None] | None = None
    caller_stt_failures: list[tuple[int, str]] = []
    if getattr(scenario, "exact_caller_stt", False):
        # A partial capture never answered the lines after its failed turn, so it
        # checks and reads only the turns it reached. A full capture also reads
        # every committed sidecar past its last line, which exposes a phantom turn.
        if capture_failure is None:
            checked_lines = scenario.caller_lines
            caller_stt = _input_stt_sidecars_through_commits(
                stack, room, len(checked_lines)
            )
        else:
            checked_lines = scenario.caller_lines[: len(traces)]
            caller_stt = _input_stt_sidecars(stack, room, len(checked_lines))
        failure_turn = _caller_stt_failure_turn(checked_lines, caller_stt)
        if failure_turn is not None:
            caller_stt_failures = [
                (
                    failure_turn,
                    f"{scenario.name}: input STT sidecars did not match the scripted "
                    "lines as a whole call",
                )
            ]

    phone_log_path = "voice/" + FAKE_PHONE_LOG
    phone_text = _remote_artifact_text(stack, phone_log_path, "fake phone log")
    if phone_text is None:
        raise RuntimeError(f"fake phone log at {phone_log_path} is missing")
    phone_commands = _phone_commands(_json_lines(phone_text, "fake phone"))
    sdk_recording_applicable = not _is_preflight_tts_capture_failure(
        traces, capture_failure
    )
    if sdk_recording_applicable:
        marker_path = "voice/evals/delegations.jsonl"
        marker_log = _remote_artifact_text(stack, marker_path, "delegation marker log")
        if marker_log is None:
            raise RuntimeError(f"delegation marker log at {marker_path} is missing")
        session_id = "voice-" + room
        record_path = "records/" + quote(session_id, safe="") + ".jsonl"
        record_text = _remote_artifact_text(
            stack, record_path, "daemon SDK recording", allow_missing=True
        )
        recorded_turns = (
            []
            if record_text is None
            else _recorded_turns(_json_lines(record_text, "SDK recording"))
        )
        unattributed_model_calls: list[dict[str, Any]] = []
        traces = _attribute_model_calls(
            traces,
            marker_log,
            room,
            recorded_turns,
            partial_capture=capture_failure is not None,
            failure_started_at=(
                capture_failure.get("speech_started_at")
                if capture_failure is not None
                else None
            ),
            failure_turn=(capture_failure.get("turn") if capture_failure is not None else None),
            unattributed_model_calls=unattributed_model_calls,
        )
    else:
        unattributed_model_calls = []
        recorded_turns = []
    phone_commands = _match_phone_tools(phone_commands, recorded_turns)
    if interpreter_transcript_sidecars is not None:
        language_evidence_failures, first_spanish_lookup_ms = (
            _spanish_interpreter_evidence_failures(
                scenario,
                room,
                voice_entries,
                interpreter_transcript_sidecars,
                phone_commands,
            )
        )
    # Phone receipt and paired speech-end timestamps use the same epoch clock.
    command_receipts: dict[int, float] = {}
    for command in phone_commands:
        turn = command["turn"]
        received_at = command["received_at"]
        command_receipts[turn] = min(command_receipts.get(turn, received_at), received_at)

    room_deleted_turns = []
    for index, (trace, expected) in enumerate(
        zip(traces, scenario.turns), 1
    ):
        if not isinstance(trace, dict) or trace.get("turn") != index or trace.get("room") != room:
            raise RuntimeError(f"captured turn {index} has invalid turn or room identity")
        if not isinstance(trace.get("transcript"), str) or not trace["transcript"].strip():
            raise RuntimeError(f"captured turn {index} has no complete transcript")
        for field in (
            "speech_started_at",
            "speech_end",
            "speech_end_wall",
            "first_audio",
            "capture_started",
        ):
            _finite_timestamp(trace.get(field), field)
        if not isinstance(trace.get("overlap"), bool):
            raise RuntimeError(f"captured turn {index} has no valid overlap observation")
        segments = trace.get("segments")
        if not isinstance(segments, list) or not segments:
            raise RuntimeError(f"captured turn {index} has no transcript segment evidence")
        for segment in segments:
            _segment_start([segment])
        raw_segments = trace.get("raw_segments")
        if raw_segments is not None and (
            not isinstance(raw_segments, list) or not raw_segments
        ):
            raise RuntimeError(f"captured turn {index} has invalid raw transcript segment evidence")
        trace["kind"] = _turn_kind(scenario, index)
        trace["command_received_at"] = command_receipts.get(index)
        question_ids = set(build_turn_questions(expected))
        trace["expect_confirmation"] = "sms_confirmation" in question_ids
        trace["expect_hangup"] = close_after == index
        if trace.get("room_deleted") is not None:
            _finite_timestamp(trace["room_deleted"], "room deletion")
            room_deleted_turns.append(index)
    if len(room_deleted_turns) > 1:
        raise RuntimeError("capture observed room deletion more than once")
    early_close = (
        capture_failure is not None
        and capture_failure["message"] in {
            "room was deleted before all scripted lines were captured",
            ROOM_DELETED_AFTER_FINAL_LINE_FAILURE,
        }
    )
    early_close_after = len(traces) if early_close else None
    room_closed_after = (
        early_close_after
        if early_close
        else room_deleted_turns[0] if room_deleted_turns else None
    )
    if (
        early_close
        and capture_failure["message"] == ROOM_DELETED_AFTER_FINAL_LINE_FAILURE
        and getattr(scenario, "close_after_final_line_optional", False)
    ):
        # The scenario allows the voice to close after its final line, so that capture is complete.
        capture_failure = None
        early_close = False
    from evals.scenarios import evaluate_scenario_failures, evaluate_scenario_prefix

    transcripts = [trace["transcript"] for trace in traces]
    judge_evidence: list[dict[str, Any]] = []
    if capture_failure is None:
        failures = evaluate_scenario_failures(
            scenario,
            transcripts,
            phone_commands,
            room_closed_after,
            judge=judge,
            judge_evidence=judge_evidence,
        )
    else:
        failures = evaluate_scenario_prefix(
            scenario,
            transcripts,
            phone_commands,
            None if early_close else room_closed_after,
            judge=judge,
            judge_evidence=judge_evidence,
            failed_turn=(
                None
                if early_close
                else capture_failure["turn"]
                if capture_failure["turn"] > len(traces)
                else None
            ),
        )
    timing_failures: list[dict[str, Any]] = []
    for trace, expectation, evidence in zip(
        traces, scenario.turns, judge_evidence, strict=False
    ):
        trace["judge"] = evidence
        try:
            trace["answer_at"] = _answer_time(
                trace, expectation, judge=judge, context=evidence["context"]
            )
            trace["confirmation"] = (
                _confirmation_time(
                    trace, expectation, judge=judge, context=evidence["context"]
                )
                if trace["expect_confirmation"]
                else None
            )
        except _JudgeTimingUnavailable as error:
            trace["judge"] = error.evidence
            trace["answer_at"] = None
            trace["confirmation"] = None
            already_unavailable = any(
                failure.turn == trace["turn"]
                and "judge unavailable" in failure.message
                for failure in failures
            )
            if not already_unavailable:
                timing_failures.append({
                    "turn": trace["turn"],
                    "message": (
                        f"{scenario.name}: turn {trace['turn']} judge unavailable: "
                        f"{error.evidence['unavailable']}"
                    ),
                })
    product_failures = [
        {"turn": failure.turn, "message": failure.message}
        for failure in failures
    ] + timing_failures
    if early_close:
        follow_ups = len(raw_steps) - early_close_after
        product_failures.append({
            "turn": early_close_after,
            "message": (
                f"call ended after turn {early_close_after} with "
                f"{follow_ups} follow-ups remaining"
            ),
        })
    product_failures.extend(
        {"turn": 1, "message": failure}
        for failure in language_evidence_failures
    )
    product_failures.extend(
        {"turn": turn, "message": message} for turn, message in caller_stt_failures
    )
    observation = {
        "room": room,
        "turns": traces,
        "phone_commands": phone_commands,
        "room_closed_after": room_closed_after,
    }
    if remote_capacity_failures:
        observation["capacity_failures"] = remote_capacity_failures
    if getattr(scenario, "reply_languages", ()):
        observation["first_spanish_lookup_ms"] = first_spanish_lookup_ms
    if caller_stt is not None:
        observation["caller_stt"] = caller_stt
    if unattributed_model_calls:
        observation["unattributed_model_calls"] = unattributed_model_calls
    if capture_failure is not None and not early_close:
        observation["failure"] = capture_failure
        observation["product_failures"] = product_failures
    elif product_failures:
        observation["product_failures"] = product_failures
    return observation


async def _run_remote_capture_with_fake_phone(
    room_name: str,
    raw_steps: list[str],
    *,
    room_close_after: int | None,
    retain_sms_audio_dir: Path | None = None,
    retain_sms_audio_scenario: str | None = None,
    retain_caller_audio_dir: Path | None = None,
    preconnect_timing: tuple[float, float, float] | None = None,
    barge_in: dict[int, float] | None = None,
    reply_language: str | None = None,
) -> list[dict[str, Any]]:
    base_url = os.environ.get("MENTAT_URL", "")
    log_path = Path(__file__).resolve().parents[1] / FAKE_PHONE_LOG
    log_path.unlink(missing_ok=True)
    phone_script = (
        "import asyncio, sys; from phone import run_fake_phone; "
        "asyncio.run(run_fake_phone(sys.argv[1], sys.argv[2], 'success'))"
    )
    try:
        process = subprocess.Popen(
            [sys.executable, "-c", phone_script, base_url, str(log_path)],
            cwd=Path(__file__).resolve().parents[1],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as error:
        raise NamedCapacityFailure(
            "fake phone start",
            f"{type(error).__name__}: {error}",
        ) from error
    try:
        await asyncio.sleep(0.2)
        if process.poll() is not None:
            raise RuntimeError("fake phone process exited before scripted capture")
        return await run_remote_capture(
            room_name,
            raw_steps,
            room_close_after=room_close_after,
            retain_sms_audio_dir=retain_sms_audio_dir,
            retain_sms_audio_scenario=retain_sms_audio_scenario,
            retain_caller_audio_dir=retain_caller_audio_dir,
            preconnect_timing=preconnect_timing,
            barge_in=barge_in,
            reply_language=reply_language,
        )
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                await asyncio.to_thread(process.wait, 5)
            except subprocess.TimeoutExpired:
                process.kill()
                await asyncio.to_thread(process.wait)


async def run_remote_capture(
    room_name: str,
    raw_steps: list[str],
    *,
    room_close_after: int | None = None,
    retain_sms_audio_dir: Path | None = None,
    retain_sms_audio_scenario: str | None = None,
    retain_caller_audio_dir: Path | None = None,
    preconnect_timing: tuple[float, float, float] | None = None,
    barge_in: dict[int, float] | None = None,
    reply_language: str | None = None,
) -> list[dict[str, Any]]:
    import aiohttp

    async with aiohttp.ClientSession() as http:
        return await capture_script(
            room_name,
            raw_steps,
            dependencies=_dependencies(http),
            room_close_after=room_close_after,
            retain_sms_audio_dir=retain_sms_audio_dir,
            retain_sms_audio_scenario=retain_sms_audio_scenario,
            retain_caller_audio_dir=retain_caller_audio_dir,
            preconnect_timing=preconnect_timing,
            barge_in=barge_in,
            reply_language=reply_language,
        )


def _preconnect_timing(value: str) -> tuple[float, float, float]:
    import argparse

    parts = value.split(":")
    try:
        if len(parts) != 3:
            raise ValueError(value)
        timing = (float(parts[0]), float(parts[1]), float(parts[2]))
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be REPEAT:SEND_LAG:LEAD") from error
    if not all(math.isfinite(seconds) and seconds >= 0 for seconds in timing):
        raise argparse.ArgumentTypeError("must be REPEAT:SEND_LAG:LEAD")
    return timing


def _barge_in_pair(value: str) -> tuple[int, float]:
    import argparse

    turn, separator, seconds = value.partition(":")
    try:
        if not separator:
            raise ValueError(value)
        return int(turn), float(seconds)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be TURN:SECONDS") from error


def _parse_arguments(
    argv: list[str],
) -> tuple[
    str, list[str], int | None, dict[int, float], tuple[float, float, float] | None, str | None
]:
    import argparse

    parser = argparse.ArgumentParser(
        description="Capture scripted caller turns from a remote voice room"
    )
    parser.add_argument("--fake-phone", action="store_true", help="run the loopback-only fake phone during capture")
    parser.add_argument(
        "--preconnect-first-line",
        type=_preconnect_timing,
        default=None,
        metavar="REPEAT:SEND_LAG:LEAD",
        help="send line 1 as a phone-style pre-connect buffer: record from line 1's first sample "
        "until REPEAT s after agent subscription, open the stream SEND_LAG s later, and start "
        "the live track LEAD s into line 1",
    )
    parser.add_argument(
        "--barge-in",
        action="append",
        default=[],
        type=_barge_in_pair,
        metavar="TURN:SECONDS",
        help="start line TURN SECONDS after the agent begins replying to the line before it",
    )
    parser.add_argument(
        "--reply-language",
        choices=("en",),
        default=None,
        help="transcribe the agent's reply clips in this language instead of detecting it",
    )
    parser.add_argument("room")
    parser.add_argument(
        "--room-close-after",
        default="last",
        metavar="TURN|none|last",
        help="require room deletion after TURN, or require it to stay open with none (default: last)",
    )
    parser.add_argument("steps", nargs="+", metavar="LINE@DELAY::ANSWER_REGEX")
    arguments = parser.parse_args(argv)
    if arguments.room_close_after == "last":
        room_close_after = len(arguments.steps)
    elif arguments.room_close_after == "none":
        room_close_after = None
    else:
        try:
            room_close_after = int(arguments.room_close_after)
        except ValueError:
            parser.error("--room-close-after must be a turn number, 'none', or 'last'")
    barge_in = dict(arguments.barge_in)
    if len(barge_in) != len(arguments.barge_in):
        parser.error("--barge-in may name each turn only once")
    try:
        barge_in = _validated_barge_in(barge_in, len(arguments.steps))
    except ValueError as error:
        parser.error(str(error))
    return (
        arguments.room,
        arguments.steps,
        room_close_after,
        barge_in,
        arguments.preconnect_first_line,
        arguments.reply_language,
    )


def _positive_int(value: str) -> int:
    import argparse

    try:
        result = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a positive integer") from error
    if result <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return result


def _parse_local_eval_arguments(argv: list[str]) -> dict[str, Any]:
    import argparse

    parser = argparse.ArgumentParser(
        prog="python3 -m voice.evals.runner eval",
        description="Run repeated voice evaluations against one isolated DevStack",
    )
    parser.add_argument("--live", action="store_true", help="explicitly opt in to the live isolated stack")
    parser.add_argument("--runs", type=int, default=10, help="observations per scenario (default: 10)")
    parser.add_argument(
        "--concurrency", type=_positive_int, default=DEFAULT_CONCURRENCY,
        help=f"maximum concurrent runs (default: {DEFAULT_CONCURRENCY})",
    )
    parser.add_argument("--list", action="store_true", help="list the contracted scenarios without running them")
    parser.add_argument(
        "--scenario", action="append", metavar="NAME",
        help="run only this scenario; repeat to run several (default: every scenario)",
    )
    return vars(parser.parse_args(argv))


class _EvaluationInterrupted(BaseException):
    pass


def _run_local_eval(argv: list[str]) -> int:
    arguments = _parse_local_eval_arguments(argv)
    requested_names = arguments["scenario"]
    if requested_names is not None:
        unknown = sorted(set(requested_names) - {scenario.name for scenario in SCENARIOS})
        if unknown:
            known = ", ".join(scenario.name for scenario in SCENARIOS)
            print(f"eval --scenario: unknown scenario: {', '.join(unknown)} (known: {known})", file=sys.stderr)
            return 2
    if arguments["list"]:
        if arguments["live"] or arguments["runs"] != 10 or arguments["concurrency"] != DEFAULT_CONCURRENCY:
            print("eval --list cannot be combined with --live, --runs, or --concurrency", file=sys.stderr)
            return 2
        for scenario in SCENARIOS:
            print(scenario.name)
        return 0
    if not arguments["live"]:
        print("eval requires --live; no DevStack was started", file=sys.stderr)
        return 2
    if arguments["runs"] <= 0:
        print("eval --runs must be a positive integer", file=sys.stderr)
        return 2
    try:
        requested_model = _requested_voice_model()
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return 2

    scenarios = [
        scenario for scenario in SCENARIOS
        if requested_names is None or scenario.name in requested_names
    ]
    run_count = arguments["runs"]
    concurrency_cap = arguments["concurrency"]
    observations: dict[str, Any] = {
        "cases": [
            {"name": scenario.name, "runs": [None] * run_count}
            for scenario in scenarios
        ]
    }
    capture_failures: list[tuple[int, int, str]] = []
    abort_event = threading.Event()
    launch_lock = threading.Lock()
    abort_reason_lock = threading.Lock()
    active_runs: dict[tuple[int, int], dict[str, Any]] = {}
    active_run_stacks: dict[tuple[int, int], Any] = {}
    run_timing_records: dict[tuple[int, int], dict[str, Any]] = {}
    abort_reason = [""]

    def request_abort(reason: str) -> None:
        with abort_reason_lock:
            if not abort_event.is_set():
                abort_reason[0] = reason
                abort_event.set()

    def execute_run(batch: Any, scenario_index: int, run_index: int) -> tuple[int, int, dict[str, Any] | None, str | None]:
        scenario = scenarios[scenario_index]
        run_id = f"case-{scenario_index + 1}-run-{run_index + 1}"
        key = (scenario_index, run_index)
        manager = None
        stack = None
        started_at = None
        observation = None
        failure = None
        capacity_error = None
        with launch_lock:
            if abort_event.is_set():
                failure = f"aborted before launch: {abort_reason[0]}"
                return scenario_index, run_index, {
                    "failure": failure,
                    "turns": [],
                    "capacity_failures": [],
                    "timing": {
                        "started_at": None,
                        "ended_at": time.time(),
                        "concurrency": 0,
                    },
                }, failure
            started_at = time.time()
            timing_record = {"started_at": started_at, "concurrency": 1}
            active_runs[key] = timing_record
            run_timing_records[key] = timing_record
            for record in active_runs.values():
                record["concurrency"] = max(record["concurrency"], len(active_runs))
            try:
                manager = batch.run(run_id)
                stack = manager.__enter__()
                active_run_stacks[key] = stack
            except BaseException as error:
                active = active_runs.pop(key)
                failure = _redact_diagnostics(f"run launch failed: {error}")
                request_abort(f"{run_id} failed")
                return scenario_index, run_index, {
                    "failure": failure,
                    "turns": [],
                    "capacity_failures": _named_capacity_failures(error),
                    "timing": {
                        "started_at": started_at,
                        "ended_at": time.time(),
                        "concurrency": active["concurrency"],
                    },
                }, failure
        try:
            observation = observe_scenario(scenario, stack)
        except BaseException as error:
            capacity_error = error
            failure = _redact_diagnostics(f"scenario execution failed: {error}")
            request_abort(f"{run_id} failed")
            try:
                manager.__exit__(type(error), error, error.__traceback__)
            except BaseException as exit_error:
                failure = _redact_diagnostics(f"{failure}; run cleanup failed: {exit_error}")
        else:
            try:
                manager.__exit__(None, None, None)
            except BaseException as error:
                failure = _redact_diagnostics(f"run cleanup failed: {error}")
                request_abort(f"{run_id} failed")
        finally:
            ended_at = time.time()
            with launch_lock:
                active = active_runs.pop(key, {"concurrency": 1})
            timing = {
                "started_at": started_at,
                "ended_at": ended_at,
                "concurrency": active["concurrency"],
            }
            capacity_failures = _named_capacity_failures(capacity_error, stack)
            phantom_finals = _phantom_final_count(stack)
            if isinstance(observation, dict):
                reported_capacity = observation.get("capacity_failures", [])
                if isinstance(reported_capacity, list):
                    capacity_failures.extend(
                        item for item in reported_capacity if item not in capacity_failures
                    )
                observation["timing"] = timing
                observation["capacity_failures"] = capacity_failures
                observation["phantom_finals"] = phantom_finals
                if failure is not None and "failure" not in observation:
                    observation["failure"] = failure
                if getattr(scenario, "preconnect_first_line", False) and "failure" not in observation:
                    cut_failure = _preconnect_cut_failure(scenario.name, stack)
                    if cut_failure is not None:
                        observation.setdefault("product_failures", []).append({"turn": 1, "message": cut_failure})
            elif failure is not None:
                observation = {
                    "failure": failure,
                    "turns": [],
                    "capacity_failures": capacity_failures,
                    "phantom_finals": phantom_finals,
                    "timing": timing,
                }
        return scenario_index, run_index, observation, failure

    checkout = Path(__file__).resolve().parents[2]
    batch_started_at = time.time()
    batch_started_monotonic = time.monotonic()
    executor = None
    futures: dict[concurrent.futures.Future[Any], tuple[int, int]] = {}
    previous_handlers = {}

    def handle_signal(signum: int, _frame: Any) -> None:
        signal_name = signal.Signals(signum).name
        request_abort(f"received {signal_name}")
        raise _EvaluationInterrupted(abort_reason[0])

    batch_phase = "setup"
    scheduler_failure = None
    try:
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM):
                previous_handlers[signum] = signal.signal(signum, handle_signal)
        try:
            with DevStack(checkout=checkout, opt_in=True) as batch:
                batch_phase = "scheduling"
                try:
                    executor = concurrent.futures.ThreadPoolExecutor(max_workers=concurrency_cap)
                    for scenario_index in range(len(scenarios)):
                        for run_index in range(run_count):
                            future = executor.submit(execute_run, batch, scenario_index, run_index)
                            futures[future] = (scenario_index, run_index)
                    for future in concurrent.futures.as_completed(futures):
                        scenario_index, run_index, observation, failure = future.result()
                        if observation is not None:
                            observations["cases"][scenario_index]["runs"][run_index] = observation
                        if failure is not None:
                            message = _redact_diagnostics(
                                f"{scenarios[scenario_index].name} run {run_index + 1}: {failure}"
                            )
                            capture_failures.append((scenario_index, run_index, message))
                            break
                        if abort_event.is_set():
                            break
                except KeyboardInterrupt as error:
                    request_abort(str(error) or "received interrupt")
                    raise
                except Exception as error:
                    scheduler_failure = _redact_diagnostics(str(error))
                    request_abort(f"scheduler failed: {scheduler_failure}")
                finally:
                    for future in futures:
                        future.cancel()
                    if executor is not None:
                        executor.shutdown(wait=False, cancel_futures=True)
                    batch_phase = "cleanup"
            if scheduler_failure is not None:
                capture_failures.append((
                    0,
                    0,
                    _redact_diagnostics(f"scheduler failed: {scheduler_failure}"),
                ))
        except _EvaluationInterrupted as error:
            request_abort(str(error))
        except KeyboardInterrupt:
            request_abort("received SIGINT")
        except Exception as error:
            phase_label = (
                "DevStack setup failed" if batch_phase == "setup"
                else "DevStack cleanup failed"
            )
            message = _redact_diagnostics(f"{phase_label}: {error}")
            capture_failures.append((0, 0, message))
            request_abort(message)
            if not futures:
                ended_at = time.time()
                for scenario_index, case in enumerate(observations["cases"]):
                    for run_index, observation in enumerate(case["runs"]):
                        if observation is not None:
                            continue
                        case["runs"][run_index] = {
                            "failure": message,
                            "turns": [],
                            "capacity_failures": [],
                            "timing": {
                                "started_at": None,
                                "ended_at": ended_at,
                                "concurrency": 0,
                            },
                        }
    finally:
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
            concurrent.futures.wait(
                futures,
                timeout=_SCHEDULER_DRAIN_TIMEOUT_SECONDS,
            )
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)

    for future, (scenario_index, run_index) in futures.items():
        runs = observations["cases"][scenario_index]["runs"]
        if runs[run_index] is not None:
            continue
        if future.cancelled():
            failure = f"aborted before launch: {abort_reason[0] or 'evaluation interrupted'}"
        elif not future.done():
            failure = f"aborted while worker remained active: {abort_reason[0] or 'evaluation interrupted'}"
        else:
            try:
                result_scenario, result_run, observation, failure = future.result()
                if observation is not None:
                    runs[result_run] = observation
                    if failure is not None:
                        capture_failures.append((
                            result_scenario,
                            result_run,
                            _redact_diagnostics(
                                f"{scenarios[result_scenario].name} run {result_run + 1}: {failure}"
                            ),
                        ))
                    continue
            except BaseException as error:
                failure = _redact_diagnostics(str(error))
            failure = failure or f"aborted before launch: {abort_reason[0] or 'evaluation interrupted'}"
        timing_record = run_timing_records.get((scenario_index, run_index), {})
        capacity_failures = _named_capacity_failures(
            stack=active_run_stacks.get((scenario_index, run_index))
        )
        runs[run_index] = {
            "failure": failure,
            "turns": [],
            "capacity_failures": capacity_failures,
            "timing": {
                "started_at": timing_record.get("started_at"),
                "ended_at": time.time(),
                "concurrency": timing_record.get("concurrency", 0),
            },
        }
        capture_failures.append((scenario_index, run_index, _redact_diagnostics(
            f"{scenarios[scenario_index].name} run {run_index + 1}: {failure}"
        )))

    for scenario_index, case in enumerate(observations["cases"]):
        for run_index, observation in enumerate(case["runs"]):
            if observation is not None:
                continue
            failure = f"aborted before launch: {abort_reason[0] or 'run was not submitted'}"
            case["runs"][run_index] = {
                "failure": failure,
                "turns": [],
                "capacity_failures": [],
                "timing": {
                    "started_at": None,
                    "ended_at": time.time(),
                    "concurrency": 0,
                },
            }
            capture_failures.append((scenario_index, run_index, _redact_diagnostics(
                f"{scenarios[scenario_index].name} run {run_index + 1}: {failure}"
            )))

    observations["batch_timing"] = {
        "started_at": batch_started_at,
        "ended_at": time.time(),
        "wall_seconds": max(0.0, time.monotonic() - batch_started_monotonic),
        "concurrency_cap": concurrency_cap,
    }
    report = score_observations(observations, required_runs=run_count)
    for observation_case, report_case in zip(
        observations["cases"], report["cases"], strict=False
    ):
        if observation_case.get("name") in {"spanish-language-switch", "spanish-interpreter"}:
            report_case["first_spanish_lookup_ms"] = [
                run.get("first_spanish_lookup_ms") if isinstance(run, dict) else None
                for run in observation_case.get("runs", [])
            ]
        if observation_case.get("name") == "spanish-interpreter":
            run_phone_commands = [
                run.get("phone_commands") if isinstance(run, dict) else None
                for run in observation_case.get("runs", [])
            ]
            report_case["phone_commands"] = run_phone_commands
            for run_index, commands in enumerate(run_phone_commands, 1):
                if isinstance(commands, list) and not commands:
                    continue
                if isinstance(commands, list) and commands:
                    already_reported = any(
                        f"{observation_case['name']} run {run_index} " in failure
                        and "fake phone recorded" in failure.lower()
                        for failure in report_case["failures"]
                    )
                    if already_reported:
                        continue
                    message = (
                        f"{observation_case['name']} run {run_index}: "
                        "fake phone command log is not empty"
                    )
                else:
                    message = (
                        f"{observation_case['name']} run {run_index}: "
                        "fake phone command log is missing or invalid"
                    )
                report_case["failures"].append(message)
                report["failures"].append(message)
    for scenario_index, _run_index, message in capture_failures:
        report["failures"].append(message)
        if scenario_index < len(report["cases"]):
            report["cases"][scenario_index]["failures"].append(message)
    report["requested_model"] = requested_model
    _add_model_provenance(report, observations, requested_model)
    report["passed"] = not report["failures"]
    print(json.dumps(report, indent=2, sort_keys=True), flush=True)
    return 0 if report["passed"] else 1


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if arguments and arguments[0] == "eval":
        return _run_local_eval(arguments[1:])
    retain_caller_audio = "--retain-caller-audio" in arguments
    if arguments.count("--retain-caller-audio") > 1:
        raise RuntimeError("--retain-caller-audio may be specified only once")
    if retain_caller_audio:
        arguments.remove("--retain-caller-audio")
        evidence_path = os.environ.get("MENTAT_EVAL_RETAINED_EVIDENCE_DIR")
        if not evidence_path:
            raise RuntimeError("private retained-evidence directory is unavailable")
        retain_caller_audio_dir = Path(evidence_path)
    else:
        retain_caller_audio_dir = None
    retain_sms_audio_scenario = None
    if "--retain-sms-audio" in arguments:
        flag_index = arguments.index("--retain-sms-audio")
        if flag_index + 1 >= len(arguments) or arguments.count("--retain-sms-audio") != 1:
            raise RuntimeError("--retain-sms-audio requires one SMS scenario name")
        retain_sms_audio_scenario = arguments[flag_index + 1]
        if retain_sms_audio_scenario not in SMS_AUDIO_SCENARIOS:
            raise RuntimeError("audio retention is restricted to the SMS say-back scenarios")
        arguments = arguments[:flag_index] + arguments[flag_index + 2:]
        evidence_path = os.environ.get("MENTAT_EVAL_RETAINED_EVIDENCE_DIR")
        if not evidence_path:
            raise RuntimeError("private retained-evidence directory is unavailable")
        retain_sms_audio_dir = Path(evidence_path)
    else:
        retain_sms_audio_dir = None
    room, steps, room_close_after, barge_in, preconnect_timing, reply_language = _parse_arguments(
        arguments
    )
    capture = _run_remote_capture_with_fake_phone if "--fake-phone" in arguments else run_remote_capture
    capture_options = {"room_close_after": room_close_after}
    if retain_sms_audio_scenario is not None:
        capture_options.update({
            "retain_sms_audio_dir": retain_sms_audio_dir,
            "retain_sms_audio_scenario": retain_sms_audio_scenario,
        })
    if retain_caller_audio:
        capture_options["retain_caller_audio_dir"] = retain_caller_audio_dir
    if preconnect_timing is not None:
        capture_options["preconnect_timing"] = preconnect_timing
    if barge_in:
        capture_options["barge_in"] = barge_in
    if reply_language is not None:
        capture_options["reply_language"] = reply_language
    try:
        traces = asyncio.run(capture(room, steps, **capture_options))
    except NamedCapacityFailure as error:
        envelope = {"turns": [], "capacity_failure": error.capacity_failure}
        print(json.dumps(envelope, separators=(",", ":")), flush=True)
        return 127
    except PartialCaptureFailure as error:
        envelope = {"turns": error.turns, "failure": error.failure}
        print(json.dumps(envelope, separators=(",", ":")), flush=True)
        if "capacity_failure" in error.failure:
            return 127
        return int(_is_preflight_tts_capture_failure(error.turns, error.failure))
    print(json.dumps({"turns": traces}, separators=(",", ":")), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
