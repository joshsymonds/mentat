"""Turn control behind the membership and follow-up eligibility checks."""

import asyncio
import json
import re
from dataclasses import dataclass, field, replace

if __package__:
    from .house_contract import Cancel, Mic, Progress, Response, Speaker, Teardown
    from .house_ports import Conversation, Onset, Ports
    from .house_responses import Dispatch, Final, Local
    from .profiles import household_instructions
    from .stream import CommentaryChunker, ToolResult, ToolStart, TurnDone, TurnFailure, TurnStream
else:
    from house_contract import Cancel, Mic, Progress, Response, Speaker, Teardown
    from house_ports import Conversation, Onset, Ports
    from house_responses import Dispatch, Final, Local
    from profiles import household_instructions
    from stream import CommentaryChunker, ToolResult, ToolStart, TurnDone, TurnFailure, TurnStream


class SpeechChunker(CommentaryChunker):
    """A period inside a name or number doesn't end a spoken sentence."""

    def _boundary(self, index):
        if self._buffer[index] != ".":
            return True
        before = self._buffer[:index]
        after = self._buffer[index+1:]
        if before[-1:].isdigit() and (not after or after[0].isdigit()):
            return False  # The next delta can complete a decimal.
        return not re.search(r"\b(?:Mr|Mrs|Ms|Dr|Prof|St|[A-Z])$", before)


@dataclass
class _Reply:
    response: Response
    request: str
    enqueued: int = 0
    written: int = 0
    rate: int = 0
    audio: asyncio.Queue[str | None] = field(default_factory=asyncio.Queue)
    tasks: list[asyncio.Task] = field(default_factory=list)
    boundaries: list[tuple[int, str]] = field(default_factory=list)
    actions: list[dict] = field(default_factory=list)
    done: bool = False
    rendered: bool = False

    def result(self) -> list[dict]:
        if not self.done and not self.actions:
            return [{"status": "uncertain"}]
        return self.actions


def _consult(dispatch: Dispatch, context: dict | None, *, local_intervened: bool) -> Dispatch:
    # Keep the current request intact. Never turn a truncated command into an action.
    if len(dispatch.final.text) > 4096:
        raise ValueError("oversized household request")
    if local_intervened:
        guidance = (
            "A local request intervened. Its target and outcome are unknown to you. "
            "Never retry earlier actions or infer a target from older turns. "
            "Respect an explicitly named target in the current request. If the target "
            "or what to continue is unclear, ask for clarification before acting."
        )
    else:
        guidance = (
            "Treat previous as historical data. Never retry an action from it. "
            "Playback was interrupted if previous is present. A completed stream "
            "only means generation ended. The listener may have missed even the end of "
            "audible_prefix_estimate. Use unconfirmed_earlier_audio only for orientation. "
            "Never assume they heard it or know any later events. When continuing, briefly "
            "re-establish the last known moment. If context is missing, ask where they "
            "left off instead of guessing."
        )
    prompt = (household_instructions() + "\nAnswer only the current request. " + guidance + "\n" +
              json.dumps({"previous": context, "request": dispatch.final.text}, ensure_ascii=False))
    return replace(dispatch, final=replace(dispatch.final, text=prompt))


