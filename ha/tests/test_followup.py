"""Tests for the pure follow-up decision: question test, 120 s window, media check.

The clock is injected and the registries and states are faked with the same
method names HA exposes, so the pure module runs offline with no real clock.
"""

import sys
import unittest
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "custom_components" / "mentat"))

from followup import (
    FollowupTracker,
    decide_continue,
    ends_in_question,
    media_player_active,
)

SATELLITE_DEVICE = "sat-dev"
SATELLITE = "assist_satellite.kitchen"
CONVERSATION = "conv-1"


@dataclass(frozen=True)
class FakeSatellite:
    device_id: str | None = SATELLITE_DEVICE
    area_id: str | None = "kitchen"


@dataclass(frozen=True)
class FakeEntry:
    entity_id: str
    device_id: str | None = None
    area_id: str | None = None


@dataclass(frozen=True)
class FakeDevice:
    area_id: str | None = None


class FakeDeviceRegistry:
    def __init__(self, devices):
        self._devices = devices

    def async_get(self, device_id):
        return self._devices.get(device_id)


class FakeClock:
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now


def decide(text, tracker, entries=(), devices=None, states=None, satellite=FakeSatellite()):
    """Run the decision the way conversation.py does, with fakes for every lookup."""
    media = media_player_active(
        satellite,
        entries,
        FakeDeviceRegistry(devices or {}),
        (states or {}).get,
    )
    return decide_continue(text, CONVERSATION, tracker, media)


KITCHEN_LIGHT = FakeEntry("light.kitchen", device_id="light-dev", area_id="kitchen")


class FollowupQuestionTest(unittest.TestCase):
    def test_followup_question_mark_variants_end_a_question(self):
        self.assertTrue(ends_in_question("Want the lights on?"))
        self.assertTrue(ends_in_question("Want the lights on?  \n"))
        self.assertTrue(ends_in_question("Quelle heure est-il;"))
        self.assertTrue(ends_in_question("Really？"))

    def test_followup_statement_does_not_end_a_question(self):
        self.assertFalse(ends_in_question("Lights are off."))
        self.assertFalse(ends_in_question("Is it? I said so."))


class FollowupDecisionTest(unittest.TestCase):
    def test_followup_question_reply_in_quiet_room_continues(self):
        clock = FakeClock()
        tracker = FollowupTracker(clock)
        self.assertTrue(decide("Want the lights on?", tracker, entries=[KITCHEN_LIGHT]))
        self.assertEqual(len(tracker), 1)

    def test_followup_second_question_within_window_does_not_continue(self):
        clock = FakeClock()
        tracker = FollowupTracker(clock)
        self.assertTrue(decide("Want the lights on?", tracker))
        clock.now = 110.0
        self.assertFalse(decide("Anything else?", tracker))

    def test_followup_question_exactly_at_window_end_is_still_the_followup(self):
        clock = FakeClock()
        tracker = FollowupTracker(clock)
        self.assertTrue(decide("Want the lights on?", tracker))
        clock.now = 120.0
        self.assertFalse(decide("Anything else?", tracker))

    def test_followup_question_after_window_is_a_new_wake_and_continues(self):
        clock = FakeClock()
        tracker = FollowupTracker(clock)
        self.assertTrue(decide("Want the lights on?", tracker))
        clock.now = 121.0
        self.assertTrue(decide("Anything else?", tracker))

    def test_followup_statement_never_continues_and_records_nothing(self):
        clock = FakeClock()
        tracker = FollowupTracker(clock)
        self.assertFalse(decide("Lights are off.", tracker, entries=[KITCHEN_LIGHT]))
        self.assertEqual(len(tracker), 0)

    def test_followup_tv_playing_in_area_blocks_question(self):
        tracker = FollowupTracker(FakeClock())
        tv = FakeEntry("media_player.tv", device_id="tv-dev", area_id="kitchen")
        self.assertFalse(
            decide(
                "Want the lights on?",
                tracker,
                entries=[KITCHEN_LIGHT, tv],
                states={"media_player.tv": "playing"},
            )
        )
        self.assertEqual(len(tracker), 0)

    def test_followup_tv_on_via_its_device_area_blocks_question(self):
        tracker = FollowupTracker(FakeClock())
        tv = FakeEntry("media_player.tv", device_id="tv-dev")
        self.assertFalse(
            decide(
                "Want the lights on?",
                tracker,
                entries=[tv],
                devices={"tv-dev": FakeDevice(area_id="kitchen")},
                states={"media_player.tv": "on"},
            )
        )

    def test_followup_idle_tv_in_area_does_not_block_question(self):
        tracker = FollowupTracker(FakeClock())
        tv = FakeEntry("media_player.tv", device_id="tv-dev", area_id="kitchen")
        self.assertTrue(
            decide(
                "Want the lights on?",
                tracker,
                entries=[tv],
                states={"media_player.tv": "off"},
            )
        )

    def test_followup_tv_playing_in_another_area_does_not_block_question(self):
        tracker = FollowupTracker(FakeClock())
        tv = FakeEntry("media_player.tv", device_id="tv-dev", area_id="office")
        self.assertTrue(
            decide(
                "Want the lights on?",
                tracker,
                entries=[tv],
                states={"media_player.tv": "playing"},
            )
        )

    def test_followup_satellite_own_media_player_playing_does_not_block(self):
        tracker = FollowupTracker(FakeClock())
        speaker = FakeEntry("media_player.kitchen_speaker", device_id=SATELLITE_DEVICE)
        self.assertTrue(
            decide(
                "Want the lights on?",
                tracker,
                entries=[speaker],
                devices={SATELLITE_DEVICE: FakeDevice(area_id="kitchen")},
                states={"media_player.kitchen_speaker": "playing"},
            )
        )

    def test_followup_without_area_falls_back_to_question_and_window(self):
        clock = FakeClock()
        tracker = FollowupTracker(clock)
        arealess = FakeSatellite(device_id=None, area_id=None)
        tv = FakeEntry("media_player.tv", device_id="tv-dev", area_id="kitchen")
        self.assertTrue(
            decide(
                "Want the lights on?",
                tracker,
                entries=[tv],
                states={"media_player.tv": "playing"},
                satellite=arealess,
            )
        )
        self.assertFalse(
            decide("Anything else?", tracker, satellite=arealess),
        )


class FollowupExpiryTest(unittest.TestCase):
    def test_followup_entries_expire_by_injected_clock(self):
        clock = FakeClock()
        tracker = FollowupTracker(clock)
        tracker.record("first")
        clock.now = 60.0
        tracker.record("second")
        self.assertEqual(len(tracker), 2)
        clock.now = 121.0
        self.assertEqual(len(tracker), 1)
        clock.now = 181.0
        self.assertEqual(len(tracker), 0)


if __name__ == "__main__":
    unittest.main()
