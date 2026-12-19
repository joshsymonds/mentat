"""Offline worker assembly over inherited, connected private sockets."""

import asyncio
import json
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from livekit import rtc
from livekit.agents import stt
from livekit.agents.voice import io
from livekit.plugins import elevenlabs, silero

from voice.house_contract import Admission, Approval, Cancel, Mic, Progress, Speaker, Teardown
from voice.house_live import open_household_worker
from voice.house_ports import Observation
from voice.house_responses import Final, Local
from voice.house_rooms import ApprovedStart, HouseRooms, Participant
from voice.request import consult_envelope, turn_request
from voice.tests.test_house_speech import Stream

ROOT = Path(__file__).resolve().parents[2]
MARKERS = ("orchidX", "cobaltX", "phoneX", "amberX")


def synthesis(text, **kwargs):
    stream = Stream()
    stream.output.put_nowait(SimpleNamespace(frame=rtc.AudioFrame(bytes(640), 16000, 1, 320)))
    stream.output.put_nowait(None)
    return stream


class Integration(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.registry = HouseRooms("issuer", b"k" * 32, lambda: 10)
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory())) / "state"
        self.enterContext(patch.object(elevenlabs.STT, "stream", side_effect=lambda **kw: Stream()))
        self.enterContext(patch.object(silero.VAD, "load")).return_value.stream.side_effect = Stream
        self.synth = self.enterContext(patch.object(elevenlabs.TTS, "synthesize", side_effect=synthesis))
        self.enterContext(patch.object(sys, "path", [str(ROOT / "voice"), *sys.path]))
        import agent
        self.agent = agent

    async def satellite(self, index):
        grant = self.registry.issue(ApprovedStart.WAKE, f"sat{index}", f"device{index}", f"Area{index}")
        identity = grant.identity
        trusted = Admission(identity, identity.room, identity.participant, Approval.HOUSEHOLD)
        peer = Participant(identity.participant, "sid", trusted.projection())
        obs = Observation(identity.room, (peer,), peer.sid)
        client, server = socket.socketpair()
        self.addCleanup(server.close)
        self.addCleanup(client.close)
        sat = SimpleNamespace(obs=obs, grant=grant, key=identity.interaction_id, eligible=False,
                              index=index, queue=asyncio.Queue(32), sequence=0,
                              server=server, config=dict(fd=server.fileno(), admission=trusted.projection()))

        async def connect(admission):
            self.assertTrue(admission == trusted)
            return await asyncio.open_connection(sock=client)

        sat.worker = await open_household_worker(
            self.registry, grant, obs, api_key="synthetic", send=sat.queue.put_nowait,
            eligible=lambda admission: admission == trusted and sat.eligible,
            connect=connect, clock=lambda: 10)
        self.addAsyncCleanup(sat.worker.close)
        sat.speech = sat.worker.room.speech
        opts = sat.speech._resources[0]._opts
        self.assertFalse(opts.keyterms or opts.previous_text or opts.enable_logging)
        self.assertEqual(opts.language_code, "en")
        return sat

    async def start(self, *satellites, phone=False):
        config = dict(rooms=[s.config for s in satellites], statePath=str(self.state))
        if phone:
            config["phone"] = turn_request("android-test", consult_envelope(
                "private-card-X", "", [], MARKERS[2]))
        proc = await asyncio.create_subprocess_exec(
            "node", "test/house-worker-harness.ts", cwd=ROOT,
            pass_fds=[s.config["fd"] for s in satellites],
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)

        async def cleanup():
            if proc.returncode is None:
                proc.kill()
                await proc.wait()

        self.addAsyncCleanup(cleanup)
        for sat in satellites:
            sat.server.close()
        proc.stdin.write(json.dumps(config).encode() + b"\n")
        if phone:
            self.assertTrue(await proc.stdout.readline() == b"phone-ready\n")
        return proc

    async def finish(self, proc):
        output, errors = await proc.communicate(b"release\n")
        self.assertTrue(proc.returncode == 0 and not errors)
        report = json.loads(output)
        self.assertTrue(report["clean"])
        return report

    async def submit_final(self, sat, command):
        audio = bytes([sat.index + 1]) * 640
        await sat.worker.receive(sat.obs, Mic(sat.key, sat.sequence, sat.sequence * 320, 16000, audio))
        self.assertTrue(await sat.speech._scribe._input_ch.get() == audio)
        text = command + " " + MARKERS[sat.index]
        sat.speech._scribe.output.put_nowait(SimpleNamespace(
            type=stt.SpeechEventType.FINAL_TRANSCRIPT, alternatives=[SimpleNamespace(text=text)]))
        final = await sat.queue.get()
        if isinstance(final, Cancel):
            self.assertEqual(final.response_id, sat.response)
            final = await sat.queue.get()
        self.assertTrue(final == Final(sat.key, sat.sequence, text))
        sat.sequence += 1
        return final

    async def ask(self, sat, command, decision=Local.UNHANDLED):
        await self.answer(sat, await self.submit_final(sat, command), decision)

    async def answer(self, sat, final, decision):
        await sat.worker.decision(sat.obs, final, decision)
        if decision is not Local.UNHANDLED:
            return
        first, second = await sat.queue.get(), await sat.queue.get()
        self.assertTrue(isinstance(first, Speaker) and isinstance(second, Speaker))
        self.assertEqual((first.interaction_id, first.response_id), (sat.key, second.response_id))
        self.assertEqual((first.sample_offset, second.sample_offset), (0, 320))
        sat.response = first.response_id

    async def progress(self, sat, count):
        if count == 640:
            await asyncio.gather(*sat.worker.controller.active.tasks)
        await sat.worker.receive(sat.obs, Progress(sat.key, sat.response, count))

    async def test_phone_and_two_satellites_keep_requests_results_and_cancellation_isolated(self):
        a, b = await self.satellite(0), await self.satellite(1)
        self.assertNotEqual(a.grant.identity.session_id, b.grant.identity.session_id)
        proc = await self.start(a, b, phone=True)
        await asyncio.gather(self.ask(a, "hold"), self.ask(b, "hold"))
        output = io.AgentOutput(Mock(), Mock(), Mock())
        output.audio = Mock(spec=io.AudioOutput)
        output.transcription = captions = Mock(spec=io.TextOutput)
        playback = self.agent.enable_early_captions(output)
        self.addAsyncCleanup(playback.aclose)
        await output.transcription.capture_text(MARKERS[2])
        self.assertTrue(captions.capture_text.await_args.args == (MARKERS[2],))
        for sat in (a, b):
            self.assertEqual(sat.worker.controller.conversation.session.confirmed, 0)
            self.assertTrue(sat.worker.controller.active.actions[0]["content"] ==
                            "result-" + MARKERS[sat.index])
        await a.worker.receive(a.obs, Cancel(a.key, a.response))
        self.assertEqual(await a.queue.get(), Cancel(a.key, a.response))
        await a.worker.close()
        self.assertTrue(await proc.stdout.readline() == b"first-closed\n")
        self.assertFalse(b.speech._closed)
        proc.stdin.write(b"release\n")
        await self.progress(b, 640)
        with self.assertRaises(PermissionError):
            await b.worker.receive(b.obs, Mic(b.key, 1, 320, 16000, bytes(640)))
        self.assertTrue(b.speech._scribe._input_ch.empty())
        await b.worker.close()
        report = await self.finish(proc)
        self.assertCountEqual(report["actions"], [0, 1, 2])
        self.assertEqual(report["interrupts"], [0])
        self.assertCountEqual(report["closed"], [0, 1, 2])

    async def test_correction_replaces_child_and_allowed_followup_keeps_it(self):
        sat = await self.satellite(0)
        proc = await self.start(sat)
        await self.ask(sat, "local", Local.HANDLED)
        await self.ask(sat, "hold")
        await self.ask(sat, "Actually, correction")
        await self.progress(sat, 640)
        sat.eligible = True
        await sat.worker.allow_followup(sat.obs)
        await self.ask(sat, "followup")
        await self.progress(sat, 640)
        sat.eligible = False
        with self.assertRaises(PermissionError):
            await sat.worker.allow_followup(sat.obs)
        self.assertTrue(sat.speech._closed)
        report = await self.finish(proc)
        self.assertEqual((report["children"], report["turns"]), ([0, 0], 3))

    async def test_two_interruptions_after_generation_discard_unplayed_text(self):
        sat = await self.satellite(0)
        proc = await self.start(sat)
        for command in ("initial", "Actually, correction", "Actually, correction again"):
            await self.ask(sat, command)
            # Generation and queueing can finish long before the listener hears it.
            await asyncio.gather(*sat.worker.controller.active.tasks)
            await self.progress(sat, 320)
        await sat.worker.close()
        report = await self.finish(proc)
        self.assertEqual(report["children"], [0, 0, 0])
        self.assertEqual(report["interrupts"], [])
        self.assertEqual(report["actions"], [0])
        self.assertEqual(report["bounded"], 2)

    async def test_real_channel_preserves_interrupted_prompt_and_never_replays_actions(self):
        sat = await self.satellite(0)
        proc = await self.start(sat)
        await self.ask(sat, "hold")
        await self.progress(sat, 370)
        await self.ask(sat, "Actually, correction")
        await self.progress(sat, 640)
        await sat.worker.close()
        report = await self.finish(proc)
        self.assertEqual((report["corrections"], report["actions"], report["interrupts"]), (1, [0], [0]))
        self.assertEqual(report["afterLocal"], 0)
        self.assertEqual([call.args[0] for call in self.synth.call_args_list], ["First.", " Second."] * 2)

    async def test_real_channel_local_timer_separates_interrupted_action_from_correction(self):
        sat = await self.satellite(0)
        proc = await self.start(sat)
        await self.ask(sat, "hold")
        await self.progress(sat, 370)
        await self.ask(sat, "Actually, set a timer", Local.HANDLED)
        await self.ask(sat, "Actually, correction, cancel it")
        await self.progress(sat, 640)
        await sat.worker.close()
        report = await self.finish(proc)
        # Same interrupted action as the direct correction above, but its
        # speech prefix and result must no longer accompany the correction.
        self.assertEqual(report["corrections"], 0)
        self.assertEqual(report["afterLocal"], 1)
        self.assertEqual((report["turns"], report["children"]), (2, [0, 0]))
        self.assertEqual((report["actions"], report["interrupts"]), ([0], [0]))

    async def test_local_turn_retires_completed_child_before_next_request(self):
        sat = await self.satellite(0)
        proc = await self.start(sat)
        async with asyncio.timeout(15):
            await self.ask(sat, "hold")
            await self.ask(sat, "Actually, correction")
            await self.progress(sat, 640)
            sat.eligible = True
            await sat.worker.allow_followup(sat.obs)
            await self.ask(sat, "set a timer", Local.HANDLED)
            await self.ask(sat, "Actually, correction, cancel it")
            await self.progress(sat, 640)
            await sat.worker.close()
            report = await self.finish(proc)
        self.assertEqual(report["children"], [0, 0, 0])
        self.assertEqual((report["turns"], report["afterLocal"]), (3, 1))
        self.assertEqual((report["actions"], report["interrupts"]), ([0], [0]))

    async def test_late_local_answer_cannot_close_newer_correction(self):
        sat = await self.satellite(0)
        proc = await self.start(sat)
        async with asyncio.timeout(15):
            timer = await self.submit_final(sat, "set a timer")
            await self.ask(sat, "hold")
            await self.progress(sat, 370)
            newer = await self.submit_final(sat, "Actually, correction")
            await sat.worker.decision(sat.obs, timer, Local.HANDLED)
            await self.answer(sat, newer, Local.UNHANDLED)
            await self.progress(sat, 640)
            await sat.worker.close()
            report = await self.finish(proc)
        self.assertEqual((report["turns"], report["corrections"]), (2, 1))
        self.assertEqual((report["actions"], report["interrupts"]), ([0], [0]))

    async def test_restart_and_teardown_leave_no_cross_session_canaries(self):
        first = await self.satellite(0)
        proc = await self.start(first)
        await self.ask(first, "initial")
        await self.progress(first, 640)
        await first.worker.receive(first.obs, Teardown(first.key))
        self.assertEqual((await self.finish(proc))["closed"], [0])
        if self.state.exists():
            self.assertFalse(any(m in self.state.read_text() for m in (*MARKERS, str(first.key))))
        with self.assertRaises(ValueError):
            self.registry.admit(first.obs.room, first.grant.token, first.obs.peers)
        second = await self.satellite(3)
        proc = await self.start(second)
        await self.ask(second, "fresh")
        await self.progress(second, 640)
        second.obs.peers[0].attributes.pop("approval")
        with self.assertRaises(ValueError):
            await second.worker.observe(second.obs)
        self.assertEqual((await self.finish(proc))["actions"], [3])

        idle = await self.satellite(1)
        idle.server.close()
        self.assertEqual(await idle.queue.get(), Teardown(idle.key))
        await idle.worker.close()
        self.assertTrue(idle.speech._scribe.closed)

    async def test_worker_is_packaged_but_live_admission_is_disabled(self):
        grant = self.registry.issue(ApprovedStart.PHYSICAL, "sat", "device", "Area")
        identity = grant.identity
        obs = Observation(identity.room, (Participant(identity.participant, "sid", {}),), "sid")
        connect = Mock()
        with self.assertRaises(ValueError):
            await open_household_worker(self.registry, grant, obs, api_key="synthetic",
                                        send=Mock(), connect=connect, eligible=Mock(), clock=lambda: 0)
        connect.assert_not_called()
        ctx = SimpleNamespace(job=SimpleNamespace(room=SimpleNamespace(name=obs.room)), shutdown=Mock())
        with patch.object(sys, "argv", ["agent.py", "connect", "--room", obs.room]):
            await self.agent.entrypoint(ctx)
        ctx.shutdown.assert_called_once_with(reason="unsupported voice room")
