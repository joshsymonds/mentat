"""Narrow authenticated tool endpoints. No utterance or service name is accepted."""
from __future__ import annotations

import asyncio
import json
import re

from aiohttp import web
from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.components import http
from homeassistant.components.assist_satellite.const import DATA_COMPONENT as SATELLITES
from homeassistant.components.intent.const import TIMER_DATA
from homeassistant.components.timer_list import async_get_timer_list_entity
from homeassistant.components.timer_list.const import DATA_COMPONENT as TIMER_LISTS
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context
from homeassistant.helpers import device_registry as dr, entity_registry as er, network

from .const import DOMAIN
from .entertainment import _allowed
from .room_timer import timer_request
from .tool_http import _loopback, _unique_object


class ToolView(http.HomeAssistantView):
    requires_auth = True
    max_body_size = 4096

    async def post(self, request):
        hass = request.app[http.KEY_HASS]
        user = request.get(http.KEY_HASS_USER)
        if not user or not user.id or not _loopback(request) or network.is_cloud_connection(hass):
            raise web.HTTPForbidden
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType
        if not hass.config_entries.async_loaded_entries(DOMAIN):
            raise web.HTTPServiceUnavailable
        try:
            data = json.loads(await request.read(), object_pairs_hook=_unique_object)
            if not isinstance(data, dict):
                raise ValueError
        except (ValueError, RecursionError):
            raise web.HTTPBadRequest from None
        try:
            return self.json(await self.run(hass, user, data))
        except Exception:
            return self.json({"ok": False, "detail": "Outcome unknown. Do not retry."})


def _available(hass, entry):
    if not entry or entry.disabled:
        return False
    state = hass.states.get(entry.entity_id)
    return state is not None and state.state not in ("unavailable", "unknown")


def _esphome_timer_list(hass, user, source, satellite, *, write):
    """Follow the satellite's own link, even if its entities have been renamed."""
    # ESPHome keeps its list available while disconnected, but drops timer
    # events instead of replaying them when the device returns.
    config = satellite.config_entry
    if (config.entry_id != source.config_entry_id or config.state != ConfigEntryState.LOADED
            or not config.runtime_data.available):
        return None

    target = satellite.timer_list_entity_id
    if not target or TIMER_LISTS not in hass.data:
        return None
    entry = er.async_get(hass).async_get(target)
    if (not _available(hass, entry) or entry.domain != "timer_list"
            or entry.platform != source.platform or entry.device_id != source.device_id
            or entry.config_entry_id != source.config_entry_id):
        return None
    # Every successful operation returns the remaining timers.
    if (not user.permissions.check_entity(target, POLICY_READ)
            or (write and not user.permissions.check_entity(target, POLICY_CONTROL))):
        return None
    entity = async_get_timer_list_entity(hass, target)
    if not entity or entity.entity_id != target or not entity.available:
        return None
    return entity


class RoomTimerView(ToolView):
    url = "/api/mentat/room_timer"
    name = "api:mentat:room_timer"

    async def run(self, hass, user, data):
        source = data.pop("satellite", None)
        if (not isinstance(source, str) or not re.fullmatch(r"assist_satellite\.[a-z0-9_]+", source)
                or not user.permissions.check_entity(source, POLICY_CONTROL)):
            return {"ok": False, "detail": "No timer device."}
        unavailable = {"ok": False, "detail": "Timer device unavailable."}
        registry = er.async_get(hass)
        entry = registry.async_get(source)
        if not _available(hass, entry) or not entry.device_id or SATELLITES not in hass.data:
            return unavailable
        device = dr.async_get(hass).async_get(entry.device_id, include_composite_devices=False)
        satellite = hass.data[SATELLITES].get_entity(source)
        if (not device or device.disabled or device.config_entry_id != entry.config_entry_id
                or not satellite or satellite.entity_id != source or not satellite.available):
            return unavailable

        context = Context(user_id=user.id)
        if entry.platform == "esphome":
            entity = _esphome_timer_list(hass, user, entry, satellite, write=data.get("operation") != "list")
            if entity is None:
                return unavailable
            return await timer_request(entity, None, data, context)

        # Only handler-based satellites with no timer list may use the manager.
        entries = er.async_entries_for_device(registry, device.id, include_disabled_entities=True)
        if satellite.timer_list_entity_id or any(item.domain == "timer_list" for item in entries):
            return unavailable
        manager = hass.data.get(TIMER_DATA)
        if not manager or not manager.is_timer_device(device.id):
            return unavailable
        return await timer_request(manager, device.id, data, context)


