"""Local structured tools for the living-room scripts and Music Assistant."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING

from aiohttp import web
from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.components import conversation, http
from homeassistant.components.homeassistant import exposed_entities
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import network

from . import playlists
from .const import DOMAIN
from .tool_http import _CONTROL, _loopback, _unique_object

if TYPE_CHECKING:
    from homeassistant.auth.models import User

_TV = "media_player.lg_webos_tv_oled65g2pua"
_AVR = "media_player.denon_avr_x1700h"
_PLAYERS = {"living room": "media_player.living_room_ma", "whole house": "media_player.whole_house"}
_INPUTS = ("Apple TV", "Steam Machine")
_CHECKS = 21  # One immediate read, then up to four seconds for device feedback.


def _parse(body: bytes) -> dict:
    data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object)
    if not isinstance(data, dict):
        raise ValueError
    keys = data.keys()
    match data.get("action"):
        case "status" if keys == {"action"}:
            return data
        case "tv" if keys == {"action", "source"} and data["source"] in (*_INPUTS, "Off"):
            return data
        case "volume" if keys == {"action", "audio", "direction", "room_only"}:
            if (data["audio"] in ("TV", "music") and data["direction"] in ("up", "down")
                    and isinstance(data["room_only"], bool)):
                return data
        case "playlist":
            expected = {"action", "name", "target"}
            if "owner" in data:
                if data["owner"] not in ("josh", "justin"):
                    raise ValueError
                expected.add("owner")
            name = data.get("name")
            if (keys == expected and isinstance(name, str) and name.strip()
                    and len(name) <= 180 and not _CONTROL.search(name)
                    and isinstance(data["target"], str) and data["target"] in _PLAYERS):
                return data
    raise ValueError


def _result(ok: bool, detail: str) -> dict:
    return {"ok": ok, "detail": detail[:500]}


def _allowed(hass, user, entity, policy=POLICY_CONTROL):
    return exposed_entities.async_should_expose(
        hass, conversation.DOMAIN, entity
    ) and user.permissions.check_entity(entity, policy)


def _can_read_tv(hass, user):
    return all(_allowed(hass, user, entity, POLICY_READ) for entity in (_TV, _AVR))


def _tv_status(hass, source=None, *, uncertain=False):
    """Report only known hardware states. A script can finish with no effect."""
    tv = hass.states.get(_TV)
    avr = hass.states.get(_AVR)
    power = tv.state if tv and tv.state in ("on", "off") else "unknown"
    receiver = avr.state if avr and avr.state in ("on", "off") else "unknown"
    detail = f"TV {power}, receiver {receiver}."
    hdmi = power == "on" and tv.attributes.get("app_id") == "com.webos.app.hdmi2"
    if power == "on":
        detail += " TV on HDMI 2." if hdmi else " HDMI 2 not confirmed."
    selected = avr.attributes.get("source") if receiver == "on" else None
    if selected in (*_INPUTS, "WiiM"):
        detail += f" Receiver input {selected}."
    if source is None:
        return _result(power != "unknown" and receiver != "unknown", detail)
    if source == "Off":
        confirmed = power == "off" and (receiver == "off" or selected == "WiiM")
    else:
        confirmed = hdmi and selected == source
    if source == "Steam Machine":
        detail += " Computer power is not controlled or verified."
    if uncertain:
        return _result(False, f"{detail} Outcome unknown. Do not retry.")
    if not confirmed:
        detail += " Requested state unconfirmed. Do not retry."
    return _result(confirmed, detail)


def _player_error(hass, user, player):
    if not _allowed(hass, user, player):
        return "I can't control that player."
    state = hass.states.get(player)
    if state is None or state.state in ("unknown", "unavailable"):
        return "That player is unavailable."
    return None


def _volume_targets(audio, room_only):
    # The queued script selects a playing device at execution time. Authorize
    # every possible destination, even if the playing device changes.
    if audio == "TV":
        return [_AVR]
    room = [_PLAYERS["living room"]]
    if room_only:
        return room
    return [_PLAYERS["whole house"], *room, "media_player.gnomon"]


def _read(hass, user, entity):
    if _allowed(hass, user, entity, POLICY_READ):
        state = hass.states.get(entity)
        if state and state.state not in ("unknown", "unavailable"):
            return state
    return None


def _volume_player(hass, user, data):
    # Mirror the queued script's priority. Don't guess if a higher-priority
    # player is hidden, or take credit for an unrelated player's change.
    for entity in _volume_targets(data["audio"], data["room_only"]):
        state = _read(hass, user, entity)
        if state is None:
            break
        if entity == _AVR:
            if state.state == "on" and state.attributes.get("source") != "WiiM":
                return entity, state.attributes.get("volume_level")
        elif state.state == "playing":
            return entity, state.attributes.get("volume_level")
    return None, None


def _playback(hass, user, data):
    state = _read(hass, user, _PLAYERS[data["target"]])
    if state:
        return state.state, state.attributes.get("media_content_id")
    return None


async def _verify_music(hass, user, data, before):
    # Only read state after dispatch. A completed HA script can be a no-op.
    volume = data["action"] == "volume"
    detail = ("Volume adjustment requested. Change unconfirmed." if volume else
              "Playlist requested. New playback unconfirmed.")
    for attempt in range(_CHECKS):
        if attempt:
            await asyncio.sleep(0.2)
        if volume:
            player, old = before
            current, new = _volume_player(hass, user, data)
            if (not player or player != current or
                    any(type(n) not in (float, int) or not 0 <= n <= 1 for n in (old, new))):
                break
            if (new > old and data["direction"] == "up") or (new < old and data["direction"] == "down"):
                return _result(True, f"Player volume changed from {old:.0%} to {new:.0%}.")
        else:
            now = _playback(hass, user, data)
            if not before or not now:
                break
            # The player reports tracks, not playlist identity. Don't claim the
            # playlist was verified or expose media titles from a shared room.
            if now[0] != "playing" or not now[1] or now[1] == before[1]:
                detail = "Playlist requested. New playback unconfirmed."
                continue
            if data["target"] == "whole house":
                return _result(True, "Whole house group is playing a new track. Individual rooms not verified.")
            avr = _read(hass, user, _AVR)
            if avr and avr.state == "on" and avr.attributes.get("source") == "WiiM":
                if avr.attributes.get("is_volume_muted") is True:
                    detail = "Player started a new track but the receiver is muted."
                    continue
                return _result(True, "Living room is playing a new track. Receiver on WiiM.")
            detail = "Player started a new track. Receiver on WiiM unconfirmed."
    return _result(False, detail + " Do not retry.")


async def _handle(hass: HomeAssistant, user: User, data: dict) -> dict:
    """Dispatch one validated action under the authenticated HA user's context."""
    action = data["action"]
    domain = "script"
    if action in ("status", "tv"):
        if not _can_read_tv(hass, user):
            return _result(False, "TV status is not accessible.")
        if action == "status":
            return _tv_status(hass)
        service = "living_room_tv"
        fields = {"source": data["source"]}
        targets = [_TV, _AVR]
        if data["source"] == "Apple TV":
            targets.append("media_player.living_room_apple_tv")
    elif action == "volume":
        service = "living_room_volume"
        fields = {key: data[key] for key in ("audio", "direction", "room_only")}
        targets = _volume_targets(data["audio"], data["room_only"])
    elif action == "playlist":
        player = _PLAYERS[data["target"]]
        if error := _player_error(hass, user, player):
            return _result(False, error)
        owner = data.get("owner")
        if owner is None and data["name"] == "Olive's Rainforest Music":
            service = "olive_rainforest"
            fields = {"room_only": data["target"] == "living room"}
        else:
            uri, error = await playlists.lookup(hass, owner, data["name"])
            if error:
                return _result(False, error)
            # Exposure or availability may change during the paginated lookup.
            if error := _player_error(hass, user, player):
                return _result(False, error)
            domain, service = "music_assistant", "play_media"
            fields = {
                "entity_id": player, "media_id": uri, "media_type": "playlist", "enqueue": "replace",
            }
        targets = []
    else:
        raise ValueError

    if domain == "script":
        targets.append(f"script.{service}")
    if not all(_allowed(hass, user, entity) for entity in targets):
        return _result(False, "I can't control that equipment.")
    if action == "volume":
        before = _volume_player(hass, user, data)
    elif action == "playlist":
        before = _playback(hass, user, data)
    try:
        await hass.services.async_call(
            domain, service, fields, blocking=True, context=Context(user_id=user.id)
        )
    except Exception:
        if action == "tv" and _can_read_tv(hass, user):
            return _tv_status(hass, data["source"], uncertain=True)
        raise
    if action == "tv":
        if not _can_read_tv(hass, user):
            return _result(False, "TV status is no longer accessible. Do not retry.")
        return _tv_status(hass, data["source"])
    return await _verify_music(hass, user, data, before)


class EntertainmentView(http.HomeAssistantView):
    """Accept authenticated direct loopback requests from Mentat only."""

    url = "/api/mentat/entertainment"
    name = "api:mentat:entertainment"
    requires_auth = True
    max_body_size = 4096

    async def post(self, request: web.Request) -> web.Response:
        hass = request.app[http.KEY_HASS]
        user = request.get(http.KEY_HASS_USER)
        if not user or not user.id or not _loopback(request) or network.is_cloud_connection(hass):
            raise web.HTTPForbidden
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType
        if (request.content_length or 0) > self.max_body_size:
            raise web.HTTPRequestEntityTooLarge(
                max_size=self.max_body_size, actual_size=request.content_length
            )
        try:
            data = _parse(await request.read())
        except (ValueError, RecursionError):
            raise web.HTTPBadRequest from None
        if not hass.config_entries.async_loaded_entries(DOMAIN):
            raise web.HTTPServiceUnavailable
        try:
            result = await _handle(hass, user, data)
        except Exception:
            # The effect may already have happened. Never retry or leak HA errors.
            result = _result(False, "Outcome unknown. Do not retry.")
        return self.json(result)
