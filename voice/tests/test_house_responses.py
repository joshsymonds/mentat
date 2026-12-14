import unittest
from dataclasses import replace
from pathlib import Path
from uuid import UUID

from voice.house_contract import (
    Admission, Approval, Cancel, Interaction, Mic, Progress, Speaker, Teardown,
)
from voice.house_responses import Final, Local, Session, start, transition


def offline_examples(doc):
    lines = doc.splitlines()
    heading = "## Offline examples"
    if lines.count(heading) != 1:
        raise ValueError("Expected one Offline examples section")
    section = []
    for line in lines[lines.index(heading) + 1:]:
        if line.startswith("## "):
            break
        section.append(line)
    fences = [i for i, line in enumerate(section) if line.lstrip().startswith("```")]
    if [section[i] for i in fences] != ["```python", "```"] * 2:
        raise ValueError("Expected two complete Python examples")
    blocks = ["\n".join(section[a + 1:b]) for a, b in zip(fences[::2], fences[1::2])]
    if any(not block.strip() for block in blocks):
        raise ValueError("Empty response example")
    return blocks


def clock():
    return 10.0


def session(key):
    trusted = Interaction(key, "sat", "device", "Kitchen")
    return Session(Admission(trusted, trusted.room, trusted.participant, Approval.HOUSEHOLD))


