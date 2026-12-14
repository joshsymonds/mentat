#!/usr/bin/env python3
"""Offline house v1 values. No transport, credentials or authority lookup."""

from dataclasses import dataclass, field
from enum import StrEnum
from uuid import UUID


def _uuid(value: UUID) -> None:
    if not isinstance(value, UUID) or not value.int:
        raise ValueError("expected non-nil UUID")


def _count(value: int, minimum: int = 0) -> None:
    if type(value) is not int or value < minimum:
        raise ValueError("invalid counter")


@dataclass(frozen=True)
class Interaction:
    interaction_id: UUID
    satellite: str
    device: str
    area: str

    def __post_init__(self) -> None:
        _uuid(self.interaction_id)
        for value in (self.satellite, self.device, self.area):
            if (type(value) is not str or not value.strip()
                    or value.strip() != value or not value.isprintable()):
                raise ValueError("invalid household context")

    @property
    def room(self) -> str:
        return f"house-v1-{self.interaction_id}"

    @property
    def participant(self) -> str:
        return f"adapter-{self.interaction_id}"

    @property
    def session_id(self) -> str:
        return f"voice-{self.room}"


class Approval(StrEnum):
    HOUSEHOLD = "household"


@dataclass(frozen=True)
class Admission:
    expected: Interaction
    room: str
    participant: str
    approval: Approval
    surface: str = field(default="home-assistant", init=False)

    def __post_init__(self) -> None:
        if (type(self.expected) is not Interaction or self.approval is not Approval.HOUSEHOLD
                or self.room != self.expected.room or self.participant != self.expected.participant):
            raise ValueError("unapproved household identity")

    def projection(self) -> dict[str, str]:
        identity = self.expected
        return dict(version="house-v1", interactionId=str(identity.interaction_id),
                    room=identity.room, participant=identity.participant,
                    sessionId=identity.session_id, satellite=identity.satellite,
                    device=identity.device, area=identity.area,
                    surface=self.surface, approval=self.approval.value)


@dataclass(frozen=True)
class Event:
    interaction_id: UUID
    version: str = field(default="house-v1", init=False)

    def __post_init__(self) -> None:
        _uuid(self.interaction_id)


@dataclass(frozen=True)
class Frame(Event):
    sequence: int
    sample_offset: int
    rate_hz: int
    pcm_s16le: bytes

    def __post_init__(self) -> None:
        super().__post_init__()
        _count(self.sequence)
        _count(self.sample_offset)
        _count(self.rate_hz, 1)
        if type(self.pcm_s16le) is not bytes or not self.pcm_s16le or len(self.pcm_s16le) % 2:
            raise ValueError("expected whole mono samples")


@dataclass(frozen=True)
class Mic(Frame):
    direction: str = field(default="mic", init=False)


@dataclass(frozen=True)
class Speaker(Frame):
    response_id: UUID
    direction: str = field(default="speaker", init=False)

    def __post_init__(self) -> None:
        super().__post_init__()
        _uuid(self.response_id)


class Route(StrEnum):
    LOCAL = "local"
    DELEGATE = "delegate"
    REJECT = "reject"


@dataclass(frozen=True)
class Routing(Event):
    decision: Route

    def __post_init__(self) -> None:
        super().__post_init__()
        if not isinstance(self.decision, Route):
            raise ValueError("unknown route")


@dataclass(frozen=True)
class Response(Event):
    response_id: UUID

    def __post_init__(self) -> None:
        super().__post_init__()
        _uuid(self.response_id)


@dataclass(frozen=True)
class Cancel(Response):
    """Invalidate this response and discard queued samples."""


@dataclass(frozen=True)
class Progress(Response):
    played_samples: int | None

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.played_samples is not None:
            _count(self.played_samples)


@dataclass(frozen=True)
class Teardown(Event):
    """Terminal for the interaction, including pending responses."""


def adapter_example() -> tuple[Interaction, Mic, Routing]:
    key = UUID("11111111-1111-4111-8111-111111111111")
    return (Interaction(key, "sat-1", "device-1", "Kitchen"),
            Mic(key, 0, 0, 16000, b"\x01\x00"), Routing(key, Route.DELEGATE))


def worker_example(identity: Interaction, mic: Mic, routing: Routing,
                   expected: Interaction) -> tuple[Admission, Speaker]:
    """Synthetic only. Production admission requires an independent lookup."""
    if (identity != expected or not isinstance(mic, Mic)
            or mic.interaction_id != expected.interaction_id
            or routing != Routing(expected.interaction_id, Route.DELEGATE)):
        raise ValueError("unexpected example input")
    admission = Admission(expected, identity.room, identity.participant, Approval.HOUSEHOLD)
    return admission, Speaker(mic.interaction_id, 0, 0, 24000, b"\x02\x00",
                              UUID("22222222-2222-4222-8222-222222222222"))


if __name__ == "__main__":
    import json

    adapter = adapter_example()
    trusted = Interaction(UUID("11111111-1111-4111-8111-111111111111"),
                          "sat-1", "device-1", "Kitchen")
    approved, _ = worker_example(*adapter, trusted)
    print(json.dumps(approved.projection()))
