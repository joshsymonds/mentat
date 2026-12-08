"""Whether a finished Home Assistant turn keeps the microphone open for a follow-up.

No Home Assistant imports — the registries and states are injected as duck-typed
lookups (the same method names HA's registries expose), so ha/tests/test_followup.py
runs this offline with stdlib unittest against fakes.

The decision is: continue when the reply asks a question, this turn is not itself
the follow-up of a continued turn in the same conversation, and no media player in
the satellite's area is playing. A continued turn starts a 120 s window; a turn that
arrives inside it is the follow-up and consumes the window.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from typing import Protocol

WINDOW_SECONDS = 120.0

# The suffixes HA's ChatLog.continue_conversation treats as a question.
QUESTION_SUFFIXES = ("?", ";", "？")

# Media states that mean something is audible or about to be.
ACTIVE_MEDIA_STATES = frozenset({"on", "playing", "paused", "buffering"})


def ends_in_question(text: str) -> bool:
    """True when the reply, ignoring surrounding whitespace, ends in a question mark."""
    return text.strip().endswith(QUESTION_SUFFIXES)


class Satellite(Protocol):
    @property
    def device_id(self) -> str | None: ...

    @property
    def area_id(self) -> str | None: ...


class RegistryEntry(Protocol):
    @property
    def entity_id(self) -> str: ...

    @property
    def device_id(self) -> str | None: ...

    @property
    def area_id(self) -> str | None: ...


class DeviceEntry(Protocol):
    @property
    def area_id(self) -> str | None: ...


class DeviceRegistry(Protocol):
    def async_get(self, device_id: str) -> DeviceEntry | None: ...


class FollowupTracker:
    """Remembers which conversations were continued, for one window each.

    Every method first prunes entries older than WINDOW_SECONDS, so the record
    stays bounded by the turns of the last two minutes.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock: Callable[[], float] = clock
        self._continued_at: dict[str, float] = {}

    def __len__(self) -> int:
        self._prune()
        return len(self._continued_at)

    def record(self, conversation_id: str) -> None:
        """Note that a continued result was returned for this conversation now."""
        self._prune()
        self._continued_at[conversation_id] = self._clock()

    def is_followup(self, conversation_id: str) -> bool:
        """True when a turn arriving now is the follow-up of a continued result.

        The window is consumed: at most one follow-up per continued result.
        """
        self._prune()
        return self._continued_at.pop(conversation_id, None) is not None

    def _prune(self) -> None:
        now = self._clock()
        expired = [
            conversation_id
            for conversation_id, continued_at in self._continued_at.items()
            if now - continued_at > WINDOW_SECONDS
        ]
        for conversation_id in expired:
            del self._continued_at[conversation_id]


def media_player_active(
    satellite: Satellite,
    entries: Iterable[RegistryEntry],
    devices: DeviceRegistry,
    state_of: Callable[[str], str | None],
) -> bool:
    """True when a media player in the satellite's area is on, playing, paused or buffering.

    The satellite's own device is skipped, so its speaker does not block its own
    follow-up. Without an area there is nothing to check, so the answer is False.
    """
    if not satellite.area_id:
        return False
    for entry in entries:
        if not entry.entity_id.startswith("media_player."):
            continue
        if satellite.device_id is not None and entry.device_id == satellite.device_id:
            continue
        if not _in_area(entry, satellite.area_id, devices):
            continue
        if state_of(entry.entity_id) in ACTIVE_MEDIA_STATES:
            return True
    return False


def decide_continue(
    reply: str,
    conversation_id: str,
    tracker: FollowupTracker,
    media_active: bool,
) -> bool:
    """Whether the turn's result keeps the conversation open; records it when it does.

    The follow-up check runs on every turn, even a statement, so a turn inside the
    window always consumes it.
    """
    followup = tracker.is_followup(conversation_id)
    keep_open = ends_in_question(reply) and not followup and not media_active
    if keep_open:
        tracker.record(conversation_id)
    return keep_open


def _in_area(entry: RegistryEntry, area_id: str, devices: DeviceRegistry) -> bool:
    if entry.area_id:
        return entry.area_id == area_id
    if not entry.device_id:
        return False
    device = devices.async_get(entry.device_id)
    return device is not None and device.area_id == area_id
