"""Run directly under installed HA to exercise the view and native timer events."""
import asyncio
from datetime import timedelta
from importlib.util import find_spec
import json
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "mentat"))
from room_timer import timer_request


class Timers(unittest.IsolatedAsyncioTestCase):
    async def test_native_timer_selection_and_limits(self):
        def item(key, status):
            return SimpleNamespace(timer_id=key, status=status, name="tea",
                                   remaining_at=lambda now: timedelta(seconds=2.25))

        timers = [item("a", "active"), item("b", "paused"),
                  item("c", "cancelled"), item("d", "finished")]
        owner = SimpleNamespace(timers=timers, async_set_context=Mock(),
                                async_add_time=AsyncMock(), async_cancel_timer=AsyncMock(),
                                async_create_timer=AsyncMock())

        async def call(op, **data):
            return await timer_request(owner, None, {"operation": op, **data}, "caller")

        self.assertEqual(json.loads((await call("list"))["detail"]), [
            {"id": "a", "label": "tea", "seconds": 3, "active": True},
            {"id": "b", "label": "tea", "seconds": 3, "active": False},
        ])
        self.assertFalse((await call("cancel", label="tea"))["ok"])
        self.assertFalse((await call("cancel", id="a", label="coffee"))["ok"])
        self.assertFalse((await call("cancel", id="c"))["ok"])
        self.assertFalse((await call("update", id="d", seconds=10))["ok"])
        for delta in (-3, 0, 86398):
            self.assertFalse((await call("update", id="b", deltaSeconds=delta))["ok"])
        timers.extend(item(str(i), "paused") for i in range(14))
        self.assertFalse((await call("start", seconds=1))["ok"])
        owner.async_set_context.assert_not_called()
        owner.async_create_timer.assert_not_awaited()
        owner.async_cancel_timer.assert_not_awaited()
        owner.async_add_time.assert_not_awaited()
        self.assertTrue((await call("update", id="b", seconds=1))["ok"])
        owner.async_set_context.assert_called_once_with("caller")
        owner.async_add_time.assert_awaited_once_with("b", timedelta(seconds=-1.25))

    async def test_scope_and_ambiguity(self):
        async def cancel(timer_id):
            del manager.timers[timer_id]

        async def update(timer_id, duration):
            manager.timers[timer_id].seconds_left += int(duration.total_seconds())

        def make(device):
            return SimpleNamespace(device_id=device, seconds_left=180, name='tea', is_active=True,
                                   conversation_command=None)
        manager = SimpleNamespace(timers={'a': make('room'), 'b': make('room'), 'c': make('other')},
                                  async_add_time=update, async_cancel_timer=cancel)
        manager.timers["delayed"] = make("room")
        manager.timers["delayed"].conversation_command = "open door"
        async def call(op, **data):
            return await timer_request(manager, 'room', {'operation': op, **data}, None)
        self.assertFalse((await call('cancel', label='tea'))['ok'])
        self.assertFalse((await call('cancel', id='c'))['ok'])
        self.assertFalse((await call("cancel", id="delayed"))["ok"])
        self.assertFalse((await call('update', id='a', deltaSeconds=-181))['ok'])
        self.assertTrue((await call('cancel', id='a'))['ok'])
        self.assertTrue((await call('update', seconds=90))['ok'])
        self.assertTrue((await call('update', deltaSeconds=30))['ok'])
        self.assertEqual(manager.timers['b'].seconds_left, 120)
        self.assertEqual(manager.timers['c'].seconds_left, 180)
        self.assertIn('tea', (await call('list'))['detail'])
        for args in ({'seconds': True}, {'seconds': -3}, {'seconds': 100000},
                     {'seconds': 5, 'conversation_command': 'open door'}):
            self.assertFalse((await call('start', **args))['ok'])


