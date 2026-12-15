"""Offline house v1. One serialized state machine per admitted interaction."""

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

if __package__:
    from .house_contract import (
        Admission, Cancel, Event, Frame, Mic, Progress, Response, Speaker, Teardown,
    )
else:
    from house_contract import (
        Admission, Cancel, Event, Frame, Mic, Progress, Response, Speaker, Teardown,
    )


@dataclass(frozen=True)
class Final(Event):
    utterance: int
    text: str

    def __post_init__(self) -> None:
        super().__post_init__()
        if type(self.utterance) is not int or self.utterance < 0:
            raise ValueError("invalid utterance number")
        if type(self.text) is not str or not self.text.strip():
            raise ValueError("missing final text")


class Local(StrEnum):
    HANDLED = "handled"
    UNHANDLED = "unhandled"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True)
class Dispatch:
    admission: Admission
    final: Final
    response: Response


@dataclass
class _Stream:
    sequence: int = 0
    samples: int = 0
    rate: int | None = None

    def accept(self, frame: Frame) -> None:
        if (frame.sequence != self.sequence or frame.sample_offset != self.samples
                or self.rate not in (None, frame.rate_hz)):
            raise ValueError("discontinuous audio")
        self.rate = frame.rate_hz
        self.sequence += 1
        self.samples += len(frame.pcm_s16le) // 2


class Session:
    def __init__(self, admission: Admission):
        if type(admission) is not Admission:
            raise PermissionError("expected trusted admission")
        self.admission = admission
        self._mic = _Stream()
        self._final: Final | None = None
        self._pending = False
        self._authorized = False
        self._active: Response | None = None
        self._closed = False
        self._results: dict[Response, str | None] = {}
        self._speaker = _Stream()
        self.confirmed = 0
        self.played_samples: int | None = None

    def _check(self, event: Event) -> None:
        if (self._closed or event.version != "house-v1"
                or event.interaction_id != self.admission.expected.interaction_id):
            raise ValueError("inactive or foreign interaction")

    def receive(self, event: Mic | Final) -> None:
        self._check(event)
        if type(event) is Mic:
            self._mic.accept(event)
            return
        if type(event) is not Final or (
                self._final and event.utterance <= self._final.utterance):
            raise ValueError("expected fresh final")
        self._active = None
        self._final = event
        self._pending = True

    def route(self, final: Final, status: Local, *, clock: Callable[[], float],
              new_id: Callable[[], UUID]) -> Dispatch | None:
        self._check(final)
        if not self._pending or final != self._final:
            raise ValueError("no matching pending final")
        # Consume before calling out. Even a failed allocation cannot reopen HA routing.
        self._pending = False
        if status is not Local.UNHANDLED:
            return None
        self._authorized = True
        response = start(self.admission, clock=clock, new_id=new_id, state=self)
        return Dispatch(self.admission, final, response)

    def teardown(self, event: Teardown) -> None:
        if event != Teardown(self.admission.expected.interaction_id):
            raise ValueError("foreign teardown")
        self._closed = True
        self._pending = False
        self._active = None

    def complete(self, response: Response, result: str) -> None:
        """Action completion is independent of the lifetime of speech."""
        self._check(response)
        if self.result(response) is not None or type(result) is not str or not result:
            raise ValueError("invalid or duplicate completion")
        self._results[response] = result

    def result(self, response: Response) -> str | None:
        """None means dispatch outcome uncertain. Never replay it."""
        if response not in self._results:
            raise ValueError("unknown dispatch")
        return self._results[response]


def start(admission: Admission, *, clock: Callable[[], float],
          new_id: Callable[[], UUID], state: Session | None = None) -> Response:
    if state is None or admission != state.admission or not state._authorized:
        raise PermissionError("missing routing context")
    state._authorized = False
    started = clock()
    response = Response(admission.expected.interaction_id, new_id())
    if response in state._results:
        raise ValueError("reused response")
    state._results[response] = None
    state._active = response
    state._speaker = _Stream()
    state.confirmed = 0
    state.played_samples = None
    state._started = started
    return response


def transition(active: Response, event: Speaker | Progress | Cancel | Teardown, *,
               clock: Callable[[], float], state: Session | None = None) -> Response | None:
    if state is None:
        raise PermissionError("missing interaction state")
    if type(event) is Teardown:
        state.teardown(event)
        return None
    state._check(event)
    if (state._active is None or active != state._active
            or type(event) not in (Speaker, Progress, Cancel)
            or event.response_id != active.response_id):
        raise ValueError("unexpected response event")
    if clock() < state._started:
        raise ValueError("event predates response")
    if type(event) is Cancel:
        state._active = None
        return None
    if type(event) is Speaker:
        state._speaker.accept(event)
    else:
        count = event.played_samples
        if count is not None:
            if not state.confirmed <= count <= state._speaker.samples:
                raise ValueError("invalid sink prefix")
            state.confirmed = count
        state.played_samples = count
    return active
