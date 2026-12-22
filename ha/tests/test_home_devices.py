"""Check actual device feedback on the authenticated HA action path."""
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from tool_fakes import home_tools


class DeviceFeedback(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(home_tools, "_CHECKS", 1, create=True))
        self.user = NS(id="test", permissions=NS(check_entity=lambda *_: True))
        self.call = AsyncMock()
        self.hass = NS(states={}, exposed=set(), services=NS(async_call=self.call))
        self.view = home_tools.HomeDevicesView()

    def device(self, name, state, **attrs):
        self.hass.states[name] = NS(state=state, attributes=attrs, domain=name.split(".")[0])
        self.hass.exposed.add(name)

    async def run_action(self, action, **args):
        self.call.reset_mock()
        result = await self.view.run(self.hass, self.user, dict(
            action=action, entities=list(self.hass.states), **args))
        self.call.assert_awaited_once()
        return result

    async def test_count_only_verified_targets_and_do_not_replay(self):
        self.device("light.one", "on")
        self.device("light.two", "off")
        result = await self.run_action("on")
        self.assertFalse(result["ok"])
        self.assertIn("1 of 2", result["detail"])
        self.assertIn("Do not retry", result["detail"])
        self.call.side_effect = lambda *a, **kw: self.device("light.two", "on")
        self.assertTrue((await self.run_action("on"))["ok"])
        self.call.side_effect = lambda *a, **kw: self.hass.exposed.clear()
        self.assertFalse((await self.run_action("on"))["ok"])

    async def test_read_back_the_requested_property_and_units(self):
        for name, action, value, state, attrs in [
            ("light.one", "brightness", 50, "on", {"brightness": 128}),
            ("fan.one", "speed", 50, "on", {"percentage": 50}),
            ("media_player.one", "volume", 50, "playing", {"volume_level": 0.50}),
            ("climate.one", "temperature", 22, "heat", {"temperature": 22, "min_temp": 10, "max_temp": 30}),
        ]:
            with self.subTest(action=action):
                self.hass.states.clear()
                self.device(name, state, **attrs)
                self.assertTrue((await self.run_action(action, value=value))["ok"])
                self.assertFalse((await self.run_action(action, value=value + 2))["ok"])

    async def test_media_actions_require_observable_evidence(self):
        self.device("media_player.one", "paused", is_volume_muted=False, media_content_id="old")
        self.assertFalse((await self.run_action("mute"))["ok"])
        self.assertTrue((await self.run_action("pause"))["ok"])
        self.assertFalse((await self.run_action("next"))["ok"])
        self.call.side_effect = lambda *a, **kw: self.device("media_player.one", "playing", media_content_id="new")
        self.assertTrue((await self.run_action("next"))["ok"])
