"""Narrow authenticated tool endpoints. No utterance or service name is accepted."""
from __future__ import annotations

import json
import re

from aiohttp import web
from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.components import http
from homeassistant.components.intent.const import TIMER_DATA
from homeassistant.core import Context
from homeassistant.helpers import entity_registry as er, network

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


class RoomTimerView(ToolView):
    url = "/api/mentat/room_timer"
    name = "api:mentat:room_timer"

    async def run(self, hass, user, data):
        satellite = data.pop("satellite", None)
        if (not isinstance(satellite, str) or not re.fullmatch(r"assist_satellite\.[a-z0-9_]+", satellite)
                or not user.permissions.check_entity(satellite, POLICY_CONTROL)):
            return {"ok": False, "detail": "No timer device."}
        entry = er.async_get(hass).async_get(satellite)
        manager = hass.data.get(TIMER_DATA)
        if (not entry or not entry.device_id or not manager or not manager.is_timer_device(entry.device_id)
                or not hass.states.get(satellite) or hass.states.get(satellite).state in ("unavailable", "unknown")):
            return {"ok": False, "detail": "Timer device unavailable."}
        return await timer_request(manager, entry.device_id, data, Context(user_id=user.id))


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
        for entity in targets:
            state = hass.states.get(entity)
            if (not state or state.domain != domain or state.state in ("unknown", "unavailable")
                    or not _allowed(hass, user, entity)):
                return invalid
            if field == "temperature" and not (state.attributes.get("min_temp", 100) <= value
                                               <= state.attributes.get("max_temp", 0)):
                return invalid
        await hass.services.async_call(domain, service, payload, blocking=True, context=Context(user_id=user.id))
        return {"ok": True, "detail": "Command sent. Read state before claiming verification."}