_SWITCHABLE = ("light", "fan", "media_player")
_ACTIONS = {
    "on": (_SWITCHABLE, "turn_on", None),
    "off": (_SWITCHABLE, "turn_off", None),
    "brightness": (("light",), "turn_on", "brightness_pct"),
    "speed": (("fan",), "set_percentage", "percentage"),
    "temperature": (("climate",), "set_temperature", "temperature"),
    "volume": (("media_player",), "volume_set", "volume_level"),
    "pause": (("media_player",), "media_pause", None),
    "resume": (("media_player",), "media_play", None),
    "next": (("media_player",), "media_next_track", None),
    "previous": (("media_player",), "media_previous_track", None),
    "mute": (("media_player",), "volume_mute", None),
    "unmute": (("media_player",), "volume_mute", None),
}


def inventory(hass, user):
    rows = []
    for state in hass.states.async_all():
        if state.domain == "sensor":
            if state.attributes.get("device_class") not in {"temperature", "humidity", "illuminance", "carbon_dioxide"}:
                continue
        elif state.domain not in (*_SWITCHABLE, "climate"):
            continue
        if not _allowed(hass, user, state.entity_id, POLICY_READ):
            continue
        attrs = state.attributes
        rows.append([state.entity_id, str(attrs.get("friendly_name", ""))[:48], state.state[:32],
                     attrs.get("unit_of_measurement"), attrs.get("brightness"), attrs.get("volume_level"),
                     attrs.get("temperature")])
    return json.dumps(rows, separators=(",", ":"), ensure_ascii=False)


_CHECKS = 11  # Allow up to two seconds of the six-second HTTP budget.


def _matches(state, action, value, previous_track):
    if not state or state.state in ("unknown", "unavailable"):
        return False
    attrs = state.attributes
    if action in ("on", "off"):
        if state.domain == "media_player" and action == "on":
            return state.state in ("on", "playing", "paused", "idle", "buffering")
        return state.state == action
    if action in ("mute", "unmute"):
        return attrs.get("is_volume_muted") is (action == "mute")
    if action in ("pause", "resume"):
        return state.state == ("paused" if action == "pause" else "playing")
    if action in ("next", "previous"):
        track = attrs.get("media_content_id")
        return bool(previous_track and track and track != previous_track)
    if action in ("speed", "brightness"):
        if value == 0:
            return state.state == "off"
        if state.state != "on":
            return False
    if action == "brightness":
        level = attrs.get("brightness")
        return type(level) in (int, float) and abs(level - value * 255 / 100) <= 0.5
    field = _ACTIONS[action][2]
    expected = value / 100 if action == "volume" else value
    return type(attrs.get(field)) in (int, float) and attrs[field] == expected


class HomeDevicesView(ToolView):
    url = "/api/mentat/home_devices"
    name = "api:mentat:home_devices"

    async def run(self, hass, user, data):
        action = data.get("action")
        if data == {"action": "list"}:
            return {"ok": True, "detail": inventory(hass, user)}
        invalid = {"ok": False, "detail": "Invalid or unavailable target or value."}
        if not isinstance(action, str) or action not in _ACTIONS:
            return invalid
        domains, service, field = _ACTIONS[action]
        targets = data.get("entities")
        if (not isinstance(targets, list) or not 1 <= len(targets) <= 32
                or not all(isinstance(e, str) and re.fullmatch(r"[a-z_]+\.[a-z0-9_]+", e) for e in targets)):
            return invalid
        domain = targets[0].split(".")[0]
        if domain not in domains or len(set(targets)) != len(targets):
            return invalid
        payload = {"entity_id": targets}
        value = data.get("value")
        if field:
            if set(data) != {"action", "entities", "value"} or type(value) not in (int, float) or not 0 <= value <= 100:
                return invalid
            payload[field] = value / 100 if field == "volume_level" else value
        elif set(data) != {"action", "entities"}:
            return invalid
        if action in ("mute", "unmute"):
            payload["is_volume_muted"] = action == "mute"
        previous = {}
        for entity in targets:
            state = hass.states.get(entity)
            if (not state or state.domain != domain or state.state in ("unknown", "unavailable")
                    or not _allowed(hass, user, entity)):
                return invalid
            if field == "temperature" and not (state.attributes.get("min_temp", 100) <= value
                                               <= state.attributes.get("max_temp", 0)):
                return invalid
            if action in ("next", "previous") and _allowed(hass, user, entity, POLICY_READ):
                previous[entity] = state.attributes.get("media_content_id")
        await hass.services.async_call(domain, service, payload, blocking=True, context=Context(user_id=user.id))
        for attempt in range(_CHECKS):
            if attempt:
                await asyncio.sleep(0.2)
            confirmed = sum(
                _allowed(hass, user, entity, POLICY_READ)
                and _matches(hass.states.get(entity), action, value, previous.get(entity))
                for entity in targets
            )
            if confirmed == len(targets):
                effect = "Track change" if action in ("next", "previous") else "Requested state"
                return {"ok": True, "detail": f"{effect} confirmed on all targets."}
        return {"ok": False, "detail": f"Confirmed {confirmed} of {len(targets)} targets. "
                                      "Remaining outcomes unknown. Do not retry."}
