"""One ordinary Assist turn's optional, local-only room observations.

The compact JSON has only lights_on and lights_known (together, integer
0 <= on <= known <= 64, known > 0) and/or media_playing (boolean). Counts
refer to fresh, exposed light entities, never an inventory of the room.
Absence means no observation. No names, identifiers or state text cross over.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

from homeassistant.components import conversation, homeassistant as ha
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .followup import PLAYING_STATES
from .meta import SatelliteContext

MAX_AGE = timedelta(minutes=5)
MAX_DEVICES = 64
MAX_ENTRIES = 512
MAX_OBSERVATIONS = 64


def _fresh(state: State, entity_id: str, now: datetime) -> bool:
    if state.entity_id != entity_id:
        return False
    # last_reported advances even on unchanged readings. Reject future,
    # restored, assumed and aggregate states (potentially spanning rooms).
    reported = state.last_reported
    return (
        isinstance(reported, datetime)
        and reported.tzinfo is not None
        and timedelta(0) <= now - reported <= MAX_AGE
        and not state.attributes.get("restored")
        and not state.attributes.get("assumed_state")
        and "entity_id" not in state.attributes
        and not state.attributes.get("is_hue_group")
        and not state.attributes.get("group_members")
    )


def room_state(
    hass: HomeAssistant,
    satellite: SatelliteContext,
    satellite_id: str | None,
    input_device_id: str | None,
    entities: er.EntityRegistry,
    devices: dr.DeviceRegistry,
    now: datetime,
) -> str | None:
    """Read a bounded snapshot synchronously. The caller discards it on error."""
    area = satellite.area_id
    # Legacy area metadata can also come from the input device alone.
    # Only a registered satellite corroborated by that device qualifies here.
    if (
        not area
        or not satellite.area_name
        or not satellite_id
        or not satellite_id.startswith("assist_satellite.")
        or not input_device_id
        or input_device_id != satellite.device_id
    ):
        return None
    source = entities.async_get(satellite_id)
    device = devices.async_get(input_device_id)
    if (
        source is None
        or source.entity_id != satellite_id
        or source.device_id != input_device_id
        or source.disabled_by is not None
        or source.hidden_by is not None
        or device is None
        or device.id != input_device_id
        or device.disabled_by is not None
        or (source.area_id or device.area_id) != area
        or device.area_id not in (None, area)
    ):
        return None

    # Only device-backed entities in the room index. Don't expand groups,
    # follow overrides into other rooms or count the satellite's own outputs.
    # Drop oversized snapshots instead of sending an order-dependent prefix.
    entries_left = MAX_ENTRIES
    observations_left = MAX_OBSERVATIONS
    lights_on = lights_known = 0
    playing: bool | None = None
    for index, member in enumerate(dr.async_entries_for_area(devices, area)):
        if index >= MAX_DEVICES:
            return None
        if (
            member.area_id != area
            or member.id == input_device_id
            or member.disabled_by is not None
        ):
            continue
        for entry in er.async_entries_for_device(entities, member.id):
            if entries_left == 0:
                return None
            entries_left -= 1
            key = entry.entity_id
            if (
                not key.startswith(("light.", "media_player."))
                or entry.device_id != member.id
                or entry.area_id not in (None, area)
                or entry.disabled_by is not None
                or entry.hidden_by is not None
                or entry.entity_category is not None
                or entry.platform in ("group", "template", "universal", "switch_as_x")
                or ha.async_should_expose(hass, conversation.DOMAIN, key) is not True
            ):
                continue
            if observations_left == 0:
                return None
            observations_left -= 1
            state = hass.states.get(key)
            if state is None or not _fresh(state, key, now):
                continue
            if key.startswith("light."):
                if state.state in ("on", "off"):
                    lights_known += 1
                    if state.state == "on":
                        lights_on += 1
            elif state.state in PLAYING_STATES:
                playing = True
            elif playing is None and state.state in ("idle", "paused", "standby", "off"):
                playing = False

    facts: dict[str, int | bool] = {}
    if lights_known:
        facts.update(lights_on=lights_on, lights_known=lights_known)
    if playing is not None:
        facts["media_playing"] = playing
    return json.dumps(facts, separators=(",", ":")) if facts else None
