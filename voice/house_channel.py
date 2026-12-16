"""Private LF-delimited stream codec. No transport or admission discovery."""

import asyncio
import json
import math
from dataclasses import dataclass

if __package__:
    from .house_contract import Admission, Cancel, Response, Teardown
    from .house_responses import Dispatch, Final
else:
    from house_contract import Admission, Cancel, Response, Teardown
    from house_responses import Dispatch, Final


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
        return self._event(self._message(line), expected)

    @staticmethod
    def _message(line):
        if not line.endswith(b"\n") or line.count(b"\n") != 1 or b"\r" in line:
            raise ValueError("invalid framing")
        message = json.loads(line.decode(), object_pairs_hook=_unique)
        _fields(message, {"kind": str, "interactionId": str, "responseId": str, "event": dict}, {})
        return message

    def _event(self, message, expected):
        if type(expected) is not Response:
            raise ValueError("missing response")
        self._check(expected)
        if (message["kind"] != "event" or message["interactionId"] != str(expected.interaction_id)
                or message["responseId"] != str(expected.response_id)):
            raise ValueError("foreign daemon event")
        return DaemonEvent(expected, _wire(message["event"]))


class PrivateDaemon:
    """One connected stream. A single reader also detects idle disconnects."""

    def __init__(self, admission: Admission, reader: asyncio.StreamReader,
                 writer: asyncio.StreamWriter, disconnected):
        self.codec = HouseChannel(admission)
        self.writer = writer
        self.active = None
        self.latest = None
        self.consumed = {}
        self.closing = False
        self.reader = asyncio.create_task(self._read(reader, disconnected))

    async def _read(self, reader, disconnected):
        try:
            while line := await reader.readline():
                header = self.codec._message(line)
                expected = self.consumed.get(header["responseId"])
                if expected is None:
                    raise ValueError("unknown response")
                event = self.codec._event(header, expected)
                if self.active == expected:
                    terminal = header["event"]["kind"] in ("done", "error")
                    self.events.put_nowait((event, terminal))
                    if terminal:
                        self.active = None
        finally:
            if not self.closing:
                self.closing = True
                disconnected()

    async def _send(self, control):
        self.writer.write(self.codec.encode(control))
        await self.writer.drain()

    async def stream(self, dispatch: Dispatch):
        response = dispatch.response
        key = str(response.response_id)
        if self.closing or self.active or key in self.consumed:
            raise ValueError("inactive or overlapping dispatch")
        self.latest = self.active = self.consumed[key] = response
        events = self.events = asyncio.Queue(maxsize=512)
        await self._send(dispatch)
        while True:
            event, terminal = await events.get()
            yield event
            if terminal:
                return

    async def cancel(self, event: Cancel):
        # Even after generation ends, playback can still be interrupted.
        if not self.closing and self.latest == Response(event.interaction_id, event.response_id):
            self.latest = self.active = None
            await self._send(event)

    async def teardown(self, event: Teardown):
        if not self.closing:
            self.closing = True
            await self._send(event)

    async def close(self):
        self.closing = True
        self.reader.cancel()
        self.writer.close()
        try:
            await self.writer.wait_closed()
        finally:
            await asyncio.gather(self.reader, return_exceptions=True)
            if not self.reader.cancelled():
                self.reader.result()
