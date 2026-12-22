"""Offline interaction tests. All synchronization uses queues and event-loop turns."""

import asyncio
import json
import unittest
from unittest.mock import AsyncMock, Mock
from uuid import UUID

from voice.house_channel import DaemonEvent
from voice.house_contract import (Cancel, Mic, Progress, Speaker, Teardown, adapter_example,
                                  worker_example)
from voice.house_ports import Conversation, Onset, Ports, Segment
from voice.house_responses import Final, Local
from voice.house_worker import TurnController
from voice.profiles import household_instructions
from voice.tests.test_captions import Speaker as PhoneSpeaker, enable_early_captions, io, rtc


async def until(predicate):
    loop = asyncio.get_running_loop()
    for _ in range(40):
        checkpoint = loop.create_future()
        loop.call_soon(checkpoint.set_result, None)
        await checkpoint
        if predicate():
            return
    raise AssertionError("expected event did not arrive")


class Speech:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.words = []
        self.number = 0
        self.frames = []
        self.close = AsyncMock()

    async def push(self, frame):
        self.frames.append(frame)
        token = frame.pcm_s16le.decode("utf-16le")
        if token == "echo":
            return
        if not self.words:
            self.queue.put_nowait(Onset(frame.interaction_id))
        self.words.append(token.rstrip("."))
        if token.endswith("."):
            self.number += 1
            self.queue.put_nowait(Final(frame.interaction_id, self.number, " ".join(self.words)))
            self.words.clear()

    async def events(self):
        while True:
            yield await self.queue.get()


class Sink:
    def __init__(self):
        self.frames = []
        self.buffer = []
        self.reports = asyncio.Queue()
        self.discards = []
        self.close = AsyncMock()

    async def enqueue(self, frame):
        self.frames.append(frame)
        self.buffer.append(frame)

    async def discard(self, event):
        self.discards.append(event)
        self.buffer = [f for f in self.buffer if f.response_id != event.response_id]

    async def progress(self):
        while True:
            yield await self.reports.get()


class Synth:
    def __init__(self):
        self.pieces = ["First.", " Second.", " Third."]
        self.generated = []
        self.cancel = AsyncMock()
        self.close = AsyncMock()
        self.late = asyncio.Event()
        self.returned = []

    async def synthesize(self, response, text):
        self.generated.append(text)
        if not text.strip():
            raise ValueError("blank synthesis input")
        idx = self.pieces.index(text)
        if text == " Third.":
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                await self.late.wait()
                self.returned.append(response)
        frames = tuple(Speaker(response.interaction_id, n, n * 2, 24000,
                               bytes([response.response_id.int]) * 4, response.response_id)
                       for n in (2 * idx, 2 * idx + 1))
        yield Segment(text, frames)


class Daemon:
    def __init__(self):
        self.requests = []
        self.text = "First. Second. Third."
        self.events = []
        self.cancel = AsyncMock()
        self.close = AsyncMock()
        self.teardown = AsyncMock()
        self.late = []

    async def stream(self, dispatch):
        self.requests.append(dispatch)
        queue = asyncio.Queue()
        self.events.append(queue)
        queue.put_nowait(dict(kind="text_delta", text=self.text))
        while True:
            try:
                data = await queue.get()
            except asyncio.CancelledError:
                self.late.append(dispatch.response)
                data = dict(kind="tool_result", tool="late", content="obsolete")
                yield DaemonEvent(dispatch.response, (json.dumps(data) + "\n").encode())
                return
            yield DaemonEvent(dispatch.response, (json.dumps(data) + "\n").encode())


