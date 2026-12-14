"""Disabled response state machine."""

from collections.abc import Callable
from uuid import UUID

from voice.house_contract import Admission, Cancel, Progress, Response, Speaker, Teardown


def start(admission: Admission, *, clock: Callable[[], float],
          new_id: Callable[[], UUID]) -> Response:
    raise PermissionError("house responses disabled")


def transition(active: Response, event: Speaker | Progress | Cancel | Teardown, *,
               clock: Callable[[], float]) -> Response | None:
    raise PermissionError("house transitions disabled")