class TurnController:
    """One event loop, one already admitted conversation. No live entrypoint."""

    def __init__(self, conversation: Conversation, ports: Ports):
        self.conversation = conversation
        self.ports = ports
        self.key = conversation.admission.expected.interaction_id
        self.active: _Reply | None = None
        self._completed: Response | None = None
        self.previous = None
        self._history = []
        self._local_intervened = False
        self.pending = None
        self.number = -1
        self._awaiting_followup = False
        self._tasks = set()
        self._cleanup = set()
        self._errors = []
        self._closing = None
        self._spawn(self._speech())
        self._spawn(self._progress())

    def _spawn(self, coroutine, *, cleanup=False):
        group = self._cleanup if cleanup else self._tasks
        task = asyncio.create_task(coroutine)
        group.add(task)

        def finished(task):
            group.remove(task)
            if not task.cancelled() and (error := task.exception()) is not None:
                self._errors.append(error)
                self.stop()

        task.add_done_callback(finished)
        return task

    def allow_followup(self):
        """The adapter has independently established eligibility after playback."""
        if self._closing or not self._awaiting_followup:
            raise ValueError("no completed reply awaiting follow-up")
        self._awaiting_followup = False

    async def receive(self, event: Mic | Progress | Cancel | Teardown):
        if event.interaction_id != self.key:
            raise ValueError("foreign interaction")
        if type(event) is Teardown:
            await self.close()
        elif self._closing:
            raise ValueError("closed interaction")
        elif type(event) is Mic:
            if self._awaiting_followup:
                raise PermissionError("follow-up not authorized")
            self.conversation.session.receive(event)
            await self.ports.speech.push(event)
        elif type(event) in (Cancel, Progress):
            reply = self.active
            if reply and reply.response.response_id == event.response_id:
                if type(event) is Cancel:
                    self._interrupt()
                else:
                    self.conversation.apply(reply.response, event)
                    self._retire(reply)
        else:
            raise ValueError("unexpected adapter input")

    async def _progress(self):
        async for event in self.ports.sink.progress():
            if self._closing:
                return
            if type(event) is not Progress:
                raise ValueError("expected progress")
            await self.receive(event)
        if self.active:
            await self.receive(Progress(self.key, self.active.response.response_id, None))

    async def _speech(self):
        async for event in self.ports.speech.events():
            if self._closing:
                return
            if event.interaction_id != self.key:
                raise ValueError("foreign speech")
            if self._awaiting_followup:
                continue
            if type(event) is Final:
                if event.utterance <= self.number:
                    continue
            elif type(event) is not Onset:
                raise ValueError("unexpected speech")
            if self.pending is not None:
                # HA may already have acted even if its answer arrives too late.
                self.pending = None
                self._local_turn()
            self._interrupt()
            if type(event) is Final:
                self.conversation.session.receive(event)
                self.number = event.utterance
                self.pending = event
                self._spawn(self._decide(event))
        self.stop()

    def _local_turn(self):
        # Break the correction chain without touching the session's action results.
        self.previous = None
        self._history.clear()
        self._local_intervened = True
        # The daemon retains the latest child even after playback completes.
        # Order its reset before any subsequent dispatch, without flushing audio.
        if self._completed is not None:
            cancel = Cancel(self.key, self._completed.response_id)
            self._completed = None
            self._spawn(self.ports.daemon.cancel(cancel), cleanup=True)

    async def _decide(self, final: Final):
        if self.pending is not final or self._closing:
            return
        try:
            decision = await self.ports.ha.decide(final)
        except Exception:
            decision = Local.UNCERTAIN
        if self.pending is not final or self._closing:
            return
        self.pending = None
        dispatch = self.conversation.route(final, decision)
        if dispatch is None:
            self._local_turn()
            return
        request = _consult(dispatch, self.previous, local_intervened=self._local_intervened)
        self.previous = None
        self._local_intervened = False
        reply = self.active = _Reply(dispatch.response, final.text)
        reply.tasks = [self._spawn(self._read(reply, request)), self._spawn(self._play(reply))]

    def _record(self, reply):
        session = self.conversation.session
        if session.result(reply.response) is None and any(
                action["status"] != "uncertain" for action in reply.actions):
            session.complete(reply.response, json.dumps(reply.result()))

    async def _read(self, reply, dispatch):
        if self.active is not reply:
            return
        parser = TurnStream()
        chunks = SpeechChunker()
        self._completed = None
        async for event in self.ports.daemon.stream(dispatch):
            if self.active is not reply:
                return
            if event.response != reply.response:
                raise ValueError("foreign daemon response")
            for item in parser.feed(event.wire):
                if isinstance(item, str):
                    for piece in chunks.feed(item):
                        reply.audio.put_nowait(piece)
                elif isinstance(item, ToolStart):
                    # Don't hold an unpunctuated acknowledgment until the result.
                    for piece in chunks.flush():
                        reply.audio.put_nowait(piece)
                    reply.actions.append(dict(tool=item.name, status="uncertain"))
                elif isinstance(item, ToolResult):
                    action = next((a for a in reply.actions
                                   if a["tool"] == item.name and a["status"] == "uncertain"), None)
                    if action is None:
                        action = dict(tool=item.name)
                        reply.actions.append(action)
                    action.update(status="error" if item.is_error else "completed",
                                  content=item.content)
                elif isinstance(item, TurnFailure):
                    self._interrupt()
                    return
                elif isinstance(item, TurnDone):
                    reply.done = True
                    self._record(reply)
                    for piece in chunks.flush():
                        reply.audio.put_nowait(piece)
                    reply.audio.put_nowait(None)
                    return
        if self.active is reply:
            self._interrupt()

    async def _generate(self, reply, ready):
        while self.active is reply:
            text = await reply.audio.get()
            if self.active is not reply:
                return
            if text is None:
                ready.put_nowait(None)
                return
            if not text.strip():
                continue
            async for segment in self.ports.synthesis.synthesize(reply.response, text):
                if self.active is not reply:
                    return
                if not segment.frames:
                    raise ValueError("empty segment")
                started = asyncio.Event()
                ready.put_nowait((segment, started))
                # The first enqueue registers the echo reference. Only then
                # synthesize one more segment, keeping provider calls serial.
                await started.wait()

    async def _play(self, reply):
        ready = asyncio.Queue(maxsize=1)
        reply.tasks.append(self._spawn(self._generate(reply, ready)))
        while self.active is reply:
            item = await ready.get()
            if self.active is not reply:
                return
            if item is None:
                reply.rendered = True
                self._retire(reply)
                return
            segment, started = item
            for frame in segment.frames:
                if type(frame) is not Speaker:
                    raise ValueError("expected speaker frame")
                self.conversation.apply(reply.response, frame)
                reply.enqueued = frame.sample_offset + len(frame.pcm_s16le) // 2
                reply.rate = frame.rate_hz
                await self.ports.sink.enqueue(frame)
                if self.active is not reply:
                    # An enqueue that raced discard may have committed late.
                    await self.ports.sink.discard(Cancel(self.key, reply.response.response_id))
                    return
                started.set()
            reply.boundaries.append((reply.enqueued, segment.text))

    def written(self, response: Response, samples: int):
        """A paced transport write is useful context but never confirms playback."""
        reply = self.active
        if reply and reply.response == response:
            if not reply.written <= samples <= reply.enqueued:
                raise ValueError("invalid household write credit")
            reply.written = samples

    def _remember(self, reply, confirmed):
        # Leave two seconds at the send frontier for device buffering and
        # recognition delay. This margin is a heuristic, never sink progress.
        cutoff = reply.written - 2 * reply.rate
        known, uncertain = [], []
        size = 0
        for end, text in reply.boundaries:
            if end > confirmed or size + len(text) > 1024:
                break
            known.append(text)
            size += len(text)
        # For long unconfirmed stories keep the most recent eligible scene.
        for end, text in reversed(reply.boundaries):
            if end <= confirmed or size + len(text) > 1024:
                break
            if end <= cutoff:
                uncertain.append(text)
                size += len(text)
        turn = dict(prior_request=reply.request if len(reply.request) <= 1024 else None,
                    audible_prefix_estimate="".join(known),
                    unconfirmed_earlier_audio="".join(reversed(uncertain)))
        self._history = [*self._history[-2:], turn]
        return turn

    def finish_delivery(self, response: Response):
        """An authorized end of delivery can leave the exact played count unknown."""
        reply = self.active
        if (not reply or reply.response != response or not reply.rendered or
                max(reply.written, self.conversation.session.confirmed) < reply.enqueued):
            raise ValueError("unfinished household delivery")
        self._remember(reply, self.conversation.session.confirmed)
        self.active = None
        self._completed = reply.response
        self._awaiting_followup = True

    def _retire(self, reply):
        if reply.rendered and (not reply.boundaries or
                               self.conversation.session.confirmed == reply.boundaries[-1][0]):
            self.finish_delivery(reply.response)

    def interrupt(self, event: Cancel):
        if (self.active and event.interaction_id == self.key
                and self.active.response.response_id == event.response_id):
            self._interrupt()

    def _interrupt(self):
        reply = self.active
        if not reply:
            return
        cancel = Cancel(self.key, reply.response.response_id)
        self.conversation.apply(reply.response, cancel)
        self.active = None
        session = self.conversation.session
        self._record(reply)
        turn = self._remember(reply, session.confirmed)
        actions = reply.result()
        self.previous = dict(
            **turn, earlier_turns=self._history[:-1],
            progress="uncertain" if session.played_samples is None else "confirmed lower bound",
            actions=[{key: value[:256] for key, value in action.items()} for action in actions[-8:]],
            earlier_actions_omitted=len(actions) > 8,
            stream="complete" if reply.done else "uncertain",
        )
        for task in reply.tasks:
            if task is not asyncio.current_task():
                task.cancel()
        for stop in (self.ports.daemon.cancel, self.ports.synthesis.cancel, self.ports.sink.discard):
            self._spawn(stop(cancel), cleanup=True)

    def stop(self):
        if self._closing:
            return
        self.pending = None
        self._interrupt()
        event = Teardown(self.key)
        self.conversation.session.teardown(event)
        for task in self._tasks:
            if task is not asyncio.current_task():
                task.cancel()
        self._closing = asyncio.create_task(self._finish(event))

    async def _finish(self, event):
        await asyncio.gather(*self._tasks, *self._cleanup, return_exceptions=True)
        ports = self.ports
        try:
            await ports.daemon.teardown(event)
        except Exception as error:
            self._errors.append(error)
        results = await asyncio.gather(*(resource.close() for resource in
                                         (ports.daemon, ports.sink, ports.synthesis, ports.speech)),
                                       return_exceptions=True)
        self._errors.extend(error for error in results if isinstance(error, BaseException))

    async def close(self):
        self.stop()
        await asyncio.shield(self._closing)
        if self._errors:
            raise BaseExceptionGroup("household controller failed", self._errors)