async def installed_check():
    from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
    from homeassistant.components.assist_satellite.const import DATA_COMPONENT as SATELLITES
    from homeassistant.components.intent.const import TIMER_DATA
    from homeassistant.components.intent.timers import TimerManager, TimerEventType
    from homeassistant.components.timer_list import InMemoryTimerListEntity
    from homeassistant.components.timer_list.const import DATA_COMPONENT as LISTS
    from homeassistant.config_entries import ConfigEntries, ConfigEntry, ConfigEntryState
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er
    from custom_components.mentat.home_tools import RoomTimerView

    # The core-only HA wrapper lacks optional ESPHome dependencies.
    esphome = find_spec("aioesphomeapi") is not None
    if esphome:
        from homeassistant.components.esphome.assist_satellite import EsphomeAssistSatellite
        from homeassistant.components.esphome.timer_list import EsphomeTimerList

    with tempfile.TemporaryDirectory(dir=".") as root:
        hass = HomeAssistant(str(Path(root).resolve()))
        hass.config_entries = ConfigEntries(hass, {})
        await hass.config_entries.async_initialize()
        dr.async_setup(hass)
        for registry in (ar, dr, er):
            await registry.async_load(hass, load_empty=True)
        entities = er.async_get(hass)
        satellites, lists = {}, {}
        hass.data[SATELLITES] = SimpleNamespace(get_entity=satellites.get)
        hass.data[LISTS] = SimpleNamespace(get_entity=lists.get)

        async def room(name, mac, platform="esphome"):
            config = ConfigEntry(domain=platform, title=name, version=1, minor_version=1,
                                 data={}, options={}, discovery_keys={}, source="user",
                                 unique_id=mac, subentries_data=None, state=ConfigEntryState.LOADED)
            config.runtime_data = SimpleNamespace(available=True, client=Mock(),
                                                  device_info=SimpleNamespace(mac_address=mac))
            hass.config_entries._entries[config.entry_id] = config
            device = dr.async_get(hass).async_get_or_create(
                config_entry_id=config.entry_id, connections={(dr.CONNECTION_NETWORK_MAC, mac)})

            def register(domain, state):
                entry = entities.async_get_or_create(
                    domain, platform, f"{mac}-{domain}", config_entry=config,
                    device_id=device.id, suggested_object_id=name)
                hass.states.async_set(entry.entity_id, state)
                return entry.entity_id

            source = register("assist_satellite", "idle")
            satellite = SimpleNamespace(config_entry=config, timer_list_entity_id=None, available=True)
            if platform == "esphome":
                target = register("timer_list", "0")
                if esphome:
                    satellite = EsphomeAssistSatellite(config)
                    timers = EsphomeTimerList(config.runtime_data, mac)
                else:
                    satellite.timer_list_entity_id = target
                    timers = InMemoryTimerListEntity()
                timers.hass, timers.entity_id = hass, target
                timers.async_write_ha_state = Mock()
                await timers.async_added_to_hass()
                lists[target] = timers
            satellite.hass, satellite.entity_id = hass, source
            satellites[source] = satellite
            return source, device.id

        kitchen, device = await room("kitchen", "00:00:00:00:00:01")
        hall, _ = await room("hall", "00:00:00:00:00:02")
        target = satellites[kitchen].timer_list_entity_id
        timers = lists[target]
        runtime = satellites[kitchen].config_entry.runtime_data
        denied = set()
        user = SimpleNamespace(id="caller", permissions=SimpleNamespace(
            check_entity=lambda entity, policy: (entity, policy) not in denied))

        async def run(operation, *, source=kitchen, ok=True, **args):
            result = await RoomTimerView().run(hass, user, dict(
                operation=operation, satellite=source, **args))
            assert result["ok"] is ok, result
            if ok:
                return json.loads(result["detail"])

        # Voice PE has no TimerManager handler. Keep a same-name timer in another room.
        other, = await run("start", source=hall, label="tea", seconds=300)
        item, = await run("start", label="tea", seconds=127)
        key = item["id"]
        assert item == {"id": key, "label": "tea", "seconds": 127, "active": True}
        await run("cancel", id=other["id"], ok=False)
        await run("update", id=other["id"], seconds=1, ok=False)
        assert await run("list") == [item]
        await run("update", label="TEA", deltaSeconds=1)
        await timers.async_pause_timer(key)
        changed, = await run("update", id=key, seconds=90)
        assert changed == dict(item, active=False, seconds=90)
        await run("update", id=key, deltaSeconds=-90, ok=False)
        assert await run("cancel", id=key) == []
        await run("cancel", id=key, ok=False)
        assert await run("list", source=hall) == [other]
        if esphome:
            events = runtime.client.send_voice_assistant_timer_event.call_args_list
            assert [call.args[0].name for call in events] == [
                "VOICE_ASSISTANT_TIMER_" + event
                for event in ("STARTED", "UPDATED", "UPDATED", "UPDATED", "CANCELLED")]
            assert all(call.args[1] == key for call in events)

        manager = hass.data[TIMER_DATA] = TimerManager(hass)
        events = []
        manager.register_handler(device, lambda event, info: events.append(event))
        assert await run("list") == []
        for entity, policy in ((kitchen, POLICY_CONTROL), (target, POLICY_CONTROL), (target, POLICY_READ)):
            denied.add((entity, policy))
            await run("start", seconds=60, ok=False)
            if policy == POLICY_READ:
                await run("list", ok=False)
            denied.clear()
        for entity in (kitchen, target):
            state = hass.states.get(entity).state
            hass.states.async_set(entity, "unavailable")
            await run("start", seconds=60, ok=False)
            hass.states.async_set(entity, state)
        runtime.available = False
        await run("start", seconds=60, ok=False)
        runtime.available = True
        del lists[target]
        await run("start", seconds=60, ok=False)
        lists[target] = lists[satellites[hall].timer_list_entity_id]
        await run("start", seconds=60, ok=False)
        lists[target] = timers
        entities.async_update_entity(target, disabled_by=er.RegistryEntryDisabler.USER)
        await run("start", seconds=60, ok=False)
        entities.async_update_entity(target, disabled_by=None)
        entities.async_update_entity(target, device_id=entities.async_get(hall).device_id)
        await run("start", seconds=60, ok=False)
        assert not events and not manager.timers and len(timers.timers) == 1
        assert await run("list", source=hall) == [other]
        await run("cancel", source=hall)

        legacy, legacy_device = await room("legacy", "00:00:00:00:00:03", "legacy")
        await run("start", source=legacy, seconds=60, ok=False)
        manager.register_handler(legacy_device, lambda event, info: events.append(event))
        await run("start", source=legacy, label="tea", seconds=127)
        await run("update", source=legacy, deltaSeconds=1)
        await run("cancel", source=legacy)
        assert events == [TimerEventType.STARTED, TimerEventType.UPDATED, TimerEventType.CANCELLED], events
        entities.async_get_or_create("timer_list", "legacy", "disabled", device_id=legacy_device,
                                     disabled_by=er.RegistryEntryDisabler.USER)
        await run("start", source=legacy, seconds=60, ok=False)
        print(f"Room alarms verified with {type(timers).__name__} and TimerManager")


if __name__ == '__main__':
    asyncio.run(installed_check())
