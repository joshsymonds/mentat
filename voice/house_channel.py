"""Private LF-delimited stream codec. No transport or admission discovery."""

from dataclasses import dataclass
import json
import math

from voice.house_contract import Admission, Cancel, Response, Teardown
from voice.house_responses import Dispatch, Final


@dataclass(frozen=True)
class DaemonEvent:
    response: Response
    wire: bytes  # One validated line for TurnStream.feed.


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field")
    return result


def _fields(record, required, optional):
    if (type(record) is not dict or not required.keys() <= record.keys()
            or not record.keys() <= (required | optional).keys()
            or any(type(value) is not (required | optional)[key]
                   for key, value in record.items())):
        raise ValueError("invalid event fields")


def _wire(event) -> bytes:
    if type(event) is not dict or type(event.get("kind")) is not str:
        raise ValueError("invalid event")
    required = {"kind": str}
    optional = {}
    match event["kind"]:
        case "text_delta" | "thinking_delta":
            optional = {"text": str}
        case "thinking":
            optional = {"tokens": int}
        case "tool_start":
            optional = {"tool": str}
        case "tool_result":
            optional = {"tool": str, "content": str, "is_error": bool}
        case "error":
            required["message"] = str
        case "done":
            required["done"] = dict
            done = event.get("done")
            if type(done) is not dict:
                raise ValueError("missing result")
            cost = done.get("cost_usd")
            if type(cost) not in (int, float) or not math.isfinite(cost):
                raise ValueError("invalid cost")
            _fields(done, {"text": str, "session_id": str, "is_error": bool,
                           "cost_usd": type(cost), "input_tokens": int, "output_tokens": int,
                           "cache_read_input_tokens": int, "cache_creation_input_tokens": int},
                    {"stop_reason": str})
        case _:
            raise ValueError("unknown wire event")
    _fields(event, required, optional)
    return _line(event)


def _line(record) -> bytes:
    return (json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            + "\n").encode()


class HouseChannel:
    def __init__(self, trusted: Admission):
        if type(trusted) is not Admission:
            raise PermissionError("missing trusted admission")
        self._trusted = trusted

    def _check(self, event):
        if event.interaction_id != self._trusted.expected.interaction_id:
            raise ValueError("foreign interaction")

    def encode(self, control: Dispatch | Cancel | Teardown) -> bytes:
        if type(control) is Dispatch:
            if (control.admission != self._trusted or type(control.response) is not Response
                    or type(control.final) is not Final):
                raise ValueError("foreign dispatch")
            self._check(control.final)
            self._check(control.response)
            if not control.final.text.replace("\ufeff", "").strip():
                raise ValueError("empty dispatch")
            fields = dict(kind="dispatch", responseId=str(control.response.response_id),
                          request=dict(admission=self._trusted.projection(), text=control.final.text))
        elif type(control) is Cancel:
            self._check(control)
            fields = dict(kind="cancel", responseId=str(control.response_id))
        elif type(control) is Teardown:
            self._check(control)
            fields = dict(kind="teardown")
        else:
            raise ValueError("invalid control")
        return _line(dict(interactionId=str(self._trusted.expected.interaction_id), **fields))

    def decode(self, line: bytes, expected: Response) -> DaemonEvent:
        if type(expected) is not Response:
            raise ValueError("missing response")
        self._check(expected)
        if not line.endswith(b"\n") or line.count(b"\n") != 1 or b"\r" in line:
            raise ValueError("invalid framing")
        message = json.loads(line.decode(), object_pairs_hook=_unique)
        _fields(message, {"kind": str, "interactionId": str, "responseId": str, "event": dict}, {})
        if (message["kind"] != "event" or message["interactionId"] != str(expected.interaction_id)
                or message["responseId"] != str(expected.response_id)):
            raise ValueError("foreign daemon event")
        return DaemonEvent(expected, _wire(message["event"]))
