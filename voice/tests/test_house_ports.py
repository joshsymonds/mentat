from dataclasses import replace
import unittest
from uuid import UUID

from voice.house_channel import HouseChannel
from voice.house_contract import Admission, Approval, Cancel, Interaction, Progress, Response, Speaker, Teardown
from voice.house_ports import Conversation, open_worker
from voice.house_responses import Dispatch, Final, Local


class WorkerContract(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.interaction_id = UUID(int=1)
        identity = Interaction(self.interaction_id, "sat", "device", "Kitchen")
        self.trusted = Admission(identity, identity.room, identity.participant, Approval.HOUSEHOLD)

    def test_worker_ports_preserve_response_and_unknown_progress(self):
        ids = iter([UUID(int=2), UUID(int=3), UUID(int=2)])
        worker = Conversation(self.trusted, lambda: 10, ids.__next__)
        final = Final(self.interaction_id, 1, "first")
        worker.session.receive(final)
        first = worker.route(final, Local.UNHANDLED)
        response = first.response
        rid = response.response_id
        self.assertEqual(response, Response(self.interaction_id, UUID(int=2)))
        worker.apply(response, Speaker(self.interaction_id, 0, 0, 16000, b"\0\0", rid))
        worker.apply(response, Progress(self.interaction_id, rid, 1))
        worker.apply(response, Progress(self.interaction_id, rid, None))
        self.assertEqual((worker.session.confirmed, worker.session.played_samples), (1, None))
        worker.session.complete(response, "finished")
        self.assertIsNone(worker.apply(response, Cancel(self.interaction_id, rid)))
        correction = Final(self.interaction_id, 2, "second")
        worker.session.receive(correction)
        second = worker.route(correction, Local.UNHANDLED)
        self.assertNotEqual(second.response, response)
        self.assertEqual(worker.session.result(response), "finished")
        self.assertIsNone(worker.session.result(second.response))
        with self.assertRaises(ValueError):
            worker.apply(second.response, Progress(self.interaction_id, rid, 0))
        third = Final(self.interaction_id, 3, "third")
        worker.session.receive(third)
        with self.assertRaises(ValueError):
            worker.route(third, Local.UNHANDLED)

    async def test_private_channel_has_no_implicit_admission(self):
        with self.assertRaises(PermissionError):
            HouseChannel(self.trusted.projection())
        with self.assertRaises(PermissionError):
            await open_worker(Conversation(self.trusted, lambda: 0, lambda: UUID(int=2)), None)
        codec = HouseChannel(self.trusted)
        response = Response(self.interaction_id, UUID(int=2))
        foreign = replace(self.trusted, expected=replace(self.trusted.expected, area="Hall"))
        with self.assertRaises(ValueError):
            codec.encode(Dispatch(foreign, Final(self.interaction_id, 1, "hello"), response))
        with self.assertRaises(ValueError):
            codec.encode(Teardown(UUID(int=4)))
        header = (f'{{"kind":"event","interactionId":"{self.interaction_id}",'
                  f'"responseId":"{response.response_id}","event":').encode()
        valid = header + b'{"kind":"text_delta","text":"ok"}}\n'
        with self.assertRaises(ValueError):
            codec.decode(valid, Response(self.interaction_id, UUID(int=3)))
        for bad in (valid[:-1], valid + valid, valid.replace(b'"ok"', b'false'),
                    valid.replace(b'text_delta', b'other'), valid.replace(b'"ok"', b'"ok","text":"x"')):
            with self.assertRaises(ValueError):
                codec.decode(bad, response)
