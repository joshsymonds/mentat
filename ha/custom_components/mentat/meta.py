"""Turn meta for a Home Assistant conversation turn: identity plus device context.

No Home Assistant imports — the registries are injected as duck-typed lookups
(the same method names HA's registries expose), so ha/tests/test_meta.py runs
this offline with stdlib unittest against fakes.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol


class EntityEntry(Protocol):
    @property
    def device_id(self) -> str | None: ...

    @property
    def area_id(self) -> str | None: ...


class DeviceEntry(Protocol):
    @property
    def area_id(self) -> str | None: ...


class AreaEntry(Protocol):
    @property
    def name(self) -> str: ...


class EntityRegistry(Protocol):
    def async_get(self, entity_id: str) -> EntityEntry | None: ...


class DeviceRegistry(Protocol):
    def async_get(self, device_id: str) -> DeviceEntry | None: ...


class AreaRegistry(Protocol):
    def async_get_area(self, area_id: str) -> AreaEntry | None: ...


@dataclass(frozen=True)
class SatelliteContext:
    """Where the satellite sits: its device, its area id, and the area's name."""

    device_id: str | None
    area_id: str | None
    area_name: str | None


def resolve_satellite(
    satellite_id: str | None,
    input_device_id: str | None,
    entities: EntityRegistry,
    devices: DeviceRegistry,
    areas: AreaRegistry,
) -> SatelliteContext:
    """Resolve the satellite's device and area.

    The area is the satellite entity's own area, else its device's area, else
    the input device's area; the name comes from the area registry.
    """
    entry = entities.async_get(satellite_id) if satellite_id else None
    satellite_device_id = entry.device_id if entry else None
    area_id = (
        (entry.area_id if entry else None)
        or _device_area(devices, satellite_device_id)
        or _device_area(devices, input_device_id)
    )
    area = areas.async_get_area(area_id) if area_id else None
    return SatelliteContext(
        device_id=satellite_device_id,
        area_id=area_id,
        area_name=area.name if area else None,
    )


def build_turn_meta(
    base: Mapping[str, str],
    input_device_id: str | None,
    satellite_id: str | None,
    entities: EntityRegistry,
    devices: DeviceRegistry,
    areas: AreaRegistry,
) -> dict[str, str]:
    """Return a new meta dict: the base plus each device value that is present.

    Absent (None or empty) values are omitted rather than sent as blanks. The
    base is never mutated, so each turn starts from the constant afresh.
    """
    satellite = resolve_satellite(satellite_id, input_device_id, entities, devices, areas)
    meta = dict(base)
    for key, value in (
        ("device_id", input_device_id),
        ("satellite_id", satellite_id),
        ("area", satellite.area_name),
    ):
        if value:
            meta[key] = value
    return meta


def _device_area(devices: DeviceRegistry, device_id: str | None) -> str | None:
    if not device_id:
        return None
    device = devices.async_get(device_id)
    return device.area_id if device else None
