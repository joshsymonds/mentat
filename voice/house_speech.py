"""Conversation-local household Speech and Synthesis ports."""

import asyncio
import re
import time
from collections.abc import AsyncIterator, Callable
from difflib import SequenceMatcher
from uuid import UUID

import aiohttp
import numpy as np
from livekit import rtc
from livekit.agents import APIConnectOptions, stt, vad
from livekit.plugins import elevenlabs, silero

if __package__:
    from . import profiles
    from .house_contract import Cancel, Mic, Response, Speaker
    from .house_ports import Onset, Segment
    from .house_responses import Final
    from .voice_history import history
else:
    import profiles
    from house_contract import Cancel, Mic, Response, Speaker
    from house_ports import Onset, Segment
    from house_responses import Final
    from voice_history import history

RATE = 16000
FRAME_BYTES = 640  # 20 ms
NO_RETRY = APIConnectOptions(max_retry=0)
# Allow for playout buffering and the recognizer's one-second commit delay.
ECHO_TAIL = 2.0
INTERRUPT_WORDS = {"stop", "wait", "pause", "cancel", "actually", "enough"}
ECHO_FILLERS = {"a", "an", "the", "um", "uh"}


def words(text):
    return re.findall(r"\w+", text.casefold())


def explicit_correction(tokens):
    # "No" alone and narrative phrases like "no one" are too ambiguous.
    if tokens[:1] == ["no"]:
        tokens = tokens[1:]
    return bool(tokens and (tokens[0] in INTERRUPT_WORDS or tokens[:2] == ["make", "it"]))


def repeats_reply(tokens, spoken):
    """Match an excerpt of the recent reply, including a clipped last word."""
    if not tokens or not spoken:
        return False
    n = len(tokens)
    if n > len(spoken) + 1:
        return False
    # A transcript can end in the middle of a word. A single misspelling
    # also needs corroboration from another word in the same excerpt.
    for start in range(len(spoken) - n + 1):
        differences = []
        for i, word in enumerate(tokens):
            source = spoken[start+i]
            if word == source or (n > 1 and i == n-1 and source.startswith(word)):
                continue
            differences.append((word, source))
            if len(differences) > 1:
                break
        if not differences:
            return True
        if len(differences) == 1 and n >= 2:
            word, source = differences[0]
            if word in INTERRUPT_WORDS:
                continue
            if (n >= 4 and word in ECHO_FILLERS and source in ECHO_FILLERS
                    or SequenceMatcher(None, word, source).ratio() >= .75):
                return True
    # Recognizers also drop or insert a short word in a longer phrase.
    if n >= 5 and not any(word in INTERRUPT_WORDS for word in tokens):
        for length in (n-1, n+1):
            for start in range(len(spoken) - length + 1):
                excerpt = spoken[start:start+length]
                short, long = (excerpt, tokens) if length < n else (tokens, excerpt)
                pos = next((i for i, word in enumerate(short) if word != long[i]), len(short))
                if long[pos] in ECHO_FILLERS and short[pos:] == long[pos+1:]:
                    return True
    return False


async def bounded_close(*operations):
    tasks = [asyncio.ensure_future(op) for op in operations]
    done, pending = await asyncio.wait(tasks, timeout=2)
    for task in pending:
        task.cancel()
        task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
    errors = [t.exception() for t in done if not t.cancelled() and t.exception()]
    if pending:
        raise TimeoutError("household cleanup stalled")
    if errors:
        raise errors[0]


