"""Tests for the turn meta built from the ConversationInput device context.

HA's registries are faked with the same method names the real ones expose
(entity/device registry .async_get, area registry .async_get_area), so the
pure module is exercised exactly as conversation.py drives it.
"""

import sys
import unittest
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "custom_components" / "mentat"))

from meta import build_turn_meta, resolve_satellite

BASE = {"surface": "home-assistant", "user": "josh"}


@dataclass(frozen=True)
class FakeEntity:
    device_id: str | None = None
    area_id: str | None = None


@dataclass(frozen=True)
class FakeDevice:
    area_id: str | None = None


@dataclass(frozen=True)
class FakeArea:
    name: str


class FakeEntityRegistry:
    def __init__(self, entries):
        self._entries = entries

    def async_get(self, entity_id):
        return self._entries.get(entity_id)


class FakeDeviceRegistry:
    def __init__(self, devices):
        self._devices = devices

    def async_get(self, device_id):
        return self._devices.get(device_id)


class FakeAreaRegistry:
    def __init__(self, areas):
        self._areas = areas

    def async_get_area(self, area_id):
        return self._areas.get(area_id)


SATELLITE = "assist_satellite.kitchen"


def registries(entities=None, devices=None, areas=None):
    return (
        FakeEntityRegistry(entities or {}),
        FakeDeviceRegistry(devices or {}),
        FakeAreaRegistry(areas or {"kitchen": FakeArea("Kitchen"), "office": FakeArea("Office")}),
    )


class TurnMetaTest(unittest.TestCase):
    def test_meta_gains_device_satellite_and_area_when_supplied(self):
        entities, devices, areas = registries(
            entities={SATELLITE: FakeEntity(device_id="sat-dev", area_id="kitchen")},
        )
        meta = build_turn_meta(BASE, "input-dev", SATELLITE, entities, devices, areas)
        self.assertEqual(
            meta,
            {
                "surface": "home-assistant",
                "user": "josh",
                "device_id": "input-dev",
                "satellite_id": SATELLITE,
                "area": "Kitchen",
            },
        )

    def test_meta_omits_device_id_when_absent(self):
        entities, devices, areas = registries(
            entities={SATELLITE: FakeEntity(device_id="sat-dev", area_id="kitchen")},
        )
        meta = build_turn_meta(BASE, None, SATELLITE, entities, devices, areas)
        self.assertNotIn("device_id", meta)
        self.assertEqual(meta["satellite_id"], SATELLITE)
        self.assertEqual(meta["area"], "Kitchen")

    def test_meta_omits_satellite_id_when_absent(self):
        entities, devices, areas = registries(
            devices={"input-dev": FakeDevice(area_id="office")},
        )
        meta = build_turn_meta(BASE, "input-dev", None, entities, devices, areas)
        self.assertNotIn("satellite_id", meta)
        self.assertEqual(meta["device_id"], "input-dev")
        self.assertEqual(meta["area"], "Office")

    def test_meta_omits_area_when_no_area_resolves(self):
        entities, devices, areas = registries(
            entities={SATELLITE: FakeEntity(device_id="sat-dev")},
        )
        meta = build_turn_meta(BASE, None, SATELLITE, entities, devices, areas)
        self.assertNotIn("area", meta)
        self.assertEqual(meta["satellite_id"], SATELLITE)

    def test_meta_omits_area_when_area_registry_has_no_entry(self):
        entities, devices, areas = registries(
            entities={SATELLITE: FakeEntity(area_id="garage")},
        )
        meta = build_turn_meta(BASE, None, SATELLITE, entities, devices, areas)
        self.assertNotIn("area", meta)

    def test_meta_keeps_surface_and_user_with_no_device_context(self):
        entities, devices, areas = registries()
        meta = build_turn_meta(BASE, None, None, entities, devices, areas)
        self.assertEqual(meta, {"surface": "home-assistant", "user": "josh"})

    def test_meta_treats_empty_values_as_absent(self):
        entities, devices, areas = registries()
        meta = build_turn_meta(BASE, "", "", entities, devices, areas)
        self.assertEqual(meta, {"surface": "home-assistant", "user": "josh"})

    def test_meta_never_mutates_base_between_turns(self):
        base = dict(BASE)
        entities, devices, areas = registries(
            entities={SATELLITE: FakeEntity(device_id="sat-dev", area_id="kitchen")},
        )
        first = build_turn_meta(base, "input-dev", SATELLITE, entities, devices, areas)
        second = build_turn_meta(base, None, None, entities, devices, areas)
        self.assertEqual(base, BASE)
        self.assertIsNot(first, base)
        self.assertNotIn("device_id", second)
        self.assertNotIn("area", second)

    def test_meta_area_prefers_satellite_entity_over_its_device(self):
        entities, devices, areas = registries(
            entities={SATELLITE: FakeEntity(device_id="sat-dev", area_id="kitchen")},
            devices={"sat-dev": FakeDevice(area_id="office")},
        )
        self.assertEqual(
            resolve_satellite(SATELLITE, None, entities, devices, areas).area_id,
            "kitchen",
        )

    def test_meta_area_falls_back_to_satellite_device(self):
        entities, devices, areas = registries(
            entities={SATELLITE: FakeEntity(device_id="sat-dev")},
            devices={"sat-dev": FakeDevice(area_id="office")},
        )
        meta = build_turn_meta(BASE, None, SATELLITE, entities, devices, areas)
        self.assertEqual(meta["area"], "Office")

    def test_meta_area_falls_back_to_input_device(self):
        entities, devices, areas = registries(
            entities={SATELLITE: FakeEntity(device_id="sat-dev")},
            devices={"sat-dev": FakeDevice(), "input-dev": FakeDevice(area_id="kitchen")},
        )
        meta = build_turn_meta(BASE, "input-dev", SATELLITE, entities, devices, areas)
        self.assertEqual(meta["area"], "Kitchen")

    def test_meta_resolve_returns_satellite_device_and_area_id(self):
        entities, devices, areas = registries(
            entities={SATELLITE: FakeEntity(device_id="sat-dev", area_id="kitchen")},
        )
        context = resolve_satellite(SATELLITE, "input-dev", entities, devices, areas)
        self.assertEqual(context.device_id, "sat-dev")
        self.assertEqual(context.area_id, "kitchen")
        self.assertEqual(context.area_name, "Kitchen")


if __name__ == "__main__":
    unittest.main()
