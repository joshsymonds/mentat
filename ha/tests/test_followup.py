"""Tests for the pure follow-up decision: dismissals, the 45 s window, the media check.

The clock is injected and the registries and states are faked with the same
method names HA exposes, so the pure module runs offline with no real clock.
"""

import sys
import unittest
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "custom_components" / "mentat"))

from followup import (
    FollowupTracker,
    decide_continue,
    is_dismissal,
    media_player_active,
)

SATELLITE_DEVICE = "sat-dev"
CONVERSATION = "conv-1"

TV = {"device_class": "tv"}
RECEIVER = {"device_class": "receiver"}
SPEAKER = {"device_class": "speaker"}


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


@dataclass
class FakeState:
    state: str
    attributes: Mapping[str, object] = field(default_factory=dict)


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


def decide(
    reply,
    utterance,
    tracker,
    entries=(),
    devices=None,
    states=None,
    satellite=FakeSatellite(),
):
    """Run the decision the way conversation.py does, with fakes for every lookup."""
    media = media_player_active(
        satellite,
        entries,
        FakeDeviceRegistry(devices or {}),
        (states or {}).get,
    )
    return decide_continue(reply, utterance, CONVERSATION, tracker, media)


KITCHEN_LIGHT = FakeEntry("light.kitchen", device_id="light-dev", area_id="kitchen")


class FollowupDismissalTest(unittest.TestCase):
    def test_followup_listed_dismissals_match_whole_utterance_after_normalizing(self):
        for utterance in ("Never mind.", "No thanks!", "THANK YOU", "that’s it", "  Cancel  "):
            with self.subTest(utterance=utterance):
                self.assertTrue(is_dismissal(utterance))
        for utterance in ("stop the music", "thanks a lot", "not thanks"):
            with self.subTest(utterance=utterance):
                self.assertFalse(is_dismissal(utterance))

    def test_followup_thanks_dismissal_does_not_continue_and_records_nothing(self):
        tracker = FollowupTracker(FakeClock())
        self.assertFalse(decide("You're welcome.", "Thanks!", tracker, entries=[KITCHEN_LIGHT]))
        self.assertEqual(len(tracker), 0)

    def test_followup_stop_dismissal_does_not_continue_and_records_nothing(self):
        tracker = FollowupTracker(FakeClock())
        self.assertFalse(decide("Okay.", "stop", tracker, entries=[KITCHEN_LIGHT]))
        self.assertEqual(len(tracker), 0)

    def test_followup_curly_apostrophe_thats_all_does_not_continue_and_records_nothing(self):
        tracker = FollowupTracker(FakeClock())
        self.assertFalse(decide("Lights are off.", "That’s all.", tracker, entries=[KITCHEN_LIGHT]))
        self.assertEqual(len(tracker), 0)

    def test_followup_stop_the_music_is_not_a_dismissal_and_continues(self):
        tracker = FollowupTracker(FakeClock())
        self.assertTrue(decide("Music stopped.", "stop the music", tracker, entries=[KITCHEN_LIGHT]))
        self.assertEqual(len(tracker), 1)

    def test_followup_dismissal_inside_window_consumes_the_followup(self):
        clock = FakeClock()
        tracker = FollowupTracker(clock)
        self.assertTrue(decide("Lights are off.", "turn off the lights", tracker))
        clock.now = 10.0
        self.assertFalse(decide("Okay.", "thanks", tracker))
        clock.now = 20.0
        self.assertTrue(decide("Lights are off.", "and the hall", tracker))
        self.assertEqual(len(tracker), 1)