def pieces(text: str):
    """One prosodic unit per request, bounded for the 20 s PCM budget."""
    while text:
        limit = min(len(text), 240)
        for n, match in enumerate(re.finditer(r"\S+", text[:limit])):
            if n == 36:
                limit = match.start()
                break
        if limit == len(text):
            break
        # Leave both sides of a long sentence enough context for phrasing.
        clauses = [m.end() for m in re.finditer(r"(?:[,;:]\s+|[—–]\s*)", text[:limit])
                   if m.end() >= limit // 3]
        if clauses:
            end = min(clauses, key=lambda i: abs(i - len(text) // 2))
        else:
            end = max((m.end() for m in re.finditer(r"\s+", text[:limit])), default=limit)
        yield text[:end]
        text = text[end:]
    if text:
        yield text


class HouseSpeech:
    def __init__(self, interaction_id: UUID, failed: Callable[[], None]):
        self.id = interaction_id
        self._session = f"voice-house-v1-{interaction_id}"
        self.profile = profiles.household()
        self.instructions = profiles.household_instructions()
        self._failed = failed
        self._resources = []
        self._readers = []
        self._events = asyncio.Queue(maxsize=32)
        self._reference = b""
        self._spoken = []
        self._next_segment = None
        self._echo_until = 0.0
        self._playing = None
        self._partial = []
        self._near_until = 0.0
        self._capture = b""
        self._sequence = self._samples = 0
        self._stt_samples = 0
        self._retired = set()
        self._last_cancel = None
        self._continuation = None
        self._active = self._generation = None
        self._closed = False
        self._error = None

    @classmethod
    async def open(cls, interaction_id: UUID, api_key: str, failed: Callable[[], None]):
        if not api_key or not api_key.strip():
            raise ValueError("explicit speech credentials required")
        self = cls(interaction_id, failed)
        options = self.profile.speech
        # The pinned dialogue endpoint only supports native speed.
        if options.speed != 1.0:
            raise ValueError("unsupported household speed")
        self._http = aiohttp.ClientSession()
        history(self._session, "session.open")
        try:
            recognizer = elevenlabs.STT(
                api_key=api_key, model=options.stt_model, language_code=options.language,
                server_vad={"vad_silence_threshold_secs": 1.0}, tag_audio_events=False,
                sample_rate=RATE, enable_logging=False, http_session=self._http,
            )
            self._resources.append(recognizer)
            self._tts = elevenlabs.TTS(
                api_key=api_key, model=options.tts_model, voice_id=options.voice_id,
                language=options.language, encoding="pcm_16000", enable_logging=False,
                http_session=self._http,
            )
            self._resources.append(self._tts)
            self._vad = silero.VAD.load().stream()
            self._resources.append(self._vad)
            self._scribe = recognizer.stream(conn_options=NO_RETRY)
            self._resources.append(self._scribe)
            self._readers = [asyncio.create_task(self._read(s)) for s in (self._vad, self._scribe)]
            return self
        except BaseException:
            history(self._session, "turn.error", outcome="speech_open")
            await self.close()
            raise

    def _check(self, event):
        if self._closed or event.interaction_id != self.id or event.version != "house-v1":
            raise ValueError("inactive or foreign speech stream")

    async def _read(self, stream):
        number = 0
        try:
            async for event in stream:
                if self._closed:
                    return
                playing = self._playing is not None
                now = time.monotonic()
                recent = playing or now < self._echo_until
                if stream is self._vad:
                    if not recent and event.type == vad.VADEventType.START_OF_SPEECH:
                        self._events.put_nowait(Onset(self.id))
                    elif (playing and event.type == vad.VADEventType.INFERENCE_DONE
                          and event.speaking and event.speech_duration >= .16
                          and event.probability >= .7 and any(self._capture)
                          and not self._echo(self._capture, .5)):
                        # Keep the evidence through the provider's commit delay.
                        self._near_until = now + ECHO_TAIL
                elif stream is self._scribe and event.type in (
                        stt.SpeechEventType.INTERIM_TRANSCRIPT, stt.SpeechEventType.FINAL_TRANSCRIPT):
                    text = event.alternatives[0].text
                    interim = event.type == stt.SpeechEventType.INTERIM_TRANSCRIPT
                    settings = self.profile.speech
                    transcript = dict(text=text, model=settings.stt_model, language=settings.language)
                    history(self._session, "stt.partial" if interim else "stt.final", **transcript)
                    tokens = words(text)
                    near = now < self._near_until
                    previous, self._partial = self._partial, []
                    if not interim:
                        self._near_until = 0.0
                    if not tokens or (recent and repeats_reply(tokens, self._spoken)):
                        history(self._session, "stt.ignored", **transcript,
                                outcome="echo" if tokens else "no_words")
                        continue
                    if interim:
                        # An expanding hypothesis must preserve two words of
                        # independent speech. Duplicates and revisions don't count.
                        if playing and near:
                            if (len(previous) >= 2 and len(tokens) > len(previous)
                                    and tokens[:len(previous)] == previous):
                                self.playback_ended()
                                self._events.put_nowait(Onset(self.id))
                            else:
                                self._partial = tokens
                        continue
                    if playing and not (near or explicit_correction(tokens)):
                        history(self._session, "stt.ignored", **transcript, outcome="playback")
                        continue
                    if playing:
                        self.playback_ended()
                    # Final already interrupts the active reply. A separate
                    # Onset here would cancel before the correction is queued.
                    self._events.put_nowait(Final(self.id, number, text))
                    history(self._session, "turn.input", index=number, text=text)
                    number += 1
            raise ConnectionError("speech stream ended")
        except Exception as error:
            if not self._closed:
                history(self._session, "turn.error",
                        outcome="vad_stream" if stream is self._vad else "stt_stream")
                self._error = error
                self._failed()

    async def events(self) -> AsyncIterator[Onset | Final]:
        while not self._closed:
            event = await self._events.get()
            if event is None:
                break
            yield event
        if self._error is not None:
            raise self._error

    def reference(self, frame: Speaker):
        self._check(frame)
        if frame.rate_hz != RATE or len(frame.pcm_s16le) > FRAME_BYTES:
            raise ValueError("unexpected reference rate")
        self._reference = (self._reference + frame.pcm_s16le)[-2 * RATE:]
        now = time.monotonic()
        if now >= self._echo_until:
            self._spoken.clear()
        self._playing = frame.response_id
        self._echo_until = now + ECHO_TAIL
        if self._next_segment and self._next_segment[:2] == (frame.response_id, frame.sequence):
            self._spoken = (self._spoken + self._next_segment[2])[-64:]
            self._next_segment = None

    def playback_ended(self):
        self._playing = None
        self._near_until = 0.0
        self._partial = []

    def _echo(self, pcm, threshold=.95):
        # Reject strongly correlated copies even across packet boundaries.
        if not pcm or len(self._reference) < len(pcm):
            return False
        mic = np.frombuffer(pcm, "<i2").astype(float)
        ref = np.frombuffer(self._reference, "<i2").astype(float)
        energy = np.concatenate(([0.0], np.cumsum(ref * ref)))
        power = energy[len(mic):] - energy[:-len(mic)]
        return np.any(np.correlate(ref, mic)**2 > threshold**2 * power * (mic @ mic))

    async def push(self, frame: Mic):
        self._check(frame)
        pcm = frame.pcm_s16le
        if (type(frame) is not Mic or frame.rate_hz != RATE or not 160 <= len(pcm) <= FRAME_BYTES
                or (frame.sequence, frame.sample_offset) != (self._sequence, self._samples)):
            raise ValueError("invalid processed microphone stream")
        self._sequence += 1
        self._samples += len(pcm) // 2
        # Weaker copies still go to Scribe, but cannot establish voice
        # activity on their own. Compare across 100 ms for that decision:
        # short voiced packets often correlate even between different people.
        self._capture = (self._capture + pcm)[-2 * RATE // 10:]
        if self._echo(pcm):
            pcm = bytes(len(pcm))
        audio = rtc.AudioFrame(pcm, RATE, 1, len(pcm) // 2)
        try:
            for stream in (self._vad, self._scribe):
                # Pinned LiveKit push_frame uses an unbounded Chan and has no drain.
                if stream._input_ch.qsize() >= 100:
                    raise BufferError("speech provider fell behind")
                stream.push_frame(audio)
        except Exception:
            history(self._session, "turn.error", outcome="speech_push")
            raise
        self._stt_samples += len(pcm) // 2

    async def _segment(self, response, text, sequence, offset, index):
        settings = self.profile.speech
        details = dict(turn=str(response.response_id), index=index, text=text,
                       model=settings.tts_model, language=settings.language)
        history(self._session, "tts.input", **details, metrics={"tts_characters": len(text)})
        started = time.perf_counter()
        pcm = bytearray()
        metrics = {}
        terminal = "tts.error"
        try:
            stream = self._tts.synthesize(text, conn_options=NO_RETRY)
            try:
                async for chunk in stream:
                    frame = chunk.frame
                    if (frame.sample_rate != RATE or frame.num_channels != 1
                            or len(pcm) + frame.data.nbytes > 2 * RATE * 20):
                        raise ValueError("invalid or excessive synthesis")
                    if not pcm and frame.data.nbytes:
                        metrics["tts_first_audio_ms"] = round((time.perf_counter() - started) * 1000)
                    pcm.extend(frame.data.cast("B"))
            finally:
                await bounded_close(stream.aclose())
            if not pcm:
                raise ValueError("empty synthesis")
            segment = Segment(text, tuple(
                Speaker(self.id, sequence + i, offset + start // 2, RATE,
                        bytes(pcm[start:start + FRAME_BYTES]), response.response_id)
                for i, start in enumerate(range(0, len(pcm), FRAME_BYTES))
            ))
            terminal = "tts.done"
            return segment
        except asyncio.CancelledError:
            terminal = "tts.interrupted"
            raise
        finally:
            metrics["tts_synthesized_seconds"] = len(pcm) / (2 * RATE)
            metrics["tts_latency_ms"] = round((time.perf_counter() - started) * 1000)
            history(self._session, terminal, **details, metrics=metrics)

    async def synthesize(self, response: Response, text: str, *, continuing=False) -> AsyncIterator[Segment]:
        self._check(response)
        if type(response) is not Response or self._active or response.response_id in self._retired:
            raise ValueError("invalid or overlapping generation")
        if not text.strip():
            raise ValueError("missing synthesis text")
        sequence = offset = index = 0
        if self._continuation:
            previous, seq, samples, count = self._continuation
            if previous == response and continuing:
                sequence, offset, index = seq, samples, count
            else:
                self._retired.add(previous.response_id)
                if previous == response:
                    raise ValueError("replayed response")
            self._continuation = None
        self._active = response
        try:
            for piece in pieces(text):
                if self._closed or response.response_id in self._retired:
                    break
                self._generation = asyncio.create_task(
                    self._segment(response, piece, sequence, offset, index))
                try:
                    segment = await self._generation
                except asyncio.CancelledError:
                    if self._closed or response.response_id in self._retired:
                        return
                    raise
                finally:
                    if self._active == response:
                        self._generation = None
                if self._closed or response.response_id in self._retired:
                    break
                # Only add text to the echo reference once its first frame
                # is actually enqueued. Never compare against unsent segments.
                self._next_segment = (response.response_id, sequence, words(segment.text))
                sequence += len(segment.frames)
                offset += sum(len(f.pcm_s16le) // 2 for f in segment.frames)
                index += 1
                yield segment
            if continuing and response.response_id not in self._retired:
                self._continuation = response, sequence, offset, index
        except Exception:
            self._failed()
            raise
        finally:
            if not self._continuation:
                self._retired.add(response.response_id)
            if self._active == response:
                self._active = None

    async def cancel(self, event: Cancel):
        self._check(event)
        if type(event) is not Cancel:
            raise ValueError("expected response cancellation")
        # A satellite cancellation can reach both the room and the controller.
        if self._last_cancel != event.response_id:
            history(self._session, "turn.cancel", turn=str(event.response_id))
            self._last_cancel = event.response_id
        self._retired.add(event.response_id)
        if self._playing == event.response_id:
            self.playback_ended()
        if self._active and self._active.response_id == event.response_id:
            generation = self._generation
            self._active = self._generation = None
            if generation:
                generation.cancel()
                await bounded_close(generation)

    async def close(self):
        if self._closed:
            return
        self._closed = True
        self._spoken.clear()
        self._capture = b""
        self._partial.clear()
        self._next_segment = None
        self._reference = b""
        tasks = list(self._readers)
        if self._generation:
            self._generation.cancel()
            tasks.append(self._generation)
        for task in self._readers:
            task.cancel()
        while not self._events.empty():
            self._events.get_nowait()
        self._events.put_nowait(None)
        try:
            await bounded_close(*tasks, self._http.close(), *(r.aclose() for r in self._resources))
        finally:
            # Scribe is continuous. Count submitted audio once, including silence
            # and speech that never produced a final.
            history(self._session, "session.close", metrics={"stt_audio_seconds": self._stt_samples / RATE})
