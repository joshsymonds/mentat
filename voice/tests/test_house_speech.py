import asyncio
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from livekit import rtc
from livekit.agents import stt, vad
from livekit.plugins import elevenlabs, silero

from voice import profiles
from voice.house_contract import Approval, Admission, Cancel, Mic, Progress, Response, Speaker, Teardown
from voice.house_ports import Observation
from voice.house_responses import Final, Local
from voice.house_room import HouseRoom
from voice.house_rooms import ApprovedStart, HouseRooms, Participant


class Stream:
    def __init__(self):
        self._input_ch = asyncio.Queue()
        self.output = asyncio.Queue()
        self.closed = False
        self.reading = asyncio.Event()

    def push_frame(self, audio):
        self._input_ch.put_nowait(bytes(audio.data))

    def __aiter__(self):
        return self

    async def __anext__(self):
        self.reading.set()
        item = await self.output.get()
        if item is None:
            raise StopAsyncIteration
        return item

    async def aclose(self):
        self.closed = True


class HouseSpeechTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 100
        self.registry = HouseRooms("trusted", b"k" * 32, lambda: self.now)
        self.sent = []
        self.requested = asyncio.Event()
        self.interrupted = []
        self.scribe = self.enterContext(patch.object(elevenlabs.STT, "stream", side_effect=lambda **kw: Stream()))
        self.vad = self.enterContext(patch.object(silero.VAD, "load"))
        self.vad.return_value.stream.side_effect = Stream

    def send(self, event):
        self.sent.append(event)
        if isinstance(event, Final):
            self.requested.set()

    def issue(self):
        grant = self.registry.issue(ApprovedStart.WAKE, "sat", "device", "Kitchen")
        i = grant.identity
        attrs = Admission(i, i.room, i.participant, Approval.HOUSEHOLD).projection()
        return grant, Observation(i.room, (Participant(i.participant, "sid", attrs),), "sid")

    async def open(self, grant, obs, key="explicit"):
        room = await HouseRoom.open(self.registry, grant, obs, api_key=key,
                                    send=self.send, interrupted=self.interrupted.append)
        self.addAsyncCleanup(room.close)
        return room

    async def test_verified_membership_precedes_provider_audio(self):
        grant, obs = self.issue()
        self.now += 60
        with self.assertRaises(ValueError):
            await self.open(grant, obs)
        grant, obs = self.issue()
        with self.assertRaises(ValueError):
            await self.open(grant, replace(obs, sender_sid="other"))
        with self.assertRaises(ValueError):
            await self.open(grant, obs)
        grant, obs = self.issue()
        with self.assertRaises(ValueError):
            await self.open(grant, replace(obs, room="unknown"))
        self.vad.assert_not_called()
        self.scribe.assert_not_called()
        room = await self.open(grant, obs)
        with self.assertRaises(ValueError):
            await self.open(grant, obs)
        mic = Mic(grant.identity.interaction_id, 0, 0, 16000, bytes(640))
        with self.assertRaises(ValueError):
            await room.receive(replace(obs, sender_sid="foreign"), mic)
        self.assertTrue(room.speech._scribe._input_ch.empty())
        self.assertTrue(room.speech._scribe.closed)

    async def test_house_stt_and_tts_exclude_phone_context(self):
        with self.assertRaises(ValueError):
            await self.open(*self.issue(), key="")
        speech = (await self.open(*self.issue())).speech
        self.assertEqual(speech.profile, profiles.household())
        self.assertEqual(speech.instructions, profiles.household_instructions())
        settings = speech.profile.speech
        recognition = speech._resources[0]._opts
        synthesis = speech._tts._opts
        self.assertEqual((recognition.model_id, recognition.language_code, recognition.api_key),
                         (settings.stt_model, settings.language, "explicit"))
        self.assertFalse(recognition.keyterms or recognition.previous_text or recognition.enable_logging)
        self.assertEqual((synthesis.model, synthesis.voice_id,
                          synthesis.language, synthesis.api_key),
                         (settings.tts_model, settings.voice_id, settings.language, "explicit"))
        self.assertFalse(synthesis.pronunciation_dictionary_locators or synthesis.enable_logging)

    async def test_overlap_keeps_first_samples_and_rejects_echo(self):
        grant, obs = self.issue()
        room = await self.open(grant, obs)
        key, rid = grant.identity.interaction_id, UUID(int=2)
        echo = bytes(range(160)) * 4
        speaker = Speaker(key, 0, 0, 16000, echo, rid)
        await room.enqueue(speaker)
        self.assertEqual(self.sent, [speaker])
        speech = room.speech
        first, second = b"\x20\x10" * 320, b"\x00\x05" * 320
        for i, pcm in enumerate((echo, first, second)):
            await room.receive(obs, Mic(key, i, i * 320, 16000, pcm))
        for stream in (speech._vad, speech._scribe):
            self.assertEqual([stream._input_ch.get_nowait() for _ in range(3)], [bytes(640), first, second])
        events = speech.events()
        speech._vad.output.put_nowait(SimpleNamespace(type=vad.VADEventType.START_OF_SPEECH))
        speech._scribe.output.put_nowait(SimpleNamespace(
            type=stt.SpeechEventType.INTERIM_TRANSCRIPT, alternatives=[SimpleNamespace(text="No")]))
        await asyncio.sleep(0)
        self.assertTrue(speech._events.empty())
        for text in ("No, wait", "the kitchen"):
            speech._scribe.output.put_nowait(SimpleNamespace(
                type=stt.SpeechEventType.FINAL_TRANSCRIPT, alternatives=[SimpleNamespace(text=text)]))
        final = await anext(events)
        self.assertEqual(final, Final(key, 0, "No, wait"))
        self.assertEqual(await anext(events), Final(key, 1, "the kitchen"))
        progress = Progress(key, rid, 157)
        await room.receive(obs, progress)
        self.assertEqual(await anext(room.progress()), progress)
        decision = asyncio.create_task(room.decide(final))
        cancel = Cancel(key, rid)
        await room.receive(obs, cancel)
        self.assertEqual(self.interrupted, [cancel])
        self.assertIn(cancel, self.sent)
        await self.requested.wait()
        self.assertEqual(self.sent[-1], final)
        await room.decision(obs, final, Local.HANDLED)
        self.assertIs(await decision, Local.HANDLED)
        with self.assertRaises(ValueError):
            await room.decision(obs, final, Local.UNHANDLED)

    async def test_only_one_exact_superseded_decision_is_ignored(self):
        for invalid in ("duplicate", "altered", "foreign"):
            with self.subTest(invalid=invalid):
                grant, obs = self.issue()
                room = await self.open(grant, obs)
                prior = Final(grant.identity.interaction_id, 0, "timer")
                fresh = Final(grant.identity.interaction_id, 1, "story")
                self.requested.clear()
                old = asyncio.create_task(room.decide(prior))
                await asyncio.wait_for(self.requested.wait(), 2)
                new = asyncio.create_task(room.decide(fresh))
                self.assertIs(await asyncio.wait_for(old, 2), Local.UNCERTAIN)
                if invalid == "duplicate":
                    await room.decision(obs, prior, Local.UNHANDLED)
                    self.assertFalse(new.done())
                elif invalid == "altered":
                    prior = replace(prior, text="different")
                else:
                    obs = replace(obs, sender_sid="wrong-peer")
                with self.assertRaises((ValueError, PermissionError)):
                    await room.decision(obs, prior, Local.HANDLED)
                self.assertIs(await asyncio.wait_for(new, 2), Local.UNCERTAIN)
                self.assertTrue(room.speech._closed)

    async def test_playback_interruption_needs_words_distinct_from_reply(self):
        grant, obs = self.issue()
        room = await self.open(grant, obs)
        speech = room.speech
        key = grant.identity.interaction_id
        reply = Response(key, UUID(int=3))
        stream = Stream()
        stream.output.put_nowait(SimpleNamespace(frame=rtc.AudioFrame(bytes(640), 16000, 1, 320)))
        stream.output.put_nowait(None)
        with patch.object(elevenlabs.TTS, "synthesize", return_value=stream):
            async for segment in speech.synthesize(reply, "Once upon a time, in a castle."):
                await room.enqueue(segment.frames[0])

        def transcript(kind, text):
            speech._scribe.output.put_nowait(SimpleNamespace(
                type=kind, alternatives=[SimpleNamespace(text=text)]))

        # The satellite can feed a distorted copy back long enough to
        # trigger both local VAD and a Scribe partial. Never route that text.
        speech._vad.output.put_nowait(SimpleNamespace(type=vad.VADEventType.START_OF_SPEECH))
        await asyncio.sleep(0)
        self.assertTrue(speech._events.empty())
        transcript(stt.SpeechEventType.INTERIM_TRANSCRIPT, "Once up")
        transcript(stt.SpeechEventType.INTERIM_TRANSCRIPT, "Once apon a")
        transcript(stt.SpeechEventType.INTERIM_TRANSCRIPT, "Once upon a time in a cast")
        transcript(stt.SpeechEventType.FINAL_TRANSCRIPT, "Once upon the time in a castle.")
        transcript(stt.SpeechEventType.FINAL_TRANSCRIPT, "...")
        transcript(stt.SpeechEventType.INTERIM_TRANSCRIPT, "Once upon")
        transcript(stt.SpeechEventType.FINAL_TRANSCRIPT, "Once upon a time!")
        await asyncio.sleep(0)
        self.assertTrue(speech._events.empty())
        transcript(stt.SpeechEventType.INTERIM_TRANSCRIPT, "Make it")
        transcript(stt.SpeechEventType.INTERIM_TRANSCRIPT, "Make it shorter")
        await asyncio.sleep(0)
        self.assertTrue(speech._events.empty())
        transcript(stt.SpeechEventType.FINAL_TRANSCRIPT, "Make it shorter")
        self.assertEqual(await anext(speech.events()), Final(key, 0, "Make it shorter"))

    def test_spoken_boundaries_across_text_deltas(self):
        from voice.house_worker import SpeechChunker

        chunks = SpeechChunker()
        self.assertEqual(chunks.feed("Dr. M. Bell measured 3."), [])
        self.assertEqual(chunks.feed("25 miles. Next."), ["Dr. M. Bell measured 3.25 miles.", " Next."])

    async def test_distorted_echo_cannot_establish_independent_speech(self):
        import numpy as np

        grant, obs = self.issue()
        room = await self.open(grant, obs)
        speech = room.speech
        key, rid = grant.identity.interaction_id, UUID(int=17)
        rng = np.random.default_rng(7)
        for i in range(5):
            source = rng.integers(-5000, 5000, 320)
            mic = source + rng.integers(-4000, 4000, 320)
            await room.enqueue(Speaker(key, i, i*320, 16000, source.astype("<i2").tobytes(), rid))
            for j, part in enumerate(np.split(mic, 4)):
                n = i * 4 + j
                await speech.push(Mic(key, n, n*80, 16000, part.astype("<i2").tobytes()))
        speech._vad.output.put_nowait(SimpleNamespace(
            type=vad.VADEventType.INFERENCE_DONE, speaking=True, speech_duration=.32, probability=.95))
        await asyncio.sleep(0)
        speech._scribe.output.put_nowait(SimpleNamespace(
            type=stt.SpeechEventType.FINAL_TRANSCRIPT, alternatives=[SimpleNamespace(text="A distant hill")]))
        await asyncio.sleep(0)
        self.assertTrue(speech._events.empty())

    async def test_natural_interruption_stops_early_and_routes_only_final(self):
        from voice.house_ports import Onset
        from voice.house_speech import words

        grant, obs = self.issue()
        room = await self.open(grant, obs)
        speech = room.speech
        key, rid = grant.identity.interaction_id, UUID(int=7)
        speech._next_segment = (rid, 0, words("The King had never visited that village."))
        await room.enqueue(Speaker(key, 0, 0, 16000, bytes(640), rid))

        await speech.push(Mic(key, 0, 0, 16000, bytes(range(160)) * 4))

        def partial(text):
            speech._scribe.output.put_nowait(SimpleNamespace(
                type=stt.SpeechEventType.INTERIM_TRANSCRIPT, alternatives=[SimpleNamespace(text=text)]))

        speech._vad.output.put_nowait(SimpleNamespace(
            type=vad.VADEventType.INFERENCE_DONE, speaking=True, speech_duration=.32, probability=.95))
        await asyncio.sleep(0)
        for guess in ("The King", "The King had", "The King had never", "Tell me", "Tell me"):
            partial(guess)
        await asyncio.sleep(0)
        self.assertTrue(speech._events.empty())
        partial("Tell me more")
        partial("Tell me more about the")
        await asyncio.sleep(0)
        self.assertEqual(speech._events.get_nowait(), Onset(key))
        self.assertTrue(speech._events.empty())
        await speech.cancel(Cancel(key, rid))
        text = "Tell me more about the King."
        speech._scribe.output.put_nowait(SimpleNamespace(
            type=stt.SpeechEventType.FINAL_TRANSCRIPT, alternatives=[SimpleNamespace(text=text)]))
        await asyncio.sleep(0)
        self.assertEqual(speech._events.get_nowait(), Final(key, 0, text))
        self.assertTrue(speech._events.empty())

    async def test_unprompted_questions_and_statements_can_interrupt_without_partials(self):
        from voice.house_speech import words

        grant, obs = self.issue()
        room = await self.open(grant, obs)
        speech = room.speech
        key = grant.identity.interaction_id
        for n, text in enumerate(("Tell me more about the King.", "Where was he born?",
                                  "I think she was right.", "Faster!")):
            rid = UUID(int=10+n)
            speech._next_segment = (rid, 0, words("The King had never visited that village."))
            await room.enqueue(Speaker(key, 0, 0, 16000, bytes(640), rid))
            await speech.push(Mic(key, n, n*320, 16000, bytes(range(160)) * 4))
            speech._vad.output.put_nowait(SimpleNamespace(
                type=vad.VADEventType.INFERENCE_DONE, speaking=True, speech_duration=.32, probability=.95))
            await asyncio.sleep(0)
            speech._scribe.output.put_nowait(SimpleNamespace(
                type=stt.SpeechEventType.FINAL_TRANSCRIPT, alternatives=[SimpleNamespace(text=text)]))
            await asyncio.sleep(0)
            self.assertEqual(speech._events.get_nowait(), Final(key, n, text))

    def test_synthesis_keeps_sentences_and_prefers_clause_breaks(self):
        from voice.house_speech import pieces

        sentence = ("The King led the expedition to a small village on the other side of the "
                    "mountain where his oldest friend had built a home.")
        self.assertEqual(list(pieces(sentence)), [sentence])
        first = sentence[:-1] + ", "
        second = "and " + sentence
        self.assertEqual(list(pieces(first + second)), [first, second])
        for text in ("a " * 105, "x" * 800):
            parts = list(pieces(text))
            self.assertEqual("".join(parts), text)
            self.assertTrue(all(len(s) <= 240 and len(s.split()) <= 36 for s in parts))

    async def test_revised_partial_cannot_cancel_an_uninterrupted_story(self):
        grant, obs = self.issue()
        room = await self.open(grant, obs)
        speech = room.speech
        key = grant.identity.interaction_id
        rid = UUID(int=6)
        speech._next_segment = (rid, 0, ["the", "train", "rounded", "a", "bend"])
        await room.enqueue(Speaker(key, 0, 0, 16000, bytes(640), rid))

        def transcript(kind, text):
            speech._scribe.output.put_nowait(SimpleNamespace(
                type=kind, alternatives=[SimpleNamespace(text=text)]))

        # A temporary interpretation may be revised, repeated or abandoned.
        for guess in ("No", "No", "Actually", "Wait", "Stop", "Make it"):
            transcript(stt.SpeechEventType.INTERIM_TRANSCRIPT, guess)
        transcript(stt.SpeechEventType.FINAL_TRANSCRIPT, "The train rounded a bend")
        transcript(stt.SpeechEventType.FINAL_TRANSCRIPT, "No one saw it coming")
        await asyncio.sleep(0)
        self.assertTrue(speech._events.empty())
        self.assertEqual(speech._playing, rid)
        await room.enqueue(Speaker(key, 1, 320, 16000, bytes(640), rid))
        transcript(stt.SpeechEventType.FINAL_TRANSCRIPT, "Stop.")
        await asyncio.sleep(0)
        self.assertEqual(speech._events.get_nowait(), Final(key, 0, "Stop."))
        self.assertTrue(speech._events.empty())

    async def test_unrelated_words_cannot_interrupt_a_story_or_start_a_new_turn(self):
        grant, obs = self.issue()
        room = await self.open(grant, obs)
        speech = room.speech
        key = grant.identity.interaction_id
        rid = UUID(int=5)
        speech._next_segment = (rid, 0, ["wait", "for", "the", "train"])
        await room.enqueue(Speaker(key, 0, 0, 16000, bytes(640), rid))

        def transcript(kind, text):
            speech._scribe.output.put_nowait(SimpleNamespace(
                type=kind, alternatives=[SimpleNamespace(text=text)]))

        for fragment in ("Wait", "Wait for the train", "way over there", "the light", "mist"):
            transcript(stt.SpeechEventType.INTERIM_TRANSCRIPT, fragment)
            transcript(stt.SpeechEventType.FINAL_TRANSCRIPT, fragment)
        await asyncio.sleep(0)
        self.assertTrue(speech._events.empty())
        # Even a long gap between sentences is part of the same playback.
        speech._echo_until = 0
        speech._vad.output.put_nowait(SimpleNamespace(type=vad.VADEventType.START_OF_SPEECH))
        transcript(stt.SpeechEventType.FINAL_TRANSCRIPT, "unrelated noise")
        await asyncio.sleep(0)
        self.assertTrue(speech._events.empty())
        transcript(stt.SpeechEventType.INTERIM_TRANSCRIPT, "Actually")
        transcript(stt.SpeechEventType.FINAL_TRANSCRIPT, "Actually, a boat")
        await asyncio.sleep(0)
        self.assertEqual(speech._events.get_nowait(), Final(key, 0, "Actually, a boat"))

    def test_echo_tolerance_preserves_corrections(self):
        from voice.house_speech import repeats_reply, words

        spoken = words("Turn on the lights in the kitchen.")
        for echo in ("turn on the lights in the kit", "on the lights in kitchen",
                     "turn on the lights in uh the kitchen"):
            self.assertTrue(repeats_reply(words(echo), spoken))
        for correction in ("Turn off the lights in the kitchen", "turn on the lights in the hall",
                           "turn on the lights in the kitchen stop", "stop", "no wait"):
            self.assertFalse(repeats_reply(words(correction), spoken))

    async def test_room_mutation_and_disconnect_close_only_the_affected_stream(self):
        grant, obs = self.issue()
        first = await self.open(grant, obs)
        other, observed = self.issue()
        second = await self.open(other, observed)
        obs.peers[0].attributes["area"] = "other"
        with self.assertRaises(ValueError):
            await first.observe(obs)
        self.assertTrue(first.speech._vad.closed)
        self.assertEqual(self.sent, [Teardown(grant.identity.interaction_id)])
        key = other.identity.interaction_id
        await second.receive(observed, Mic(key, 0, 0, 16000, bytes(640)))
        self.assertFalse(second.speech._scribe.closed)
        await second.close()
        self.assertTrue(second.speech._scribe.closed)
        self.assertEqual(self.sent[-1], Teardown(key))
        with self.assertRaises(ValueError):
            await second.receive(observed, Mic(key, 1, 320, 16000, bytes(640)))

    async def test_synthesis_reports_segment_bounds_and_cancels(self):
        grant, obs = self.issue()
        room = await self.open(grant, obs)
        speech = room.speech
        response = Response(grant.identity.interaction_id, UUID(int=3))
        streams = [Stream(), Stream(), Stream()]
        for stream, length in zip(streams, [330, 7]):
            stream.output.put_nowait(SimpleNamespace(frame=rtc.AudioFrame(bytes(length * 2), 16000, 1, length)))
            stream.output.put_nowait(None)
        text = "hi " * 42
        with patch.object(elevenlabs.TTS, "synthesize", side_effect=streams) as synth:
            parts = [s async for s in speech.synthesize(response, text)]
            self.assertEqual([s.text for s in parts], [c.args[0] for c in synth.call_args_list])
            self.assertEqual("".join(s.text for s in parts), text)
            self.assertEqual([[(f.sequence, f.sample_offset, len(f.pcm_s16le)) for f in s.frames]
                              for s in parts], [[(0, 0, 640), (1, 320, 20)], [(2, 330, 14)]])
            with self.assertRaises(ValueError):
                await anext(speech.synthesize(response, "replay"))
            next_response = replace(response, response_id=UUID(int=4))
            pending = asyncio.create_task(anext(speech.synthesize(next_response, "stop"), None))
            await streams[2].reading.wait()
            await speech.cancel(Cancel(response.interaction_id, next_response.response_id))
            self.assertIsNone(await pending)
            self.assertTrue(all(s.closed for s in streams))

    async def test_provider_eof_closes_room_and_resolves_pending_ha(self):
        grant, obs = self.issue()
        room = await self.open(grant, obs)
        key = grant.identity.interaction_id
        pending = asyncio.create_task(room.decide(Final(key, 0, "lights")))
        await self.requested.wait()
        room.speech._scribe.output.put_nowait(None)
        with self.assertRaises(ConnectionError):
            await anext(room.speech.events())
        self.assertIs(await pending, Local.UNCERTAIN)
        await room.close()
        self.assertEqual(self.sent[-1], Teardown(key))
        self.assertTrue(room.speech._http.closed)

    async def test_backlog_and_unsolicited_events_fail_closed(self):
        grant, obs = self.issue()
        room = await self.open(grant, obs)
        key = grant.identity.interaction_id
        for n in range(100):
            await room.receive(obs, Mic(key, n, 320 * n, 16000, bytes(640)))
        with self.assertRaises(BufferError):
            await room.receive(obs, Mic(key, 100, 32000, 16000, bytes(640)))
        self.assertTrue(room.speech._scribe.closed)
        for event_type in (Cancel, Progress):
            grant, obs = self.issue()
            room = await self.open(grant, obs)
            args = (0,) if event_type is Progress else ()
            with self.assertRaises(ValueError):
                await room.receive(obs, event_type(grant.identity.interaction_id, UUID(int=8), *args))
            self.assertTrue(room.speech._vad.closed)
        self.assertFalse(self.interrupted)
