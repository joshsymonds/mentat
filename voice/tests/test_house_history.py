"""Offline history at the household speech provider boundaries."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import call, patch
from uuid import UUID

from livekit import rtc
from livekit.agents import stt
from livekit.plugins import elevenlabs, silero

from voice import house_speech
from voice.house_contract import Cancel, Mic, Response, Speaker
from voice.house_responses import Final
from voice.tests.test_house_speech import Stream


class HouseHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.key = UUID(int=1)
        self.session = f"voice-house-v1-{self.key}"
        self.reply = Response(self.key, UUID(int=2))
        self.history = self.enterContext(patch.object(house_speech, "history"))
        self.clock = self.enterContext(patch.object(house_speech, "time"))
        self.clock.monotonic.return_value = 100.0
        self.clock.perf_counter.return_value = 10.0
        self.scribe = Stream()
        self.enterContext(patch.object(elevenlabs.STT, "stream", return_value=self.scribe))
        self.enterContext(patch.object(silero.VAD, "load")).return_value.stream.side_effect = Stream
        self.synth = self.enterContext(patch.object(elevenlabs.TTS, "synthesize"))
        self.failed = asyncio.Event()
        self.speech = await house_speech.HouseSpeech.open(self.key, "private-key", self.failed.set)
        self.addAsyncCleanup(self.speech.close)
        self.settings = self.speech.profile.speech

    async def test_raw_recognition_precedes_filtering_and_only_queued_finals_are_inputs(self):
        await self.speech.push(Mic(self.key, 0, 0, 16000, b"\x1a\x15" * 320))
        rid = self.reply.response_id
        self.speech._next_segment = (rid, 0, ["a", "castle"])
        self.speech.reference(Speaker(self.key, 0, 0, 16000, bytes(640), rid))
        echo = "  A castle!\t"
        noise = " …\n"
        background = "  Cafe\u0301 lights "
        partial = "\tWait,  sì"
        correction = "  Wait,  sì!\n"
        followup = " 続けて。 "
        for interim, text in [(True, echo), (False, noise), (False, background),
                              (True, partial), (False, correction), (False, followup)]:
            kind = stt.SpeechEventType.INTERIM_TRANSCRIPT if interim else stt.SpeechEventType.FINAL_TRANSCRIPT
            self.scribe.output.put_nowait(SimpleNamespace(
                type=kind, alternatives=[SimpleNamespace(text=text, payload="private-payload")]))

        events = self.speech.events()
        self.assertEqual(await asyncio.wait_for(anext(events), 2), Final(self.key, 0, correction))
        self.assertEqual(await asyncio.wait_for(anext(events), 2), Final(self.key, 1, followup))
        self.assertTrue(self.speech._events.empty())
        await self.speech.close()
        await self.speech.close()
        stt_fields = dict(model=self.settings.stt_model, language=self.settings.language)
        self.assertEqual(self.history.call_args_list, [
            call(self.session, "session.open"),
            call(self.session, "stt.partial", text=echo, **stt_fields),
            call(self.session, "stt.ignored", text=echo, outcome="echo", **stt_fields),
            call(self.session, "stt.final", text=noise, **stt_fields),
            call(self.session, "stt.ignored", text=noise, outcome="no_words", **stt_fields),
            call(self.session, "stt.final", text=background, **stt_fields),
            call(self.session, "stt.ignored", text=background, outcome="playback", **stt_fields),
            call(self.session, "stt.partial", text=partial, **stt_fields),
            call(self.session, "stt.final", text=correction, **stt_fields),
            call(self.session, "turn.input", index=0, text=correction),
            call(self.session, "stt.final", text=followup, **stt_fields),
            call(self.session, "turn.input", index=1, text=followup),
            call(self.session, "session.close", metrics={"stt_audio_seconds": .02}),
        ])
        self.assertFalse(self.failed.is_set())
        self.synth.assert_not_called()

    async def test_stream_and_push_failures_do_not_expose_details_or_count_rejected_audio(self):
        with patch.object(self.scribe, "push_frame", side_effect=RuntimeError("private-error")):
            with self.assertRaisesRegex(RuntimeError, "private-error"):
                await self.speech.push(Mic(self.key, 0, 0, 16000, bytes(640)))
        self.scribe.output.put_nowait(None)
        await asyncio.wait_for(self.failed.wait(), 2)
        await self.speech.close()
        self.assertEqual(self.history.call_args_list, [
            call(self.session, "session.open"),
            call(self.session, "turn.error", outcome="speech_push"),
            call(self.session, "turn.error", outcome="stt_stream"),
            call(self.session, "session.close", metrics={"stt_audio_seconds": 0}),
        ])

    def tts_fields(self, text, index=0):
        return dict(turn=str(self.reply.response_id), index=index, text=text,
                    model=self.settings.tts_model, language=self.settings.language)

    async def test_one_pair_per_provider_request_across_sentence_continuations(self):
        first = " é" * 36 + " "
        second = "世界!\n"
        third = "\tMore… "
        streams = [Stream() for _ in range(3)]
        for stream in streams:
            for samples in (320, 80):
                frame = rtc.AudioFrame(bytes(samples * 2), 16000, 1, samples)
                stream.output.put_nowait(SimpleNamespace(frame=frame))
            stream.output.put_nowait(None)
        self.synth.side_effect = streams
        self.clock.perf_counter.side_effect = [10, 10.125, 10.25] * 3
        segments = []
        for sentence in (first + second, third):
            async for segment in self.speech.synthesize(self.reply, sentence, continuing=True):
                segments.append(segment)

        self.assertEqual([s.text for s in segments], [first, second, third])
        self.assertEqual([s.frames[0].sample_offset for s in segments], [0, 400, 800])
        self.assertTrue(all(s.closed for s in streams))
        expected = [call(self.session, "session.open")]
        for index, text in enumerate((first, second, third)):
            fields = self.tts_fields(text, index)
            expected.extend([
                call(self.session, "tts.input", **fields, metrics={"tts_characters": len(text)}),
                call(self.session, "tts.done", **fields, metrics={
                    "tts_first_audio_ms": 125, "tts_latency_ms": 250, "tts_synthesized_seconds": .025,
                }),
            ])
        self.assertEqual(self.history.call_args_list, expected)
        self.assertEqual(self.synth.call_args_list, [
            call(text, conn_options=house_speech.NO_RETRY) for text in (first, second, third)])

    async def test_cancel_records_partial_synthesis_and_one_turn_cancellation(self):
        stream = self.synth.return_value = Stream()
        stream.output.put_nowait(SimpleNamespace(frame=rtc.AudioFrame(bytes(640), 16000, 1, 320)))
        text = " Still speaking…"
        pending = asyncio.create_task(anext(self.speech.synthesize(self.reply, text), None))
        await asyncio.wait_for(stream.reading.wait(), 2)
        self.clock.perf_counter.return_value = 10.5
        cancel = Cancel(self.key, self.reply.response_id)
        await self.speech.cancel(cancel)
        await self.speech.cancel(cancel)
        self.assertIsNone(await pending)
        self.assertTrue(stream.closed)
        self.assertFalse(self.failed.is_set())
        self.assertEqual(self.history.call_args_list, [
            call(self.session, "session.open"),
            call(self.session, "tts.input", **self.tts_fields(text), metrics={"tts_characters": len(text)}),
            call(self.session, "turn.cancel", turn=str(self.reply.response_id)),
            call(self.session, "tts.interrupted", **self.tts_fields(text), metrics={
                "tts_first_audio_ms": 0, "tts_latency_ms": 500, "tts_synthesized_seconds": .02,
            }),
        ])

    async def test_synthesis_failure_propagates_without_recording_exception_or_retrying(self):
        self.synth.side_effect = RuntimeError("private-error")
        text = " Hello! "
        with self.assertRaisesRegex(RuntimeError, "private-error"):
            await anext(self.speech.synthesize(self.reply, text))
        self.assertTrue(self.failed.is_set())
        self.synth.assert_called_once_with(text, conn_options=house_speech.NO_RETRY)
        self.assertEqual(self.history.call_args_list, [
            call(self.session, "session.open"),
            call(self.session, "tts.input", **self.tts_fields(text), metrics={"tts_characters": len(text)}),
            call(self.session, "tts.error", **self.tts_fields(text),
                 metrics={"tts_latency_ms": 0, "tts_synthesized_seconds": 0}),
        ])
