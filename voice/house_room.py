"""Serialized v1 callbacks for one independently observed room. No listener."""

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

if __package__:
    from .house_contract import Cancel, Mic, Progress, Speaker, Teardown
    from .house_ports import Observation
    from .house_responses import Final, Local
    from .house_rooms import Grant, HouseRooms
    from .house_speech import HouseSpeech
else:
    from house_contract import Cancel, Mic, Progress, Speaker, Teardown
    from house_ports import Observation
    from house_responses import Final, Local
    from house_rooms import Grant, HouseRooms
    from house_speech import HouseSpeech

_LOCAL = object()


class HouseRoom:
    """Worker input, HomeAssistant and Sink ports on one event loop.

    send and interrupted are synchronous, nonblocking transport callbacks.
    Membership changes must be delivered in order, including transient ones.
    """

    @classmethod
    async def open(cls, rooms: HouseRooms, grant: Grant, observed: Observation, *,
                   api_key: str, send: Callable[[Final | Speaker | Cancel | Teardown], None],
                   interrupted: Callable[[Cancel], None]):
        member = rooms.admit(observed.room, grant.token, observed.peers)
        admission = member.check(observed.room, observed.peers, observed.sender_sid)
        if admission.expected != grant.identity:
            member.close()
            raise ValueError("grant identity mismatch")
        self = cls()
        self.admission = admission
        self._member = member
        self._id = admission.expected.interaction_id
        self._send = send
        self._interrupted = interrupted
        self._lock = asyncio.Lock()
        self._closing = None
        self._pending = None
        self._last = -1
        self._superseded = deque(maxlen=16)
        self._progress = asyncio.Queue(maxsize=64)
        self._response = None
        self._retired = set()
        self._sent = self._sequence = self._confirmed = 0
        try:
            self.speech = await HouseSpeech.open(self._id, api_key, self._stop)
        except BaseException:
            member.close()
            raise
        return self

    @asynccontextmanager
    async def _checked(self, observed=_LOCAL, event=None):
        async with self._lock:
            if self._closing:
                raise ValueError("closed household room")
            try:
                if observed is not _LOCAL:
                    if type(observed) is not Observation:
                        raise ValueError("missing observation")
                    self._member.check(observed.room, observed.peers, observed.sender_sid)
                if event is not None and (event.interaction_id != self._id or event.version != "house-v1"):
                    raise ValueError("foreign household event")
                yield
            except BaseException:
                await self.close()
                raise

    async def observe(self, observation: Observation):
        async with self._checked(observation):
            pass

    async def receive(self, observation: Observation, event: Mic | Progress | Cancel | Teardown):
        async with self._checked(observation, event):
            if type(event) is Mic:
                await self.speech.push(event)
            elif type(event) is Teardown:
                await self.close()
            elif type(event) is Cancel:
                if event.response_id != self._response:
                    raise ValueError("unexpected response cancellation")
                await self.speech.cancel(event)
                self._discard(event)
                self._interrupted(event)
            elif type(event) is Progress and event.response_id == self._response:
                count = event.played_samples
                if count is not None:
                    if not self._confirmed <= count <= self._sent:
                        raise ValueError("invalid sink progress")
                    self._confirmed = count
                self._progress.put_nowait(event)
            else:
                raise ValueError("unexpected household input")

    async def decide(self, final: Final) -> Local:
        async with self._checked(event=final):
            if type(final) is not Final or final.utterance <= self._last:
                raise ValueError("stale final")
            self._last = final.utterance
            if self._pending:
                self._superseded.append(self._pending[0])
            self._uncertain()
            future = asyncio.get_running_loop().create_future()
            self._pending = final, future
            self._send(final)
        return await future

    async def decision(self, observation: Observation, final: Final, status: Local):
        async with self._checked(observation, final):
            # Accept one delayed answer only for a final we actually sent.
            # Unknown, altered and duplicate answers still close the room.
            if type(final) is Final and final in self._superseded:
                self._superseded.remove(final)
                return
            if not self._pending or self._pending[0] != final or self._pending[1].done():
                raise ValueError("unexpected HA decision")
            _, future = self._pending
            self._pending = None
            future.set_result(status if type(status) is Local else Local.UNCERTAIN)

    def _uncertain(self):
        if self._pending:
            _, future = self._pending
            self._pending = None
            if not future.done():
                future.set_result(Local.UNCERTAIN)

    async def enqueue(self, frame: Speaker):
        async with self._checked(event=frame):
            if type(frame) is not Speaker or frame.response_id in self._retired:
                raise ValueError("unexpected speaker frame")
            if frame.response_id != self._response:
                if self._response:
                    self._retired.add(self._response)
                self._response = frame.response_id
                self._sent = self._sequence = self._confirmed = 0
            if (frame.sequence, frame.sample_offset) != (self._sequence, self._sent):
                raise ValueError("discontinuous speaker audio")
            self.speech.reference(frame)
            self._send(frame)
            self._sequence += 1
            self._sent += len(frame.pcm_s16le) // 2

    async def progress(self) -> AsyncIterator[Progress]:
        while not self._closing:
            event = await self._progress.get()
            if event is None:
                break
            yield event

    def _discard(self, event):
        if type(event) is not Cancel:
            raise ValueError("expected cancellation")
        if event.response_id not in self._retired:
            self._retired.add(event.response_id)
            if event.response_id == self._response:
                self._response = None
            self._send(event)

    async def discard(self, event: Cancel):
        if self._closing:
            return
        async with self._checked(event=event):
            self._discard(event)

    def _stop(self):
        if not self._closing:
            self._member.close()
            self._superseded.clear()
            self._uncertain()
            while not self._progress.empty():
                self._progress.get_nowait()
            self._progress.put_nowait(None)
            self._closing = asyncio.create_task(self._release())
            self._closing.add_done_callback(self._report_failure)

    @staticmethod
    def _report_failure(task):
        if not task.cancelled() and task.exception():
            task.get_loop().call_exception_handler({
                "message": "household teardown failed", "exception": task.exception(),
            })

    async def _release(self):
        try:
            self._send(Teardown(self._id))
        finally:
            await self.speech.close()

    async def close(self):
        self._stop()
        await asyncio.shield(self._closing)
