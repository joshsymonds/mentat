"""Offline boundaries for one admitted conversation. No provider defaults."""

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID

if __package__:
    from .house_channel import DaemonEvent
    from .house_contract import Admission, Cancel, Event, Mic, Progress, Response, Speaker, Teardown
    from .house_responses import Dispatch, Final, Local, Session, transition
    from .house_rooms import Participant
else:
    from house_channel import DaemonEvent
    from house_contract import Admission, Cancel, Event, Mic, Progress, Response, Speaker, Teardown
    from house_responses import Dispatch, Final, Local, Session, transition
    from house_rooms import Participant


@dataclass(frozen=True)
class Observation:
    room: str
    peers: tuple[Participant, ...]
    sender_sid: str


@dataclass(frozen=True)
class Onset(Event):
    """Genuine near-end speech after echo rejection."""


@dataclass(frozen=True)
class Segment:
    """Text covers exactly these contiguous frames for one response."""
    text: str
    frames: tuple[Speaker, ...]


class Resource(Protocol):
    async def close(self) -> None: ...


class Speech(Resource, Protocol):
    async def push(self, frame: Mic) -> None: ...
    def events(self) -> AsyncIterator[Onset | Final]: ...


class HomeAssistant(Protocol):
    async def decide(self, final: Final) -> Local: ...


class Synthesis(Resource, Protocol):
    def synthesize(self, response: Response, text: str) -> AsyncIterator[Segment]: ...
    async def cancel(self, event: Cancel) -> None: ...


class Sink(Resource, Protocol):
    async def enqueue(self, frame: Speaker) -> None: ...
    def progress(self) -> AsyncIterator[Progress]: ...
    async def discard(self, event: Cancel) -> None: ...


class Daemon(Resource, Protocol):
    def stream(self, dispatch: Dispatch) -> AsyncIterator[DaemonEvent]: ...
    async def cancel(self, event: Cancel) -> None: ...
    async def teardown(self, event: Teardown) -> None: ...


class Worker(Protocol):
    async def observe(self, observation: Observation) -> None: ...
    async def receive(self, observation: Observation,
                      event: Mic | Progress | Cancel | Teardown) -> None: ...
    async def close(self) -> None: ...


@dataclass(frozen=True)
class Ports:
    speech: Speech
    ha: HomeAssistant
    synthesis: Synthesis
    sink: Sink
    daemon: Daemon
    sleep: Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class Conversation:
    admission: Admission
    clock: Callable[[], float]
    new_id: Callable[[], UUID]
    session: Session = field(init=False)

    def __post_init__(self):
        object.__setattr__(self, "session", Session(self.admission))

    def route(self, final: Final, decision: Local) -> Dispatch | None:
        return self.session.route(final, decision, clock=self.clock, new_id=self.new_id)

    def apply(self, active: Response, event: Speaker | Progress | Cancel | Teardown) -> Response | None:
        return transition(active, event, clock=self.clock, state=self.session)


async def open_worker(conversation: Conversation, ports: Ports) -> Worker:
    raise PermissionError("household worker disabled")
