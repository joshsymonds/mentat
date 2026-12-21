"""Offline tests for structured entertainment calls using the HA view fakes."""

import asyncio
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock

from test_phone_intent import (
    BadRequest, Forbidden, Request, TooLarge, Unavailable, UnsupportedMediaType, entertainment,
)

TV = "media_player.lg_webos_tv_oled65g2pua"
AVR = "media_player.denon_avr_x1700h"
ROOM = "media_player.living_room_ma"
GROUP = "media_player.whole_house"
PLAY = {"action": "playlist", "name": "Workout", "target": "living room"}
VOLUME = {"action": "volume", "audio": "music", "direction": "up", "room_only": True}
STEAM = {"action": "tv", "source": "Steam Machine"}


def playlist(name, source, number):
    return NS(name=name, uri=f"library://playlist/{number}", provider_mappings=[
        NS(provider_domain="spotify", provider_instance=source, available=True, in_library=True)
    ])


class EntertainmentTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.view = entertainment.EntertainmentView()
        self.user = NS(id="bridge", permissions=NS(check_entity=Mock(return_value=True)))
        self.call = AsyncMock()
        self.items = [playlist("Work-out", "Josh", 1), playlist("Workout", "Justin", 2),
                      playlist("Early Bird", "Josh", 3)]
        self.listing = AsyncMock(return_value=self.items)
        self.providers = [NS(domain="spotify", instance_id=name, name=f"Spotify [{name} Example]",
                             available=True) for name in ("Josh", "Justin")]
        mass = NS(providers=self.providers, music=NS(get_library_playlists=self.listing))
        self.states = {
            TV: NS(state="on", attributes={"app_id": "com.webos.app.hdmi2"}),
            AVR: NS(state="on", attributes={"source": "Apple TV", "volume_level": 0.4}),
            ROOM: NS(state="playing"), GROUP: NS(state="idle"),
            "media_player.living_room_apple_tv": NS(state="off"),
            "media_player.living_room": NS(state="idle"), "media_player.gnomon": NS(state="idle"),
            **{f"script.{name}": NS(state="off") for name in
               ("living_room_tv", "living_room_volume", "olive_rainforest")},
        }
        self.hass = NS(
            cloud=False, services=NS(async_call=self.call), states=self.states,
            exposed=set(self.states),
            config_entries=NS(async_loaded_entries=Mock(return_value=[NS(runtime_data=NS(mass=mass))])),
        )

    def request(self, data):
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        request = Request(self.hass, body)
        request["hass_user"] = self.user
        return request

    async def post(self, data):
        result = await self.view.post(self.request(data))
        self.assertEqual(result.keys(), {"ok", "detail"})
        self.assertIsInstance(result["ok"], bool)
        self.assertIsInstance(result["detail"], str)
        self.assertTrue(0 < len(result["detail"]) <= 500)
        return result

    def dispatched(self, domain, service, fields):
        self.call.assert_awaited_once_with(domain, service, fields, blocking=True, context=NS(user_id="bridge"))
        self.call.reset_mock()

    async def test_local_authenticated_loaded_only(self):
        for change in ("missing", "peer", "forwarded", "cloud"):
            request = self.request(STEAM)
            if change == "missing":
                request.clear()
            elif change == "peer":
                request.remote = "192.0.2.2"
            elif change == "forwarded":
                request.headers["X-Forwarded-For"] = "::1"
            self.hass.cloud = change == "cloud"
            with self.assertRaises(Forbidden):
                await self.view.post(request)
            request.read.assert_not_awaited()
        self.hass.cloud = False
        self.hass.config_entries.async_loaded_entries.return_value = []
        with self.assertRaises(Unavailable):
            await self.post(STEAM)
        self.call.assert_not_awaited()

    async def test_strict_union(self):
        for invalid in [
            b'{', b'{"action":"status","action":"tv","source":"Off"}', [], {}, {"action": "play"},
            {"action": "status", "entity_id": TV}, STEAM | {"user_id": "speaker"},
            STEAM | {"source": "steam"}, STEAM | {"source": []},
            VOLUME | {"direction": "loud"}, VOLUME | {"audio": "tv"}, VOLUME | {"room_only": 1},
            {"action": "volume", "audio": "TV", "direction": "up"},
            {"action": "playlist", "name": "Workout"}, PLAY | {"target": GROUP},
            PLAY | {"owner": "my"}, PLAY | {"owner": None}, PLAY | {"entity_id": ROOM},
            *(PLAY | {"name": name} for name in ("", "  ", "a\nb", "\ud800", "a"*501, 1)),
        ]:
            with self.subTest(invalid=invalid), self.assertRaises(BadRequest):
                await self.post(invalid)
        with self.assertRaises(TooLarge):
            await self.post(b" " * self.view.max_body_size + b"{}")
        request = self.request(STEAM)
        request.content_type = "text/plain"
        with self.assertRaises(UnsupportedMediaType):
            await self.view.post(request)
        self.call.assert_not_awaited()
        self.listing.assert_not_awaited()

    async def test_tv_and_status_reflect_actual_hardware(self):
        status = await self.post({"action": "status"})
        self.assertTrue(status["ok"])
        self.assertIn("Apple TV", status["detail"])
        self.call.assert_not_awaited()
        for source in ("Steam Machine", "Apple TV", "Off"):
            result = await self.post({"action": "tv", "source": source})
            self.dispatched("script", "living_room_tv", {"source": source})
            self.assertIn("Apple TV", result["detail"])
            self.assertEqual(result["ok"], source == "Apple TV")
        self.states[TV].attributes["app_id"] = "private app title"
        self.assertFalse((await self.post({"action": "tv", "source": "Apple TV"}))["ok"])
        self.states[AVR].attributes["source"] = "private title"*100
        self.assertNotIn("private", (await self.post({"action": "status"}))["detail"])
        self.states[TV].state = "unavailable"
        self.assertFalse((await self.post({"action": "status"}))["ok"])

    async def test_volume_and_olive_scripts_once(self):
        for audio, direction, room in [("music", "up", True), ("TV", "down", False)]:
            fields = dict(audio=audio, direction=direction, room_only=room)
            result = await self.post({"action": "volume", **fields})
            self.assertIn("request", result["detail"].lower())
            self.dispatched("script", "living_room_volume", fields)
        for name, target in [("Olive's Rainforest Music", "living room"),
                             ("Olive’s jungle sounds", "whole house"),
                             ("rain forest sounds for Olivia", "whole house")]:
            self.assertTrue((await self.post(PLAY | dict(name=name, target=target)))["ok"])
            self.dispatched("script", "olive_rainforest", {"room_only": target == "living room"})
        self.listing.assert_not_awaited()

    async def test_tv_reports_state_after_dispatch_even_on_timeout(self):
        def switch(*args, **kwargs):
            self.states[AVR].attributes["source"] = "Steam Machine"
            raise TimeoutError("private")

        self.call.side_effect = switch
        result = await self.post(STEAM)
        self.assertFalse(result["ok"])
        self.assertIn("Receiver input Steam Machine", result["detail"])
        self.assertNotIn("private", result["detail"])
        self.dispatched("script", "living_room_tv", {"source": "Steam Machine"})

    async def test_recheck_player_after_library_lookup(self):
        def revoke(**kwargs):
            self.hass.exposed.remove(ROOM)
            return self.items

        self.listing.side_effect = revoke
        self.assertFalse((await self.post(PLAY | {"owner": "josh"}))["ok"])
        self.call.assert_not_awaited()

    async def test_exact_spotify_mapping_and_target(self):
        for data, target, number in [
            (PLAY | {"owner": "josh"}, ROOM, 1),
            (PLAY | {"owner": "justin", "target": "whole house"}, GROUP, 2),
            (PLAY | {"name": "early bird"}, ROOM, 3),
        ]:
            result = await self.post(data)
            self.assertTrue(result["ok"])
            self.assertIn("request", result["detail"].lower())
            self.dispatched("music_assistant", "play_media", {
                "entity_id": target, "media_id": f"library://playlist/{number}",
                "media_type": "playlist", "enqueue": "replace",
            })

    async def test_no_guessing_or_fallback(self):
        self.assertIn("Whose", (await self.post(PLAY))["detail"])
        for data in [PLAY | {"name": "Early"}, PLAY | {"name": "Play Early Bird playlist"},
                     PLAY | {"name": "Early Bird", "owner": "justin"},
                     PLAY | {"name": "Olive's Rainforest Music", "owner": "josh"}]:
            self.assertFalse((await self.post(data))["ok"])
        item = self.items[-1]
        item.provider_mappings[0].in_library = False
        self.assertFalse((await self.post(PLAY | {"name": item.name}))["ok"])
        self.providers.pop()
        self.assertFalse((await self.post(PLAY | {"owner": "justin"}))["ok"])
        self.listing.side_effect = [[self.items[0]] * 200, [playlist("Workout", "Josh", 4)]]
        self.assertFalse((await self.post(PLAY | {"owner": "josh"}))["ok"])
        self.call.assert_not_awaited()

    async def test_no_hidden_denied_or_unavailable_targets(self):
        for data, entity in [
            (STEAM, "script.living_room_tv"), ({"action": "status"}, AVR),
            (VOLUME, ROOM), (VOLUME | {"room_only": False}, GROUP),
            (VOLUME, "script.living_room_volume"), (PLAY | {"owner": "josh"}, ROOM),
            (PLAY | {"name": "Olive's Rainforest Music"}, "script.olive_rainforest"),
        ]:
            self.hass.exposed.remove(entity)
            self.assertFalse((await self.post(data))["ok"])
            self.hass.exposed.add(entity)
            self.user.permissions.check_entity.side_effect = lambda e, p: e != entity
            self.assertFalse((await self.post(data))["ok"])
            self.user.permissions.check_entity.side_effect = None
        self.states[ROOM].state = "unavailable"
        self.assertFalse((await self.post(PLAY | {"owner": "josh"}))["ok"])
        self.call.assert_not_awaited()
        self.listing.assert_not_awaited()

    async def test_uncertain_and_cancelled_dispatch_are_never_replayed(self):
        self.call.side_effect = TimeoutError("private")
        result = await self.post(PLAY | {"owner": "justin"})
        self.assertFalse(result["ok"])
        self.assertNotIn("private", result["detail"])
        self.call.assert_awaited_once()
        self.call.reset_mock()
        self.call.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await self.post(STEAM)
        self.call.assert_awaited_once()