class Interruption(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        identity, mic, routing = adapter_example()
        admission, _ = worker_example(identity, mic, routing, identity)
        self.key = identity.interaction_id
        self.offset = 0
        self.speech = Speech()
        self.sink = Sink()
        self.synth = Synth()
        self.daemon = Daemon()
        self.ha = Mock(decide=AsyncMock(return_value=Local.UNHANDLED))
        ids = iter(UUID(int=i) for i in range(1, 30))
        self.conversation = Conversation(admission, lambda: 1, ids.__next__)
        self.worker = TurnController(self.conversation, Ports(
            self.speech, self.ha, self.synth, self.sink, self.daemon, AsyncMock()))
        self.addAsyncCleanup(self.worker.close)
        self.addCleanup(self.synth.late.set)

    async def mic(self, token):
        pcm = token.encode("utf-16le")
        await self.worker.receive(Mic(self.key, len(self.speech.frames), self.offset, 16000, pcm))
        self.offset += len(pcm) // 2

    async def turn(self, token="initial"):
        expected = len(self.daemon.requests) + 1
        await self.mic(token + ".")
        await until(lambda: len(self.synth.generated) == expected * 3)
        return self.daemon.requests[-1].response

    async def local(self, token, outcome):
        before = len(self.daemon.requests)
        self.ha.decide.side_effect = [outcome]
        await self.mic(token + ".")
        await until(lambda: self.ha.decide.await_count == self.speech.number and
                    self.worker.pending is None)
        self.ha.decide.side_effect = None
        self.assertIsNone(self.worker.active)
        self.assertEqual(len(self.daemon.requests), before)

    def request(self):
        text = self.daemon.requests[-1].final.text
        self.assertTrue(text.startswith(household_instructions()))
        self.assertNotIn("SMS", text)
        self.assertNotIn("end_conversation", text)
        return json.loads(text.splitlines()[-1])

    async def played(self, response, count):
        self.sink.reports.put_nowait(Progress(self.key, response.response_id, count))
        await until(lambda: self.conversation.session.played_samples == count)

    def cancelled(self, *responses):
        expected = [Cancel(self.key, r.response_id) for r in responses]
        for stop in (self.daemon.cancel, self.synth.cancel):
            self.assertEqual([call.args[0] for call in stop.await_args_list], expected)
        self.assertEqual(self.sink.discards, expected)

    async def test_acknowledgment_reaches_speaker_before_delayed_tool_result(self):
        self.daemon.text = "Checking the volume"
        self.synth.pieces = [self.daemon.text, "Volume is up."]
        await self.mic("Louder.")
        await until(lambda: self.daemon.events)
        events = self.daemon.events[-1]
        events.put_nowait(dict(kind="tool_start", tool="entertainment"))
        await until(lambda: len(self.sink.frames) == 2)
        self.assertEqual(self.synth.generated, [self.daemon.text])
        events.put_nowait(dict(kind="tool_result", tool="entertainment", content="36%"))
        events.put_nowait(dict(kind="text_delta", text="Volume is up."))
        await until(lambda: len(self.sink.frames) == 4)
        self.assertEqual(self.synth.generated, self.synth.pieces)

    async def test_early_correction_keeps_first_words_and_cancels_only_its_response(self):
        first = await self.turn()
        await self.mic("actually")
        await until(lambda: self.sink.discards)
        self.cancelled(first)
        self.assertFalse(self.sink.buffer)
        self.assertEqual(self.daemon.late, [first])
        second = await self.turn("outside")
        self.assertEqual(self.request()["request"], "actually outside")
        self.assertEqual(self.request()["previous"]["audible_prefix_estimate"], "")
        self.assertEqual(len(self.daemon.requests), 2)
        self.assertEqual([f.response_id for f in self.sink.buffer], [second.response_id] * 4)
        print("early: first samples retained, corrections=1, cancelled replies=1")

    async def test_late_correction_uses_only_confirmed_complete_segments(self):
        first = await self.turn()
        self.assertEqual(len(self.sink.frames), 4)
        await self.played(first, 7)
        await self.turn("instead")
        previous = self.request()["previous"]
        self.assertEqual(previous["audible_prefix_estimate"], "First.")
        self.assertEqual(previous["progress"], "confirmed lower bound")
        print("late: generated segments=3, queued samples=8, confirmed=7, estimated segments=1")

    async def test_written_context_omits_buffer_tail_and_survives_two_interruptions(self):
        original = self.synth.synthesize

        async def long_second(response, text):
            async for segment in original(response, text):
                if text == " Second.":
                    frames = tuple(Speaker(self.key, i+2, 4+i*480, 24000, bytes(960),
                                           response.response_id) for i in range(105))
                    segment = Segment(text, frames)
                yield segment

        self.synth.synthesize = long_second
        first = await self.turn("tell a story")
        # At 24 kHz, the last two seconds are withheld for buffering and detection.
        with self.assertRaises(ValueError):
            self.worker.written(first, 99999)
        self.worker.written(first, 48004)
        second = await self.turn("who is she")
        previous = self.request()["previous"]
        self.assertEqual(previous["unconfirmed_earlier_audio"], "First.")
        self.assertEqual(previous["audible_prefix_estimate"], "")
        self.assertEqual(previous["progress"], "uncertain")
        self.worker.written(first, 99999)  # stale credit
        self.worker.written(second, 100)
        await self.turn("go on")
        previous = self.request()["previous"]
        self.assertEqual(previous["unconfirmed_earlier_audio"], "")
        self.assertEqual(previous["prior_request"], "who is she")
        self.assertEqual(previous["earlier_turns"][0]["prior_request"], "tell a story")
        self.assertNotIn("Second.", str(previous))
        self.assertNotIn("Third.", str(previous))

    async def test_missing_progress_marks_uncertainty_without_inventing_hearing(self):
        await self.turn()
        second = await self.turn("change")
        previous = self.request()["previous"]
        self.assertEqual((previous["progress"], previous["audible_prefix_estimate"]),
                         ("uncertain", ""))
        await self.played(second, 4)
        await self.played(second, None)
        await self.turn("again")
        previous = self.request()["previous"]
        self.assertEqual((previous["progress"], previous["audible_prefix_estimate"]),
                         ("uncertain", "First."))
        print("missing and lost progress: uncertain, retained segments=0 and 1")

    async def test_two_quick_corrections_fence_late_audio_and_dispatch_once_each(self):
        blocked = asyncio.Event()
        self.addCleanup(blocked.set)

        async def slow_cancel(event):
            await blocked.wait()

        self.daemon.cancel.side_effect = slow_cancel
        first = await self.turn()
        second = await self.turn("second")
        third = await self.turn("third")
        self.synth.late.set()
        await until(lambda: len(self.synth.returned) == 2)
        for old in first, second:
            await self.worker.receive(Progress(self.key, old.response_id, 8))
            await self.worker.receive(Cancel(self.key, old.response_id))
        self.assertEqual(self.conversation.session.confirmed, 0)
        self.cancelled(first, second)
        self.assertEqual([d.final.utterance for d in self.daemon.requests], [1, 2, 3])
        self.assertEqual([f.pcm_s16le for f in self.sink.frames],
                         [bytes([i]) * 4 for i in (1, 2, 3) for _ in range(4)])
        self.assertEqual([f.response_id for f in self.sink.buffer], [third.response_id] * 4)
        await self.worker.receive(Cancel(self.key, third.response_id))
        blocked.set()
        await self.worker.receive(Teardown(self.key))
        self.cancelled(first, second, third)
        self.daemon.teardown.assert_awaited_once_with(Teardown(self.key))
        for resource in self.speech, self.daemon, self.synth, self.sink:
            resource.close.assert_awaited_once()
        print("rapid: corrections=2, dispatches per correction=1, late frames accepted=0")

    async def test_echo_and_concurrent_phone_captions_never_authorize_interruption(self):
        first = await self.turn()
        output = io.AgentOutput(Mock(), Mock(), Mock())
        speaker = PhoneSpeaker()
        output.audio = speaker
        room = Mock(spec=io.TextOutput)
        output.transcription = room
        playback = enable_early_captions(output)
        self.addAsyncCleanup(playback.aclose)
        await asyncio.gather(output.transcription.capture_text("Preview."), self.mic("echo"))
        output.transcription.flush()
        room.capture_text.assert_awaited_once_with("Preview.")
        await output.audio.capture_frame(rtc.AudioFrame.create(24000, 1, 480))
        output.audio.flush()
        speaker.on_playback_started(created_at=1)
        output.audio.clear_buffer()
        cutoff = await output.audio.wait_for_playout()
        self.assertEqual(cutoff.synchronized_transcript, "")
        self.cancelled()
        self.assertEqual(self.worker.active.response, first)
        await self.turn("real")
        self.cancelled(first)
        self.assertNotIn("Preview", self.daemon.requests[-1].final.text)
        self.assertEqual(self.request()["previous"]["audible_prefix_estimate"], "")
        print("echo and phone preview: household cancellations=0, confirmed samples=0")

    async def test_cancellation_before_and_after_tools_preserves_results_without_retry(self):
        first = await self.turn()
        self.daemon.events[-1].put_nowait(dict(kind="tool_start", tool="light"))
        second = await self.turn("change")
        self.assertIsNone(self.conversation.session.result(first))
        self.assertEqual(self.request()["previous"]["actions"],
                         [dict(tool="light", status="uncertain")])
        for name, error in (("lamp", False), ("blind", True)):
            queue = self.daemon.events[-1]
            queue.put_nowait(dict(kind="tool_start", tool=name))
            queue.put_nowait(dict(kind="tool_result", tool=name, content="result-" + name,
                                  is_error=error))
        await self.turn("next")
        actions = self.request()["previous"]["actions"]
        self.assertEqual(actions, [dict(tool="lamp", status="completed", content="result-lamp"),
                                   dict(tool="blind", status="error", content="result-blind")])
        self.assertEqual(self.request()["previous"]["stream"], "uncertain")
        self.assertEqual(json.loads(self.conversation.session.result(second)), actions)
        self.assertEqual(len(self.daemon.requests), 3)
        self.cancelled(first, second)
        print("tools: pending=uncertain, completed=1, errors=1, replays=0")

    async def test_ha_local_or_uncertain_finals_never_reach_the_daemon(self):
        pending = asyncio.Event()
        answered = []

        async def decide(final):
            if final.utterance == 1:
                await pending.wait()
                answered.append(final)
                return Local.UNHANDLED
            if final.utterance == 5:
                raise ConnectionError()
            return {2: Local.HANDLED, 3: Local.UNCERTAIN, 4: None, 6: Local.UNHANDLED}[final.utterance]

        self.ha.decide.side_effect = decide
        for i in range(1, 6):
            await self.mic(f"local{i}.")
            await until(lambda: self.ha.decide.await_count == i)
        pending.set()
        await until(lambda: answered)
        self.speech.queue.put_nowait(answered[0])
        await self.turn("new")
        self.assertEqual([call.args[0].utterance for call in self.ha.decide.await_args_list],
                         list(range(1, 7)))
        self.assertEqual([d.final.utterance for d in self.daemon.requests], [6])
        print("HA: handled, uncertain, absent, failed, stale and duplicate dispatches=0")

    async def test_local_timer_breaks_story_context_but_keeps_action_results(self):
        story = await self.turn("tell the lighthouse story")
        await self.played(story, 4)
        events = self.daemon.events[0]
        events.put_nowait(dict(kind="tool_start", tool="lamp"))
        events.put_nowait(dict(kind="tool_result", tool="lamp", content="lamp-result"))
        events.put_nowait(dict(kind="tool_start", tool="blind"))
        await until(lambda: len(self.worker.active.actions) == 2)

        await self.local("set a timer for local-only tea", Local.HANDLED)
        self.cancelled(story)
        self.assertFalse(self.sink.buffer)
        actions = [dict(tool="lamp", status="completed", content="lamp-result"),
                   dict(tool="blind", status="uncertain")]
        self.assertEqual(json.loads(self.conversation.session.result(story)), actions)

        # A duplicate final cannot run the timer again or consume the clarification.
        self.speech.queue.put_nowait(self.ha.decide.await_args.args[0])
        followup = await self.turn("cancel it")
        self.assertEqual(self.request(), dict(previous=None, request="cancel it"))
        prompt = self.daemon.requests[-1].final.text
        self.assertIn("A local request intervened", prompt)
        self.assertIn("ask for clarification before acting", prompt)
        self.assertIn("Never retry", prompt)
        for marker in ("lighthouse", "First.", "lamp", "blind", "local-only"):
            self.assertNotIn(marker, prompt)

        await self.played(followup, 4)
        await self.turn("cancel the kitchen timer")
        current = self.request()
        self.assertEqual(current["request"], "cancel the kitchen timer")
        self.assertEqual(current["previous"]["prior_request"], "cancel it")
        self.assertEqual(current["previous"]["audible_prefix_estimate"], "First.")
        self.assertEqual(current["previous"]["earlier_turns"], [])
        self.assertNotIn("A local request intervened", self.daemon.requests[-1].final.text)
        self.assertEqual(json.loads(self.conversation.session.result(story)), actions)
        self.assertEqual([d.final.utterance for d in self.daemon.requests], [1, 3, 4])
        self.assertEqual(self.ha.decide.await_count, 4)
        self.cancelled(story, followup)

    async def test_local_outcomes_never_supply_a_target_or_rewrite_a_named_one(self):
        interrupted = [await self.turn("tell the lighthouse story")]
        for outcome, request in (
            (Local.HANDLED, "continue"),
            (Local.HANDLED, 'cancel the "kitchen" timer'),
            (Local.UNCERTAIN, "cancel it"),
            (None, "continue"),
            ("unhandled", "cancel it"),
            ("private-ha-reply", "continue"),
            (ConnectionError("private-ha-reply"), "stop it"),
        ):
            with self.subTest(outcome=outcome):
                await self.local("local-only request", outcome)
                interrupted.append(await self.turn(request))
                self.assertEqual(self.request(), dict(previous=None, request=request))
                prompt = self.daemon.requests[-1].final.text
                self.assertIn("target and outcome are unknown", prompt)
                self.assertIn("explicitly named target", prompt)
                self.assertNotIn("local-only", prompt)
                self.assertNotIn("private-ha-reply", prompt)
        self.assertEqual([d.final.utterance for d in self.daemon.requests],
                         list(range(1, self.speech.number + 1, 2)))
        self.cancelled(*interrupted[:-1])

    async def test_onset_before_ha_starts_fences_the_obsolete_local_effect(self):
        story = await self.turn("tell the lighthouse story")
        # Queue both before yielding. The old decision task hasn't run yet.
        self.speech.queue.put_nowait(Final(self.key, 2, "start the timer"))
        self.speech.queue.put_nowait(Onset(self.key))
        self.speech.queue.put_nowait(Final(self.key, 3, "cancel it"))
        await until(lambda: len(self.synth.generated) == 6)
        self.assertEqual([call.args[0].utterance for call in self.ha.decide.await_args_list], [1, 3])
        self.assertEqual([d.final.utterance for d in self.daemon.requests], [1, 3])
        self.assertEqual(self.request(), dict(previous=None, request="cancel it"))
        self.cancelled(story)

    async def test_superseded_ha_decision_cannot_erase_a_new_direct_interruption(self):
        story = await self.turn("tell the lighthouse story")
        release = asyncio.Event()
        answered = asyncio.Event()

        async def decide(final):
            if final.utterance == 2:
                await release.wait()
                answered.set()
                return Local.HANDLED
            return Local.UNHANDLED

        self.ha.decide.side_effect = decide
        await self.mic("local-only timer.")
        await until(lambda: self.ha.decide.await_count == 2)
        # A fresh final can supersede HA without a separate onset.
        self.speech.queue.put_nowait(Final(self.key, 3, "continue"))
        await until(lambda: len(self.synth.generated) == 6)
        self.assertEqual(self.request(), dict(previous=None, request="continue"))
        self.assertIn("A local request intervened", self.daemon.requests[-1].final.text)
        newer = self.daemon.requests[-1].response
        await self.played(newer, 4)
        self.speech.queue.put_nowait(Onset(self.key))
        await until(lambda: len(self.sink.discards) == 2)
        release.set()
        await until(answered.is_set)
        self.speech.queue.put_nowait(Final(self.key, 3, "duplicate"))
        self.speech.queue.put_nowait(Final(self.key, 4, "what did you say"))
        await until(lambda: len(self.synth.generated) == 9)
        previous = self.request()["previous"]
        self.assertEqual(previous["prior_request"], "continue")
        self.assertEqual(previous["audible_prefix_estimate"], "First.")
        self.assertEqual(previous["earlier_turns"], [])
        self.assertEqual([d.final.utterance for d in self.daemon.requests], [1, 3, 4])
        self.assertEqual([call.args[0].text for call in self.ha.decide.await_args_list], [
            "tell the lighthouse story", "local-only timer", "continue", "what did you say",
        ])
        self.cancelled(story, newer)

    async def test_completed_reply_requires_explicit_followup(self):
        self.daemon.text = "First."
        await self.mic("initial.")
        await until(lambda: len(self.sink.frames) == 2)
        first = self.daemon.requests[0]
        self.daemon.events[0].put_nowait(dict(kind="done", done={"is_error": False}))
        await self.played(first.response, 4)
        await until(lambda: self.worker.active is None)
        with self.assertRaises(PermissionError):
            await self.mic("blocked.")
        self.worker.allow_followup()
        await self.mic("allowed.")
        await until(lambda: len(self.daemon.requests) == 2)
        self.assertIs(self.daemon.requests[1].admission, first.admission)
        self.assertEqual(self.request(), dict(request="allowed", previous=None))
        self.cancelled()

    async def test_local_turn_resets_completed_child_without_flushing_audio(self):
        self.daemon.text = "First."
        await self.mic("old story.")
        await until(lambda: len(self.sink.frames) == 2)
        self.daemon.events[0].put_nowait(dict(kind="done", done={"is_error": False}))
        await self.played(self.daemon.requests[0].response, 4)
        await until(lambda: self.worker.active is None)
        self.worker.allow_followup()

        await self.local("start a timer", Local.HANDLED)
        await self.mic("continue.")
        await until(lambda: len(self.sink.frames) == 4)
        self.assertIn("A local request intervened", self.daemon.requests[-1].final.text)
        self.assertEqual(self.request(), dict(previous=None, request="continue"))
        self.daemon.cancel.assert_awaited_once_with(Cancel(self.key, self.daemon.requests[0].response.response_id))
        self.synth.cancel.assert_not_awaited()
        self.assertEqual(self.sink.discards, [])

        await self.mic("what was that.")
        await until(lambda: len(self.sink.frames) == 6)
        previous = self.request()["previous"]
        self.assertEqual(previous["prior_request"], "continue")
        self.assertEqual(previous["earlier_turns"], [])
        cancels = [Cancel(self.key, d.response.response_id) for d in self.daemon.requests[:2]]
        self.assertEqual([call.args[0] for call in self.daemon.cancel.await_args_list], cancels)
        self.assertEqual(self.sink.discards, cancels[1:])
        self.synth.cancel.assert_awaited_once_with(cancels[1])

    async def test_prepare_only_one_segment_ahead_and_discard_it_on_interruption(self):
        writing = asyncio.Event()
        original = self.sink.enqueue

        async def blocked(frame):
            if frame.sequence == 1:
                writing.set()
                await asyncio.Future()
            await original(frame)

        self.sink.enqueue = blocked
        await self.mic("initial.")
        await until(writing.is_set)
        await until(lambda: len(self.synth.generated) >= 2)
        self.assertEqual(self.synth.generated, ["First.", " Second."])
        self.assertEqual(len(self.sink.frames), 1)
        await self.mic("instead")
        await until(lambda: self.sink.discards)
        self.cancelled(self.daemon.requests[0].response)
        self.assertFalse(self.sink.buffer)
        self.assertEqual(len(self.sink.frames), 1)

    async def test_multiline_reply_skips_blank_chunks_and_allows_followup(self):
        self.synth.pieces = ["First.", "Second.", "  Last."]
        self.daemon.text = "First.\nSecond."
        await self.mic("initial.")
        await until(lambda: self.daemon.requests)
        first = self.daemon.requests[0]
        reply = self.worker.active
        events = self.daemon.events[0]
        events.put_nowait(dict(kind="text_delta", text=" \t\n\n  Last."))
        events.put_nowait(dict(kind="done", done={"is_error": False}))
        await until(lambda: reply.rendered or self.worker.active is None)
        self.assertEqual(self.synth.generated, self.synth.pieces)
        rid = first.response.response_id
        self.assertEqual(self.sink.frames, [
            Speaker(self.key, n, n * 2, 24000, bytes([rid.int]) * 4, rid)
            for n in range(6)
        ])
        await self.played(first.response, 11)
        self.assertIs(self.worker.active, reply)
        await self.played(first.response, 12)
        await until(lambda: self.worker.active is None)

        self.daemon.text = "First."
        self.worker.allow_followup()
        await self.mic("again.")
        await until(lambda: len(self.sink.frames) == 8)
        self.assertEqual(len(self.daemon.requests), 2)
        self.assertIs(self.daemon.requests[1].admission, first.admission)
        self.assertEqual(self.request(), dict(request="again", previous=None))
        self.daemon.teardown.assert_not_called()
        self.cancelled()

    async def test_racing_start_cannot_emit_after_adapter_cancel(self):
        started = asyncio.Event()
        release = asyncio.Event()
        self.addCleanup(release.set)
        returned = []
        stream = self.daemon.stream

        async def delayed(dispatch):
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                await release.wait()
            returned.append(dispatch.response)
            yield DaemonEvent(dispatch.response, b'{"kind":"text_delta","text":"First."}\n')

        self.daemon.stream = delayed
        await self.mic("initial.")
        await until(started.is_set)
        response = self.worker.active.response
        await self.worker.receive(Cancel(self.key, response.response_id))
        self.daemon.stream = stream
        await self.turn("new")
        release.set()
        await until(lambda: returned)
        self.cancelled(response)
        self.assertEqual(self.synth.generated, ["First.", " Second.", " Third."])
        self.assertEqual(self.request()["previous"]["actions"], [dict(status="uncertain")])
