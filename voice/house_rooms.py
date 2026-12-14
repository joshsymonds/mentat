"""Disabled issuer and worker entry points."""

from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from voice.house_contract import Admission, Approval, Interaction


@dataclass(frozen=True)
class Grant:
    identity: Interaction
    token: str
    expires_at: float


def issue(satellite: str, device: str, area: str, approval: Approval, *,
          clock: Callable[[], float], new_id: Callable[[], UUID]) -> Grant:
    raise PermissionError("house issuance disabled")


def admit(room: str, participant: str, *, clock: Callable[[], float],
          lookup: Callable[[str], Interaction | None]) -> Admission:
    raise PermissionError("house admission disabled")