class FollowupWindowTest(unittest.TestCase):
    def test_followup_reply_40s_after_continued_one_does_not_continue(self):
        clock = FakeClock()
        tracker = FollowupTracker(clock)
        self.assertTrue(decide("Lights are off.", "turn off the lights", tracker))
        clock.now = 40.0
        self.assertFalse(decide("Lights are off.", "and the hall", tracker))

    def test_followup_reply_50s_after_continued_one_continues(self):
        clock = FakeClock()
        tracker = FollowupTracker(clock)
        self.assertTrue(decide("Lights are off.", "turn off the lights", tracker))
        clock.now = 50.0
        self.assertTrue(decide("Lights are off.", "and the hall", tracker))

    def test_followup_reply_exactly_at_45s_is_still_the_followup(self):
        clock = FakeClock()
        tracker = FollowupTracker(clock)
        self.assertTrue(decide("Lights are off.", "turn off the lights", tracker))
        clock.now = 45.0
        self.assertFalse(decide("Lights are off.", "and the hall", tracker))

    def test_followup_without_area_applies_only_the_window(self):
        clock = FakeClock()
        tracker = FollowupTracker(clock)
        arealess = FakeSatellite(device_id=None, area_id=None)
        tv = FakeEntry("media_player.tv", device_id="tv-dev", area_id="kitchen")
        states = {"media_player.tv": FakeState("playing")}
        self.assertTrue(
            decide(
                "Lights are off.",
                "turn off the lights",
                tracker,
                entries=[tv],
                states=states,
                satellite=arealess,
            )
        )
        clock.now = 10.0
        self.assertFalse(
            decide(
                "Lights are off.",
                "and the hall",
                tracker,
                entries=[tv],
                states=states,
                satellite=arealess,
            )
        )


class FollowupDecisionTest(unittest.TestCase):
    def test_followup_statement_reply_in_quiet_room_continues(self):
        tracker = FollowupTracker(FakeClock())
        self.assertTrue(decide("Lights are off.", "turn off the lights", tracker, entries=[KITCHEN_LIGHT]))
        self.assertEqual(len(tracker), 1)

    def test_followup_empty_or_whitespace_reply_never_continues_and_records_nothing(self):
        for reply in ("", "   \n\t"):
            with self.subTest(reply=reply):
                tracker = FollowupTracker(FakeClock())
                self.assertFalse(decide(reply, "turn off the lights", tracker, entries=[KITCHEN_LIGHT]))
                self.assertEqual(len(tracker), 0)


