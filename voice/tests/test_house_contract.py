import json
import unittest
from dataclasses import FrozenInstanceError, asdict, replace
from typing import get_type_hints
from uuid import UUID

from voice import house_responses, house_rooms, profiles
from voice.house_contract import (
    Admission, Approval, Cancel, Interaction, Mic, Progress, Response, Route,
    Routing, Speaker, Teardown, adapter_example, worker_example,
)


class HouseContract(unittest.TestCase):
    def test_adapter_worker_contract_examples(self):
        identity, mic, routing = adapter_example()
        expected = Interaction(**asdict(identity))
        key = expected.interaction_id
        approved, speaker = worker_example(identity, mic, routing, expected)
        for frame, direction in ((mic, "mic"), (speaker, "speaker")):
            fields = asdict(frame)
            self.assertEqual(fields.pop("direction"), direction)
            self.assertEqual(fields.pop("version"), "house-v1")
            self.assertEqual(type(frame)(**fields), frame)
            self.assertEqual((frame.interaction_id, frame.sequence, frame.sample_offset),
                             (key, 0, 0))
        projection = json.loads(json.dumps(approved.projection()))
        self.assertEqual(projection["surface"], "home-assistant")
        self.assertEqual(projection["sessionId"], "voice-house-v1-" + str(key))
        self.assertEqual(Admission(expected, projection["room"], projection["participant"],
                                   Approval(projection["approval"])), approved)
        with self.assertRaises(FrozenInstanceError):
            identity.area = "Office"
        with self.assertRaises((ValueError, TypeError)):
            replace(approved, surface="voice")
        for changes in (dict(room="android-x"), dict(participant="other"),
                        dict(approval="household")):
            with self.assertRaises(ValueError):
                replace(approved, **changes)
        for changes in (dict(area=""), dict(device="a\nb"), dict(interaction_id=UUID(int=0))):
            with self.assertRaises(ValueError):
                replace(identity, **changes)
        for changes in (dict(sequence=-1), dict(sample_offset=True), dict(pcm_s16le=b"x")):
            with self.assertRaises(ValueError):
                replace(mic, **changes)
        with self.assertRaises(ValueError):
            worker_example(identity, mic, routing, replace(expected, satellite="other"))
        with self.assertRaises(ValueError):
            worker_example(identity, replace(mic, interaction_id=UUID(int=3)), routing, expected)
        with self.assertRaises(ValueError):
            worker_example(identity, mic, Routing(key, Route.LOCAL), expected)

    def test_profile_and_response_interfaces(self):
        speech = profiles.SpeechSettings("en", "synthetic", 1.0)
        phone, house = profiles.phone(speech), profiles.household(speech)
        self.assertEqual((phone.surface, house.surface), ("voice", "home-assistant"))
        self.assertEqual(phone.speech, house.speech)
        self.assertEqual(profiles.STYLE_PATH.name, "spoken-style.txt")
        self.assertEqual(profiles.STYLE_MARKER, "{{SPOKEN_STYLE}}")
        style = profiles.load_style()
        self.assertEqual(style, profiles.STYLE_PATH.read_text(encoding="utf-8").strip())
        self.assertEqual(profiles.render(profiles.STYLE_MARKER, style, house), style)

        identity, mic, routing = adapter_example()
        admission, speaker = worker_example(identity, mic, routing, identity)
        key, reply = identity.interaction_id, speaker.response_id
        active = Response(key, reply)
        unknown = Progress(key, reply, None)
        self.assertNotEqual(unknown, Progress(key, reply, 0))
        with self.assertRaises(ValueError):
            replace(unknown, played_samples=-1)
        seams = dict(clock=lambda: 0.0, new_id=lambda: reply)
        with self.assertRaises(PermissionError):
            house_rooms.issue("sat", "device", "Kitchen", Approval.HOUSEHOLD, **seams)
        with self.assertRaises(PermissionError):
            house_rooms.admit(identity.room, identity.participant,
                              lookup=lambda room: identity, clock=seams["clock"])
        with self.assertRaises(PermissionError):
            house_responses.start(admission, **seams)
        for event in (speaker, unknown, Cancel(key, reply), Teardown(key)):
            with self.assertRaises(PermissionError):
                house_responses.transition(active, event, clock=seams["clock"])
        for function, result in ((house_rooms.issue, house_rooms.Grant),
                                 (house_rooms.admit, Admission),
                                 (house_responses.start, Response),
                                 (house_responses.transition, Response | None),
                                 (profiles.render, str), (profiles.load_style, str)):
            self.assertEqual(get_type_hints(function)["return"], result)
        self.assertEqual(get_type_hints(house_responses.transition)["event"],
                         Speaker | Progress | Cancel | Teardown)
        self.assertIsInstance(mic, Mic)
