from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_COMPONENT = _ROOT / "custom_components" / "xiaomi_cloud_map_extractor"


def _ensure_pkg(name: str, path: Path) -> None:
    module = types.ModuleType(name)
    module.__path__ = [str(path)]
    module.__package__ = name
    sys.modules[name] = module


if "vacuum_map_parser_base" not in sys.modules:
    vacuum_base = types.ModuleType("vacuum_map_parser_base")
    vacuum_map_data = types.ModuleType("vacuum_map_parser_base.map_data")
    vacuum_map_data.OutputObject = object
    sys.modules["vacuum_map_parser_base"] = vacuum_base
    sys.modules["vacuum_map_parser_base.map_data"] = vacuum_map_data

_ensure_pkg("custom_components", _ROOT / "custom_components")
_ensure_pkg("custom_components.xiaomi_cloud_map_extractor", _COMPONENT)
_ensure_pkg("custom_components.xiaomi_cloud_map_extractor.connector", _COMPONENT / "connector")
_ensure_pkg(
    "custom_components.xiaomi_cloud_map_extractor.connector.utils",
    _COMPONENT / "connector" / "utils",
)
_ensure_pkg(
    "custom_components.xiaomi_cloud_map_extractor.connector.xiaomi_cloud",
    _COMPONENT / "connector" / "xiaomi_cloud",
)

from custom_components.xiaomi_cloud_map_extractor.connector.xiaomi_cloud.connector import (
    XiaomiCloudDeviceInfo,
    _device_spec_type,
    sample_spec_types,
)


def _device(**overrides: object) -> XiaomiCloudDeviceInfo:
    values = {
        "device_id": "did-should-not-be-logged",
        "name": "Living Room Secret",
        "model": "viomi.vacuum.v19",
        "token": "token-should-not-be-logged",
        "spec_type": "",
        "local_ip": "192.0.2.10",
        "mac": "aa:bb:cc:dd:ee:ff",
        "server": "de",
        "home_id": 1,
        "user_id": 2,
    }
    values.update(overrides)
    return XiaomiCloudDeviceInfo(**values)


class CloudVacuumDiscoveryTests(unittest.TestCase):
    def test_viomi_se_matches_when_spec_type_empty(self) -> None:
        device = _device(model="viomi.vacuum.v19", spec_type="")
        self.assertTrue(device.is_vacuum())

    def test_spec_type_urn_still_matches(self) -> None:
        device = _device(
            model="unknown.box.v1",
            spec_type="urn:miot-spec-v2:device:vacuum:0000A006:viomi-v19:1",
        )
        self.assertTrue(device.is_vacuum())

    def test_non_vacuum_is_dropped(self) -> None:
        device = _device(model="yeelink.light.lamp1", spec_type="urn:miot-spec-v2:device:light:0000A001:yeelink-lamp:1")
        self.assertFalse(device.is_vacuum())

    def test_sample_spec_types_omits_names_ids_and_tokens(self) -> None:
        devices = [
            _device(spec_type="urn:miot-spec-v2:device:vacuum:0000A006:viomi-v19:1"),
            _device(spec_type=""),
            _device(spec_type="urn:miot-spec-v2:device:vacuum:0000A006:viomi-v19:1"),
        ]
        samples = sample_spec_types(devices)
        joined = " ".join(samples)
        self.assertEqual(samples, ["urn:miot-spec-v2:device:vacuum:0000A006:viomi-v19:1", ""])
        self.assertNotIn("did-should-not-be-logged", joined)
        self.assertNotIn("Living Room Secret", joined)
        self.assertNotIn("token-should-not-be-logged", joined)

    def test_device_spec_type_falls_back_to_extra_and_joins_lists(self) -> None:
        self.assertEqual(_device_spec_type({"spec_type": "urn:vacuum"}), "urn:vacuum")
        self.assertEqual(_device_spec_type({"extra": {"spec_type": "urn:from-extra"}}), "urn:from-extra")
        self.assertEqual(_device_spec_type({"spec_type": ["urn:a", "urn:b"]}), "urn:a urn:b")
        self.assertEqual(_device_spec_type({}), "")