class FollowupMediaTest(unittest.TestCase):
    def test_followup_playing_speaker_blocks_alongside_receiver_on(self):
        tracker = FollowupTracker(FakeClock())
        speaker = FakeEntry("media_player.speaker", device_id="spk-dev", area_id="kitchen")
        receiver = FakeEntry("media_player.receiver", device_id="rcv-dev", area_id="kitchen")
        self.assertFalse(
            decide(
                "Lights are off.",
                "turn off the lights",
                tracker,
                entries=[speaker, receiver],
                states={
                    "media_player.speaker": FakeState("playing", SPEAKER),
                    "media_player.receiver": FakeState("on", RECEIVER),
                },
            )
        )
        self.assertEqual(len(tracker), 0)

    def test_followup_buffering_speaker_in_area_blocks(self):
        tracker = FollowupTracker(FakeClock())
        speaker = FakeEntry("media_player.speaker", device_id="spk-dev", area_id="kitchen")
        self.assertFalse(
            decide(
                "Lights are off.",
                "turn off the lights",
                tracker,
                entries=[speaker],
                states={"media_player.speaker": FakeState("buffering", SPEAKER)},
            )
        )

    def test_followup_receiver_on_with_nothing_playing_continues(self):
        tracker = FollowupTracker(FakeClock())
        receiver = FakeEntry("media_player.receiver", device_id="rcv-dev", area_id="kitchen")
        self.assertTrue(
            decide(
                "Lights are off.",
                "turn off the lights",
                tracker,
                entries=[receiver],
                states={"media_player.receiver": FakeState("on", RECEIVER)},
            )
        )

    def test_followup_paused_speaker_in_area_continues(self):
        tracker = FollowupTracker(FakeClock())
        speaker = FakeEntry("media_player.speaker", device_id="spk-dev", area_id="kitchen")
        self.assertTrue(
            decide(
                "Lights are off.",
                "turn off the lights",
                tracker,
                entries=[speaker],
                states={"media_player.speaker": FakeState("paused", SPEAKER)},
            )
        )

    def test_followup_tv_on_in_area_blocks(self):
        tracker = FollowupTracker(FakeClock())
        tv = FakeEntry("media_player.tv", device_id="tv-dev", area_id="kitchen")
        self.assertFalse(
            decide(
                "Lights are off.",
                "turn off the lights",
                tracker,
                entries=[tv],
                states={"media_player.tv": FakeState("on", TV)},
            )
        )

    def test_followup_tv_idle_in_area_blocks(self):
        tracker = FollowupTracker(FakeClock())
        tv = FakeEntry("media_player.tv", device_id="tv-dev", area_id="kitchen")
        self.assertFalse(
            decide(
                "Lights are off.",
                "turn off the lights",
                tracker,
                entries=[tv],
                states={"media_player.tv": FakeState("idle", TV)},
            )
        )

    def test_followup_tv_off_and_standby_in_area_continue(self):
        for tv_state in ("off", "standby"):
            with self.subTest(tv_state=tv_state):
                tracker = FollowupTracker(FakeClock())
                tv = FakeEntry("media_player.tv", device_id="tv-dev", area_id="kitchen")
                self.assertTrue(
                    decide(
                        "Lights are off.",
                        "turn off the lights",
                        tracker,
                        entries=[tv],
                        states={"media_player.tv": FakeState(tv_state, TV)},
                    )
                )

    def test_followup_tv_on_via_its_device_area_blocks(self):
        tracker = FollowupTracker(FakeClock())
        tv = FakeEntry("media_player.tv", device_id="tv-dev")
        self.assertFalse(
            decide(
                "Lights are off.",
                "turn off the lights",
                tracker,
                entries=[tv],
                devices={"tv-dev": FakeDevice(area_id="kitchen")},
                states={"media_player.tv": FakeState("on", TV)},
            )
        )

    def test_followup_player_playing_in_another_area_does_not_block(self):
        tracker = FollowupTracker(FakeClock())
        speaker = FakeEntry("media_player.speaker", device_id="spk-dev", area_id="office")
        self.assertTrue(
            decide(
                "Lights are off.",
                "turn off the lights",
                tracker,
                entries=[speaker],
                states={"media_player.speaker": FakeState("playing", SPEAKER)},
            )
        )

    def test_followup_satellite_own_media_player_playing_does_not_block(self):
        tracker = FollowupTracker(FakeClock())
        speaker = FakeEntry("media_player.kitchen_speaker", device_id=SATELLITE_DEVICE)
        self.assertTrue(
            decide(
                "Lights are off.",
                "turn off the lights",
                tracker,
                entries=[speaker],
                devices={SATELLITE_DEVICE: FakeDevice(area_id="kitchen")},
                states={"media_player.kitchen_speaker": FakeState("playing", SPEAKER)},
            )
        )

    def test_followup_media_player_without_state_does_not_block(self):
        tracker = FollowupTracker(FakeClock())
        tv = FakeEntry("media_player.tv", device_id="tv-dev", area_id="kitchen")
        self.assertTrue(
            decide(
                "Lights are off.",
                "turn off the lights",
                tracker,
                entries=[tv],
                states={},
            )
        )


class FollowupExpiryTest(unittest.TestCase):
    def test_followup_entries_expire_by_injected_clock(self):
        clock = FakeClock()
        tracker = FollowupTracker(clock)
        tracker.record("first")
        clock.now = 30.0
        tracker.record("second")
        self.assertEqual(len(tracker), 2)
        clock.now = 46.0
        self.assertEqual(len(tracker), 1)
        clock.now = 76.0
        self.assertEqual(len(tracker), 0)


if __name__ == "__main__":
    unittest.main()
