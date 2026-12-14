"""Local household join issuer and single-use admission. No transport or worker."""

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import Enum
from threading import Lock
from uuid import UUID, uuid4


if __package__:
    from .house_contract import Admission, Approval, Interaction
else:
    from house_contract import Admission, Approval, Interaction


def phone_job(room: str, arguments: Sequence[str]) -> bool:
    if not room or room.startswith("house-"):
        return False
    if arguments and arguments[0] == "connect":
        return list(arguments[1:3]) == ["--room", room]
    return room.startswith("android-") and len(room) > len("android-")


class ApprovedStart(Enum):
    WAKE = "wake"
    PHYSICAL = "physical"


@dataclass(frozen=True)
class Grant:
    identity: Interaction
    token: str = field(repr=False)
    expires_at: float


@dataclass(frozen=True)
class Participant:
    identity: str
    sid: str
    attributes: dict[str, str]
    metadata: str = ""


@dataclass(frozen=True)
class _Record:
    admission: Admission
    issued: int

    @property
    def expires(self) -> int:
        return self.issued + 60

    def payload(self, issuer: str) -> bytes:
        claims = {
            "iss": issuer, "sub": self.admission.participant,
            "iat": self.issued, "nbf": self.issued, "exp": self.expires,
            "video": {
                "room": self.admission.room, "roomJoin": True,
                "canPublish": True, "canPublishSources": ["microphone"],
                "canSubscribe": True, "canPublishData": True,
                "canUpdateOwnMetadata": False,
            },
            "attributes": self.admission.projection(),
        }
        return json.dumps(claims, separators=(",", ":")).encode()


class Membership:
    """Feed every membership change and check the actual sender before data."""

    def __init__(self, admission: Admission, sid: str):
        self._admission = admission
        self._sid = sid
        self._closed = False

    def close(self) -> None:
        self._closed = True

    def check(self, room: str, peers: Sequence[Participant], sender_sid: str) -> Admission:
        expected = self._admission
        if (self._closed or room != expected.room or not self._sid
                or sender_sid != self._sid or not peers or len(peers) != 1
                or peers[0] != Participant(expected.participant, self._sid, expected.projection())):
            self.close()
            raise ValueError("invalid household membership")
        return expected


class HouseRooms:
    """Trusted local registry shared by issuer and receiver. Clock in Unix seconds."""

    def __init__(self, issuer: str, secret: bytes, clock: Callable[[], int]):
        if not issuer.strip() or len(secret) < 32:
            raise ValueError("household credentials required")
        self._issuer = issuer
        self._secret = secret
        self._clock = clock
        self._pending: dict[str, _Record] = {}
        self._lock = Lock()

    def issue(self, start: ApprovedStart, satellite: str, device: str, area: str) -> Grant:
        if not isinstance(start, ApprovedStart):
            raise ValueError("approved start required")
        identity = Interaction(uuid4(), satellite, device, area)
        admission = Admission(identity, identity.room, identity.participant, Approval.HOUSEHOLD)
        now = self._clock()
        record = _Record(admission, now)
        import jwt

        token = jwt.api_jws.encode(record.payload(self._issuer), self._secret, algorithm="HS256")
        with self._lock:
            self._pending = {room: r for room, r in self._pending.items() if r.expires > now}
            self._pending[identity.room] = record
        return Grant(identity, token, record.expires)

    def admit(self, room: str, token: str, peers: Sequence[Participant]) -> Membership:
        import jwt

        # Consume even failed attempts. A retry needs another approved start.
        with self._lock:
            record = self._pending.pop(room, None)
        if record is None or not record.issued <= self._clock() < record.expires:
            raise ValueError("unknown or stale household interaction")
        try:
            signed = jwt.api_jws.decode_complete(token, self._secret, algorithms=["HS256"])
        except (jwt.PyJWTError, TypeError, ValueError):
            raise ValueError("invalid household signature") from None
        # Exact bytes pin every claim including JSON types and exclude extra grants.
        if (signed["header"] != {"alg": "HS256", "typ": "JWT"}
                or signed["payload"] != record.payload(self._issuer) or not peers or len(peers) != 1):
            raise ValueError("unexpected household join")
        member = Membership(record.admission, peers[0].sid)
        member.check(room, peers, peers[0].sid)
        return member


# The credential-free contract cannot authorize a join.
def issue(satellite: str, device: str, area: str, approval: Approval, *,
          clock: Callable[[], float], new_id: Callable[[], UUID]) -> Grant:
    raise PermissionError("household signing credentials required")


def admit(room: str, participant: str, *, clock: Callable[[], float],
          lookup: Callable[[str], Interaction | None]) -> Admission:
    raise PermissionError("signed household grant required")
