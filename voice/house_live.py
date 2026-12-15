"""Explicit assembly only. No job registration or transport discovery."""

import asyncio
from contextlib import asynccontextmanager
from uuid import uuid4

if __package__:
    from .house_channel import PrivateDaemon
    from .house_contract import Cancel, Mic, Progress, Teardown
    from .house_ports import Conversation, Observation, Ports
    from .house_room import HouseRoom
    from .house_rooms import Grant, HouseRooms
    from .house_worker import TurnController
else:
    from house_channel import PrivateDaemon
    from house_contract import Cancel, Mic, Progress, Teardown
    from house_ports import Conversation, Observation, Ports
    from house_room import HouseRoom
    from house_rooms import Grant, HouseRooms
    from house_worker import TurnController


class _Sentences:
    """The speech port owns the shared provider's lifetime."""

    def __init__(self, speech):
        self.speech = speech

    def synthesize(self, response, text):
        return self.speech.synthesize(response, text, continuing=True)

    async def cancel(self, event):
        if not self.speech._closed:
            await self.speech.cancel(event)

    async def close(self):
        await self.speech.close()


class HouseholdWorker:
    def __init__(self, room, controller, eligible):
        self.room = room
        self.controller = controller
        self._eligible = eligible
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def _verified(self, observation):
        async with self._lock:
            try:
                await self.room.observe(observation)
                yield
            except BaseException:
                await self.close()
                raise

    async def observe(self, observation: Observation):
        async with self._verified(observation):
            pass

    async def decision(self, observation, final, status):
        async with self._verified(observation):
            await self.room.decision(observation, final, status)

    async def allow_followup(self, observation: Observation):
        async with self._verified(observation):
            if self._eligible(self.room.admission) is not True:
                raise PermissionError("follow-up denied")
            self.controller.allow_followup()
            self.room.speech.playback_ended()

    async def receive(self, observation: Observation, event: Mic | Progress | Cancel | Teardown):
        async with self._verified(observation):
            if event.version != "house-v1":
                raise ValueError("foreign version")
            if type(event) is Cancel:
                reply = self.controller.active
                if reply and reply.boundaries and event.response_id == reply.response.response_id:
                    await self.room.receive(observation, event)
                    return
            # Apply feedback inline so a subsequent interruption sees the
            # confirmed prefix even if both callbacks arrive together.
            await self.controller.receive(event)

    async def close(self):
        await self.controller.close()


async def open_household_worker(rooms: HouseRooms, grant: Grant, observed: Observation, *,
                                api_key, send, connect, eligible, clock,
                                new_id=uuid4, sleep=asyncio.sleep):
    """connect(admission) supplies a dedicated, independently bound reader/writer."""
    room = await HouseRoom.open(rooms, grant, observed, api_key=api_key, send=send,
                                interrupted=lambda event: controller.interrupt(event))
    try:
        reader, writer = await connect(room.admission)
    except BaseException:
        await room.close()
        raise
    daemon = PrivateDaemon(room.admission, reader, writer, lambda: controller.stop())
    ports = Ports(room.speech, room, _Sentences(room.speech), room, daemon, sleep)
    controller = TurnController(Conversation(room.admission, clock, new_id), ports)
    return HouseholdWorker(room, controller, eligible)
