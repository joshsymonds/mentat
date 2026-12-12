"""Whether a finished Home Assistant turn keeps the microphone open for a follow-up.

No Home Assistant imports — the registries and states are injected as duck-typed
lookups (the same method names HA's registries and states expose), so
ha/tests/test_followup.py runs this offline with stdlib unittest against fakes.

The decision follows Google and Alexa: after any non-empty reply the microphone
stays open for one follow-up, for 45 s, unless the household's utterance is a
dismissal ("thanks", "stop", "never mind", ...), or a media player in the
satellite's area is playing (a TV that is not off counts too). A continued turn
starts the 45 s window; a turn that arrives inside it is the follow-up and
consumes the window.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Mapping
from typing import Protocol

WINDOW_SECONDS = 45.0

# Whole-utterance dismissals, compared after _normalize. "That's all." and
# "thats all" are the same utterance once the punctuation is gone.
DISMISSALS = (
    "thanks",
    "thank you",
    "stop",
    "never mind",
    "nevermind",
    "thats all",
    "thats it",
    "cancel",
    "no thanks",
)

# A media player in one of these states is audible, or about to be.
PLAYING_STATES = frozenset({"playing", "buffering"})

# A TV blocks in any state except these: off, on standby, or not reachable.
TV_IDLE_STATES = frozenset({"off", "standby", "unavailable", "unknown"})


def _normalize(text: str) -> str:
    """Lowercase, drop every character that is not a letter, digit or space, and collapse spaces."""
    kept = "".join(char for char in text.lower() if char.isalnum() or char.isspace())
    return " ".join(kept.split())


_NORMALIZED_DISMISSALS = frozenset(_normalize(dismissal) for dismissal in DISMISSALS)


def is_dismissal(utterance: str) -> bool:
    """True when the whole utterance is one of DISMISSALS, ignoring case and punctuation."""
    return _normalize(utterance) in _NORMALIZED_DISMISSALS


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


class MediaState(Protocol):
    """The part of HA's State object the media check reads."""

    @property
    def state(self) -> str: ...

    @property
    def attributes(self) -> Mapping[str, object]: ...


class FollowupTracker:
    """Remembers which conversations were continued, for one window each.

    Every method first prunes entries older than WINDOW_SECONDS, so the record
    stays bounded by the turns of the last 45 seconds.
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
    state_of: Callable[[str], MediaState | None],
) -> bool:
    """True when a media player in the satellite's area would talk over a follow-up.

    A player blocks when it is playing or buffering, or when it is a TV
    (attributes device_class 'tv') in any state but off, standby, unavailable or
    unknown. A receiver or speaker that is on, idle or paused does not block. The
    satellite's own device is skipped, so its speaker does not block its own
    follow-up. A player with no state does not block. Without an area there is
    nothing to check, so the answer is False.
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
        if _blocks(state_of(entry.entity_id)):
            return True
    return False


def _blocks(media: MediaState | None) -> bool:
    if media is None:
        return False
    if media.state in PLAYING_STATES:
        return True
    return media.attributes.get("device_class") == "tv" and media.state not in TV_IDLE_STATES


def decide_continue(
    reply: str,
    utterance: str,
    conversation_id: str,
    tracker: FollowupTracker,
    media_active: bool,
) -> bool:
    """Whether the turn's result keeps the conversation open; records it when it does.

    A non-empty reply keeps the conversation open unless this turn is itself the
    follow-up of a continued result, the utterance is a dismissal, or media is
    playing in the room. The follow-up check runs on every turn, even a dismissal,
    so a turn inside the window always consumes it.
    """
    followup = tracker.is_followup(conversation_id)
    keep_open = (
        reply.strip() != ""
        and not followup
        and not is_dismissal(utterance)
        and not media_active
    )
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
