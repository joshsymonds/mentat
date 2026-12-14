import asyncio
import json
import secrets
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import jwt

from voice.house_rooms import ApprovedStart, HouseRooms, Participant

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent


class HouseRoomTests(unittest.TestCase):
    def setUp(self):
        self.now = 100
        self.key = secrets.token_bytes(64)
        self.rooms = HouseRooms("house", self.key, lambda: self.now)

    def issue(self, start=ApprovedStart.WAKE):
        grant = self.rooms.issue(start, "sat", "device", "Hall")
        signed = jwt.api_jws.decode_complete(grant.token, self.key, algorithms=["HS256"])
        claims = json.loads(signed["payload"])
        peer = Participant(claims["sub"], "sid", claims["attributes"])
        return grant, peer, claims

    def test_approved_interactions_mint_fresh_scoped_livekit_grants(self):
        ids = set()
        for start in (ApprovedStart.WAKE, ApprovedStart.WAKE, ApprovedStart.PHYSICAL):
            grant, peer, claims = self.issue(start)
            identity = grant.identity
            self.assertEqual(identity.interaction_id.version, 4)
            ids.add(identity.interaction_id)
            self.assertEqual(claims["sub"], f"adapter-{identity.interaction_id}")
            self.assertEqual(claims["iss"], "house")
            self.assertEqual((claims["iat"], claims["nbf"], claims["exp"], grant.expires_at),
                             (100, 100, 160, 160))
            self.assertEqual(claims["video"], dict(
                room=f"house-v1-{identity.interaction_id}", roomJoin=True, canPublish=True,
                canPublishSources=["microphone"], canSubscribe=True, canPublishData=True,
                canUpdateOwnMetadata=False))
            self.assertTrue(grant.token not in repr(grant))
            self.rooms.admit(identity.room, grant.token, [peer])
        self.assertEqual(len(ids), 3)

    def test_unapproved_start_and_replayed_admission_are_rejected(self):
        for start in (None, True, "wake"):
            with self.assertRaises(ValueError):
                self.rooms.issue(start, "sat", "device", "Hall")
        grant, peer, _ = self.issue()
        other, _, _ = self.issue()
        for room in ("", "house-v1-unknown", other.identity.room):
            with self.assertRaises(ValueError):
                self.rooms.admit(room, grant.token, [peer])
        self.now = 159
        self.rooms.admit(grant.identity.room, grant.token, [peer])
        with self.assertRaises(ValueError):
            self.rooms.admit(grant.identity.room, grant.token, [peer])

    def test_expired_tampered_and_wrong_issuer_grants_are_rejected(self):
        for now in (99, 160):
            grant, peer, _ = self.issue()
            self.now = now
            with self.assertRaises(ValueError):
                self.rooms.admit(grant.identity.room, grant.token, [peer])
            self.now = 100
        for case in ("missing", "signature", "algorithm", "iss", "sub", "exp", "room",
                     "roomAdmin", "canPublishSources", "canUpdateOwnMetadata", "attributes"):
            with self.subTest(case=case):
                grant, peer, claims = self.issue()
                if case in ("iss", "sub", "exp"):
                    claims[case] = 161 if case == "exp" else "other"
                elif case == "attributes":
                    claims["attributes"]["area"] = "Office"
                elif case in ("room", "roomAdmin", "canPublishSources", "canUpdateOwnMetadata"):
                    claims["video"][case] = {"room": "other", "canPublishSources": ["camera"]}.get(case, True)
                key = secrets.token_bytes(64) if case == "signature" else self.key
                token = jwt.encode(claims, key, algorithm="HS512" if case == "algorithm" else "HS256")
                with self.assertRaises(ValueError):
                    self.rooms.admit(grant.identity.room, "" if case == "missing" else token, [peer])

    def test_wrong_or_additional_participant_closes_admission(self):
        for change in (lambda p: [], lambda p: [replace(p, identity="other")],
                       lambda p: [p, replace(p, sid="second")]):
            grant, peer, _ = self.issue()
            with self.assertRaises(ValueError):
                self.rooms.admit(grant.identity.room, grant.token, change(peer))
            self.assert_closes(change)
        self.assert_closes(lambda p: [replace(p, sid="replacement")])
        self.assert_closes(lambda p: [p], sender="other")

    def assert_closes(self, change, sender="sid"):
        grant, peer, _ = self.issue()
        room = grant.identity.room
        membership = self.rooms.admit(room, grant.token, [peer])
        with self.assertRaises(ValueError):
            membership.check(room, change(peer), sender)
        with self.assertRaises(ValueError):
            membership.check(room, [peer], peer.sid)

    def test_spoofed_or_mutated_context_is_rejected(self):
        for field in ("satellite", "device", "area", "surface", "approval", "user"):
            grant, peer, _ = self.issue()
            peer.attributes[field] = "other"
            with self.assertRaises(ValueError):
                self.rooms.admit(grant.identity.room, grant.token, [peer])
            self.assert_closes(lambda p: [replace(p, attributes={**p.attributes, field: "other"})])
        self.assert_closes(lambda p: [replace(p, metadata="personal")])

    def test_unknown_and_house_rooms_never_enter_phone_audio(self):
        house = self.issue()[0].identity.room
        for room, argv, allowed in (
            (house, ["start"], False), (house, ["connect", "--room", house], False),
            ("", ["start"], False), ("dev-x", ["start"], False),
            ("dev-x", ["connect", "--room", "dev-y"], False),
            ("android-call", ["start"], True), ("dev-x", ["connect", "--room", "dev-x"], True),
        ):
            ctx = SimpleNamespace(job=SimpleNamespace(room=SimpleNamespace(name=room)), shutdown=Mock())
            with self.subTest(room=room, mode=argv[0]), patch.object(sys, "argv", ["agent.py", *argv]), \
                    patch.object(agent, "ScribeCommitController", side_effect=StopAsyncIteration) as setup:
                if allowed:
                    with self.assertRaises(StopAsyncIteration):
                        asyncio.run(agent.entrypoint(ctx))
                else:
                    asyncio.run(agent.entrypoint(ctx))
                    ctx.shutdown.assert_called_once()
                    setup.assert_not_called()

    def test_validated_projection_has_only_household_authority(self):
        grant, peer, _ = self.issue()
        room = grant.identity.room
        membership = self.rooms.admit(room, grant.token, [peer])
        admission = membership.check(room, [peer], peer.sid)
        self.assertEqual(admission.projection(), dict(
            version="house-v1", interactionId=str(grant.identity.interaction_id),
            participant=peer.identity, room=room, sessionId="voice-" + room,
            surface="home-assistant", approval="household",
            satellite="sat", device="device", area="Hall"))