class HouseResponses(unittest.TestCase):
    def setUp(self):
        self.key, self.other, self.reply = map(UUID, ["1" * 32, "2" * 32, "3" * 32])
        self.state = session(self.key)
        self.final = Final(self.key, 0, "lights on")
        self.state.receive(self.final)
        self.seams = dict(clock=clock, new_id=lambda: self.reply)
        self.mic = Mic(self.key, 0, 0, 16000, b"abcd")
        self.audio = Speaker(self.key, 0, 0, 24000, b"abcdef", self.reply)

    def dispatch(self):
        return self.state.route(self.final, Local.UNHANDLED, **self.seams).response

    def send(self, event):
        return transition(self.active, event, state=self.state, clock=clock)

    def test_local_handled_and_uncertain_never_dispatch(self):
        for i, status in enumerate((Local.HANDLED, Local.UNCERTAIN, None, "unhandled"), 1):
            final = replace(self.final, utterance=i)
            self.state.receive(final)
            self.assertIsNone(self.state.route(final, status, **self.seams))
            with self.assertRaises(ValueError):
                self.state.route(final, Local.UNHANDLED, **self.seams)
            with self.assertRaises(PermissionError):
                start(self.state.admission, state=self.state, **self.seams)
        with self.assertRaises(ValueError):
            self.dispatch()

    def test_explicit_unhandled_dispatches_once(self):
        with self.assertRaises(PermissionError):
            start(self.state.admission, state=self.state, **self.seams)
        for wrong in (replace(self.final, text="other"), replace(self.final, interaction_id=self.other),
                      replace(self.final, utterance=1)):
            with self.assertRaises(ValueError):
                self.state.route(wrong, Local.UNHANDLED, **self.seams)
        active = self.dispatch()
        self.assertIsNone(self.state.result(active))
        with self.assertRaises(ValueError):
            self.state.receive(self.final)
        with self.assertRaises(ValueError):
            self.dispatch()
        self.state.receive(replace(self.final, utterance=1))
        with self.assertRaises(ValueError):
            self.dispatch()

    def test_mic_and_speaker_sequences_are_independent(self):
        self.active = self.dispatch()
        for frame, accept in ((self.mic, self.state.receive), (self.audio, self.send)):
            accept(frame)
            following = replace(frame, sequence=1, sample_offset=len(frame.pcm_s16le) // 2)
            for change in (dict(sequence=2), dict(sample_offset=0), dict(rate_hz=8000),
                           dict(interaction_id=self.other), dict(pcm_s16le=b"")):
                with self.assertRaises(ValueError):
                    accept(replace(following, **change))
            with self.assertRaises(ValueError):
                accept(frame)
            accept(following)
        with self.assertRaises(ValueError):
            self.send(self.mic)
        with self.assertRaises(ValueError):
            self.state.receive(self.audio)

    def test_cancel_fences_late_frames_and_keeps_the_correction(self):
        self.active = self.dispatch()
        self.send(self.audio)
        self.state.complete(self.active, "lights switched on")
        self.state.receive(self.mic)
        with self.assertRaises(ValueError):
            self.send(Cancel(self.other, self.reply))
        self.assertIsNone(self.send(Cancel(self.key, self.reply)))
        late = replace(self.audio, sequence=1, sample_offset=3)
        with self.assertRaises(ValueError):
            self.send(late)
        self.state.receive(replace(self.mic, sequence=1, sample_offset=2))
        self.assertEqual(self.state.result(self.active), "lights switched on")
        with self.assertRaises(ValueError):
            self.state.complete(self.active, "overwritten")
        correction = Final(self.key, 1, "lights off")
        self.state.receive(correction)
        self.active = self.state.route(correction, Local.UNHANDLED, clock=clock,
                                       new_id=lambda: UUID(int=4)).response
        for stale in (self.audio, Cancel(self.key, self.reply), Progress(self.key, self.reply, 0)):
            with self.assertRaises(ValueError):
                self.send(stale)
        self.send(replace(self.audio, response_id=self.active.response_id))
        self.state.receive(replace(correction, utterance=2))
        with self.assertRaises(ValueError):
            self.send(replace(late, response_id=self.active.response_id))
        with self.assertRaises(ValueError):
            self.state.route(replace(correction, utterance=2), Local.UNHANDLED, **self.seams)

    def test_sink_progress_is_bounded_or_explicitly_uncertain(self):
        self.active = self.dispatch()
        self.send(self.audio)
        self.assertIsNone(self.state.played_samples)
        self.send(Progress(self.key, self.reply, 2))
        self.assertEqual(self.state.played_samples, 2)
        self.send(Progress(self.key, self.reply, None))
        self.assertIsNone(self.state.played_samples)
        for count in (1, 4):
            with self.assertRaises(ValueError):
                self.send(Progress(self.key, self.reply, count))
        self.send(Progress(self.key, self.reply, 3))
        self.send(Cancel(self.key, self.reply))
        self.assertEqual(self.state.confirmed, 3)

    def test_teardown_rejects_late_events_and_spares_other_interactions(self):
        other = session(self.other)
        final = replace(self.final, interaction_id=self.other)
        other.receive(final)
        self.active = self.dispatch()
        reply = other.route(final, Local.UNHANDLED, **self.seams).response
        with self.assertRaises(ValueError):
            self.send(Teardown(self.other))
        for _ in range(2):
            self.assertIsNone(self.send(Teardown(self.key)))
        for event in (self.audio, Progress(self.key, self.reply, 0), Cancel(self.key, self.reply)):
            with self.assertRaises(ValueError):
                self.send(event)
        for event in (self.mic, replace(self.final, utterance=1)):
            with self.assertRaises(ValueError):
                self.state.receive(event)
        with self.assertRaises(ValueError):
            self.state.complete(self.active, "late")
        self.assertIsNone(self.state.result(self.active))
        other.receive(replace(self.mic, interaction_id=self.other))
        self.assertEqual(transition(reply, replace(self.audio, interaction_id=self.other),
                                    state=other, clock=clock), reply)

    def test_offline_examples_exclude_other_sections(self):
        other = "## Admission\n```python\nother()\n```\n"
        examples = "## Offline examples\n```python\nadapter()\n```\n```python\nworker()\n```\n"
        self.assertEqual(offline_examples(other + examples + other), ["adapter()", "worker()"])
        for invalid in (other, examples * 2, examples.rstrip("`\n"),
                        examples + "```python\nextra()\n```\n"):
            with self.assertRaises(ValueError):
                offline_examples(invalid)

    def test_both_endpoint_examples_round_trip(self):
        doc = (Path(__file__).parents[1] / "house-protocol.md").read_text()
        adapter, worker = offline_examples(doc)
        namespace = {}
        for block in (adapter, worker):
            exec(block, namespace)
        dispatch = namespace["dispatch"]
        self.assertEqual(dispatch.admission.expected, namespace["expected"])
        self.assertEqual(dispatch.final.text, "What is for dinner?")
        self.assertEqual(dispatch.response.response_id, namespace["speaker"].response_id)
        self.assertEqual(namespace["session"].confirmed, 1)
        with self.assertRaises(ValueError):
            namespace["session"].receive(namespace["mic"])
