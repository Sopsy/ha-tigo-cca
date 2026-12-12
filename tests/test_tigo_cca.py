"""Unit tests for the local HTTP Tigo CCA Home Assistant custom integration."""

from __future__ import annotations

import ast
import asyncio
import json
import pathlib
import sys
import types
import unittest
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

try:
    import aiohttp
except ImportError:
    aiohttp = types.ModuleType("aiohttp")
    aiohttp.ClientConnectionError = type("ClientConnectionError", (Exception,), {})
    aiohttp.ClientSSLError = type("ClientSSLError", (aiohttp.ClientConnectionError,), {})
    aiohttp.ServerFingerprintMismatch = type("ServerFingerprintMismatch", (aiohttp.ClientConnectionError,), {})
    sys.modules["aiohttp"] = aiohttp

try:
    import voluptuous as _vol
except ImportError:
    _vol = types.ModuleType("voluptuous")

    class _VolInvalid(Exception):
        pass

    class _VolMultipleInvalid(_VolInvalid):
        pass

    _UNDEFINED = object()

    class _Marker:
        def __init__(self, schema: str, default: object = _UNDEFINED) -> None:
            self.schema = schema
            self.default = default

    class _Required(_Marker):
        pass

    class _Optional(_Marker):
        pass

    class _Schema:
        def __init__(self, schema: dict) -> None:
            self.schema = schema

        def __call__(self, data: dict) -> dict:
            if not isinstance(data, dict):
                raise _VolMultipleInvalid("expected a dictionary")
            allowed = {
                (k.schema if isinstance(k, _Marker) else k): (k, v)
                for k, v in self.schema.items()
            }
            unknown = set(data) - set(allowed)
            if unknown:
                raise _VolMultipleInvalid(
                    f"extra keys not allowed @ data[{sorted(unknown)!r}]"
                )
            out: dict = {}
            for key_name, (marker, validator) in allowed.items():
                if key_name in data:
                    val = data[key_name]
                elif isinstance(marker, _Marker) and marker.default is not _UNDEFINED:
                    val = marker.default
                elif isinstance(marker, _Required):
                    raise _VolMultipleInvalid(f"required key not provided: {key_name}")
                else:
                    continue
                if validator is str:
                    if not isinstance(val, str):
                        raise _VolMultipleInvalid(f"expected str for {key_name}")
                elif validator is bool:
                    if not isinstance(val, bool):
                        raise _VolMultipleInvalid(f"expected bool for {key_name}")
                elif callable(validator):
                    try:
                        val = validator(val)
                    except _VolInvalid as err:
                        raise _VolMultipleInvalid(str(err)) from err
                out[key_name] = val
            return out

    _vol.Invalid = _VolInvalid
    _vol.MultipleInvalid = _VolMultipleInvalid
    _vol.Required = _Required
    _vol.Optional = _Optional
    _vol.Schema = _Schema
    sys.modules["voluptuous"] = _vol

# Provide lightweight stubs for homeassistant/bleak when running outside HA core
for mod_name in (
    "homeassistant",
    "homeassistant.const",
    "homeassistant.core",
    "homeassistant.exceptions",
    "homeassistant.config_entries",
    "homeassistant.components",
    "homeassistant.components.bluetooth",
    "homeassistant.components.bluetooth.match",
    "homeassistant.components.diagnostics",
    "homeassistant.components.repairs",
    "homeassistant.components.sensor",
    "homeassistant.components.binary_sensor",
    "homeassistant.components.button",
    "homeassistant.components.number",
    "homeassistant.components.switch",
    "homeassistant.helpers",
    "homeassistant.helpers.aiohttp_client",
    "homeassistant.helpers.device_registry",
    "homeassistant.helpers.entity",
    "homeassistant.helpers.entity_platform",
    "homeassistant.helpers.issue_registry",
    "homeassistant.helpers.selector",
    "homeassistant.helpers.update_coordinator",
    "bleak",
    "bleak.backends",
    "bleak.backends.device",
    "bleak_retry_connector",
):
    if mod_name not in sys.modules:
        sys.modules[mod_name] = MagicMock()

sys.modules["homeassistant.components"].bluetooth = sys.modules[
    "homeassistant.components.bluetooth"
]


class _FakeEntityCategory:
    CONFIG = "config"
    DIAGNOSTIC = "diagnostic"


@dataclass(frozen=True, kw_only=True)
class _FakeEntityDescription:
    key: str
    translation_key: str | None = None
    icon: str | None = None
    device_class: object | None = None
    entity_category: str | None = None
    entity_registry_enabled_default: bool = True


@dataclass(frozen=True, kw_only=True)
class _FakeSensorEntityDescription(_FakeEntityDescription):
    native_unit_of_measurement: str | None = None
    state_class: object | None = None
    suggested_display_precision: int | None = None


@dataclass(frozen=True, kw_only=True)
class _FakeNumberEntityDescription(_FakeEntityDescription):
    native_unit_of_measurement: str | None = None
    native_min_value: float | None = None
    native_max_value: float | None = None
    native_step: float | None = None
    mode: object | None = None


class _FakeCoordinatorEntity:
    def __init__(self, coordinator=None, context=None) -> None:
        self.coordinator = coordinator
        self.coordinator_context = context

    @property
    def available(self) -> bool:
        return getattr(self.coordinator, "last_update_success", True)

    async def async_added_to_hass(self) -> None:
        self.remove_listener = self.coordinator.async_add_listener(
            lambda: None, self.coordinator_context
        )

    def __class_getitem__(cls, item):
        return cls


class _FakeRestoreSensor:
    async def async_get_last_sensor_data(self):
        return None


class _FakeDataUpdateCoordinator:
    def __init__(self, hass=None, logger=None, **kwargs) -> None:
        self.hass = hass
        self.config_entry = kwargs.get("config_entry")
        self.update_interval = kwargs.get("update_interval")
        self.always_update = kwargs.get("always_update", True)
        self.data = None
        self.last_update_success = True
        self._test_listeners = {}

    def async_add_listener(self, listener, context=None):
        self._test_listeners[listener] = context
        return lambda: self._test_listeners.pop(listener)

    def async_contexts(self):
        return set(self._test_listeners.values()) - {None}

    def __class_getitem__(cls, item):
        return cls


class _FakeHomeAssistantError(Exception):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args)
        self.kwargs = kwargs


class _FakeConfigFlow:
    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__()

    def __init__(self) -> None:
        self.hass = MagicMock()
        self.context: dict = {}
        self.unique_id: str | None = None

    def _async_current_ids(self) -> set[str]:
        return set()

    def _async_current_entries(self) -> list:
        return []

    async def async_set_unique_id(
        self, unique_id: str | None = None, *, raise_on_progress: bool = True
    ) -> None:
        self.unique_id = unique_id

    def _abort_if_unique_id_configured(self, updates: dict | None = None) -> None:
        return None

    def async_show_form(
        self,
        *,
        step_id: str,
        data_schema=None,
        errors=None,
        description_placeholders=None,
    ):
        return {
            "type": "form",
            "step_id": step_id,
            "data_schema": data_schema,
            "errors": errors or {},
            "description_placeholders": description_placeholders or {},
        }

    def async_create_entry(self, *, title: str, data: dict):
        return {"type": "create_entry", "title": title, "data": data}

    def async_abort(self, *, reason: str):
        return {"type": "abort", "reason": reason}

    def async_update_reload_and_abort(self, entry, *, data_updates: dict):
        return {
            "type": "abort",
            "reason": "reconfigure_successful",
            "data_updates": data_updates,
        }


class _FakeRepairsFlow(_FakeConfigFlow):
    def async_create_entry(self, *, data, description=None):
        return {"type": "create_entry", "description": description}

    def async_abort(self, *, reason):
        return {"type": "abort", "reason": reason}


sys.modules["homeassistant.components.repairs"].RepairsFlow = _FakeRepairsFlow


ha_const = types.ModuleType("homeassistant.const")
ha_const.Platform = MagicMock()
ha_const.PERCENTAGE = "%"
ha_const.EntityCategory = _FakeEntityCategory
ha_const.UnitOfElectricCurrent = MagicMock(AMPERE="A")
ha_const.UnitOfElectricPotential = MagicMock(VOLT="V")
ha_const.UnitOfEnergy = MagicMock(KILO_WATT_HOUR="kWh")
ha_const.UnitOfPower = MagicMock(WATT="W")
ha_const.UnitOfTemperature = MagicMock(CELSIUS="°C")
ha_const.UnitOfTime = MagicMock(SECONDS="s")
sys.modules["homeassistant.const"] = ha_const

_UNSET = object()


@dataclass(kw_only=True)
class _FakeDeviceInfo:
    identifiers: set[tuple[str, str]] | object = _UNSET
    connections: set[tuple[str, str]] | object = _UNSET
    name: str | None | object = _UNSET
    manufacturer: str | None | object = _UNSET
    model: str | None | object = _UNSET
    sw_version: str | None | object = _UNSET
    hw_version: str | None | object = _UNSET
    serial_number: str | None | object = _UNSET
    via_device_id: str | None | object = _UNSET

    def as_dict(self) -> dict:
        return {
            k: v
            for k, v in self.__dict__.items()
            if v is not _UNSET
        }


sys.modules["homeassistant.core"].callback = lambda fn: fn
sys.modules["homeassistant.exceptions"].HomeAssistantError = _FakeHomeAssistantError
sys.modules["homeassistant.config_entries"].ConfigFlow = _FakeConfigFlow
sys.modules["homeassistant.helpers.device_registry"].DeviceInfo = _FakeDeviceInfo
sys.modules[
    "homeassistant.helpers.device_registry"
].async_get_device_id_by_identifier = lambda _hass, identifier, *, config_entry_id: (
    f"dev_id_{config_entry_id}_{identifier[1]}"
)
@dataclass(frozen=True, kw_only=True)
class _FakeSelectSelectorConfig:
    options: list[str]
    mode: str | None = None
    translation_key: str | None = None


class _FakeSelectSelectorMode:
    DROPDOWN = "dropdown"


class _FakeSelectSelector:
    def __init__(self, config: _FakeSelectSelectorConfig) -> None:
        self.config = config

    def __call__(self, value: object) -> str:
        if not isinstance(value, str) or value not in self.config.options:
            raise _vol.Invalid(f"Value {value!r} is not a valid option")
        return value


@dataclass(frozen=True, kw_only=True)
class _FakeTextSelectorConfig:
    type: str | None = None


class _FakeTextSelectorType:
    PASSWORD = "password"


class _FakeTextSelector:
    def __init__(self, config: _FakeTextSelectorConfig | None = None) -> None:
        self.config = config

    def __call__(self, value: object) -> str:
        if not isinstance(value, str):
            raise _vol.Invalid("Expected text string")
        return value


ha_selector = sys.modules["homeassistant.helpers.selector"]
ha_selector.SelectSelector = _FakeSelectSelector
ha_selector.SelectSelectorConfig = _FakeSelectSelectorConfig
ha_selector.SelectSelectorMode = _FakeSelectSelectorMode
ha_selector.TextSelector = _FakeTextSelector
ha_selector.TextSelectorConfig = _FakeTextSelectorConfig
ha_selector.TextSelectorType = _FakeTextSelectorType

sys.modules["homeassistant.helpers.entity"].EntityDescription = _FakeEntityDescription
sys.modules[
    "homeassistant.helpers.update_coordinator"
].CoordinatorEntity = _FakeCoordinatorEntity
sys.modules[
    "homeassistant.helpers.update_coordinator"
].DataUpdateCoordinator = _FakeDataUpdateCoordinator
sys.modules[
    "homeassistant.helpers.update_coordinator"
].UpdateFailed = _FakeHomeAssistantError
sys.modules[
    "homeassistant.components.sensor"
].SensorEntityDescription = _FakeSensorEntityDescription
sys.modules["homeassistant.components.sensor"].SensorEntity = object
sys.modules["homeassistant.components.sensor"].RestoreSensor = _FakeRestoreSensor
sys.modules[
    "homeassistant.components.binary_sensor"
].BinarySensorEntityDescription = _FakeEntityDescription
sys.modules["homeassistant.components.binary_sensor"].BinarySensorEntity = object
sys.modules[
    "homeassistant.components.button"
].ButtonEntityDescription = _FakeEntityDescription
sys.modules["homeassistant.components.button"].ButtonEntity = object
sys.modules[
    "homeassistant.components.switch"
].SwitchEntityDescription = _FakeEntityDescription
sys.modules["homeassistant.components.switch"].SwitchEntity = object
sys.modules[
    "homeassistant.components.number"
].NumberEntityDescription = _FakeNumberEntityDescription
sys.modules["homeassistant.components.number"].NumberEntity = object
sys.modules["homeassistant.components.number"].NumberDeviceClass = MagicMock(
    VOLTAGE="voltage"
)
sys.modules["homeassistant.components.number"].NumberMode = MagicMock(BOX="box")


def _fake_redact(data, to_redact):
    if isinstance(data, dict):
        return {
            k: (
                (None if v is None else "**REDACTED**")
                if k in to_redact
                else _fake_redact(v, to_redact)
            )
            for k, v in data.items()
        }
    if isinstance(data, list):
        return [_fake_redact(v, to_redact) for v in data]
    return data


sys.modules["homeassistant.components.diagnostics"].async_redact_data = _fake_redact


def _make_default_ble_mock(*_args, **_kwargs):
    m = MagicMock()
    m.start_notify = AsyncMock()
    m.stop_notify = AsyncMock()
    m.write_gatt_char = AsyncMock()
    m.disconnect = AsyncMock()
    return m


sys.modules["bleak"].BleakClient = MagicMock
sys.modules["bleak.backends.device"].BLEDevice = MagicMock
sys.modules["bleak_retry_connector"].establish_connection = AsyncMock(
    side_effect=_make_default_ble_mock
)

from custom_components.tigo_cca import (
    async_remove_config_entry_device,
    binary_sensor,
    button,
    config_flow,
    diagnostics,
    number,
    sensor,
    switch,
)
from custom_components.tigo_cca import (
    coordinator as coordinator_mod,
)
from custom_components.tigo_cca.api import (
    CcaWebClient,
    TigoCcaClient,
    TigoConnectionError,
    TigoError,
    build_ble_packet,
    compute_sid,
    normalize_ble_address,
)
from custom_components.tigo_cca.const import (
    CONF_ADDRESS,
    CONF_CLEAR_POWERSETS_PASSWORD,
    CONF_DIAG_INTERVAL,
    CONF_DISABLE_CLOUD,
    CONF_INSTALLER_ACCESS,
    CONF_POWERSETS_PASSWORD,
    CONF_SERIAL,
    CONF_SSH_MANAGEMENT,
    CONF_WEB_ORIGIN,
    CONF_WEB_PASSWORD,
    CONF_WEB_USERNAME,
    DEFAULT_CLOUD_HOST,
    DISABLED_CLOUD_HOST,
    DOMAIN,
    Report,
)
from custom_components.tigo_cca.models import (
    CcaSystemData,
    TapGatewayData,
    Ts4ModuleData,
    age_to_utc_timestamp,
    detect_cca_model,
    parse_cal_string,
    parse_traceroute_hops,
)


class TestTigoCcaIntegration(unittest.IsolatedAsyncioTestCase):
    """Test suite for Tigo CCA models, HTTP/BLE clients, entities, and Marketplace rules."""

    def test_all_files_parse_cleanly(self) -> None:
        """Verify all Python, JSON, py.typed, LICENSE, and CI workflow files."""
        base = pathlib.Path("custom_components/tigo_cca")
        self.assertTrue(base.exists())
        self.assertFalse(pathlib.Path("custom_components/tigo_ts4").exists())
        self.assertFalse((base / "strings.json").exists())
        self.assertTrue(pathlib.Path("LICENSE").is_file())
        self.assertTrue(pathlib.Path(".github/workflows/validate.yaml").is_file())

        py_files = list(base.rglob("*.py"))
        json_files = list(base.rglob("*.json"))
        self.assertGreaterEqual(len(py_files), 10)
        self.assertEqual(len(json_files), 3)
        self.assertTrue((base / "py.typed").exists())
        brand_dir = base / "brand"
        for fname, expected_dim in (
            ("icon.png", (256, 256)),
            ("icon@2x.png", (512, 512)),
        ):
            img_path = brand_dir / fname
            self.assertTrue(img_path.is_file(), f"Missing brand asset {img_path}")
            raw = img_path.read_bytes()
            self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))
            w = int.from_bytes(raw[16:20], "big")
            h = int.from_bytes(raw[20:24], "big")
            self.assertEqual((w, h), expected_dim)
        for py_file in py_files:
            ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for jf in json_files:
            json.loads(jf.read_text(encoding="utf-8"))

        hacs_manifest_path = pathlib.Path("hacs.json")
        self.assertTrue(hacs_manifest_path.exists())
        hacs_manifest = json.loads(hacs_manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(hacs_manifest["name"], "Tigo CCA")
        self.assertFalse(hacs_manifest.get("content_in_root", False))

        manifest = json.loads((base / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["domain"], "tigo_cca")
        self.assertEqual(manifest["name"], "Tigo CCA")
        self.assertNotIn("quality_scale", manifest)
        self.assertEqual(manifest["categories"], ["energy.solar_batteries"])
        self.assertEqual(manifest["connectivity"], ["network", "bluetooth"])
        self.assertEqual(manifest["codeowners"], ["@Sopsy"])
        self.assertEqual(manifest["requirements"], [])
        self.assertIn("issue_tracker", manifest)
        self.assertIn("bluetooth", manifest["after_dependencies"])
        self.assertNotIn("bluetooth", manifest.get("dependencies", []))
        bt_matchers = manifest["bluetooth"]
        self.assertEqual(len(bt_matchers), 3)
        self.assertTrue(all(m.get("connectable") is True for m in bt_matchers))
        self.assertTrue(
            any(
                m.get("manufacturer_id") == 17001
                and m.get("manufacturer_data_start") == [84, 105, 103, 111]
                for m in bt_matchers
            )
        )
        self.assertTrue(any(m.get("local_name") == "04C05B*" for m in bt_matchers))
        self.assertTrue(
            any(
                m.get("service_uuid") == "d3dadcba-e4fa-4016-ba33-8bcc671999a7"
                for m in bt_matchers
            )
        )

    def test_icons_translations_categories_and_enabled_defaults(self) -> None:
        """Verify every entity relies on icons.json (no hardcoded icon) and matches translations/en.json 1-to-1."""
        base = pathlib.Path("custom_components/tigo_cca")
        icons_data = json.loads((base / "icons.json").read_text(encoding="utf-8"))[
            "entity"
        ]
        full_en = json.loads(
            (base / "translations/en.json").read_text(encoding="utf-8")
        )
        en_data = full_en["entity"]
        self.assertIn("http_unavailable", full_en["issues"])
        self.assertIn("diag_interval", full_en["selector"])

        self.assertEqual(sensor.PARALLEL_UPDATES, 0)
        self.assertEqual(binary_sensor.PARALLEL_UPDATES, 0)
        self.assertEqual(button.PARALLEL_UPDATES, 1)
        self.assertEqual(switch.PARALLEL_UPDATES, 1)
        self.assertEqual(number.PARALLEL_UPDATES, 1)

        platform_groups = [
            ("sensor", sensor.CCA_SENSORS + sensor.TAP_SENSORS + sensor.TS4_SENSORS),
            ("binary_sensor", binary_sensor.CCA_BINARY_SENSORS),
            ("button", button.CCA_BUTTONS),
            ("switch", switch.CCA_SWITCHES),
            ("number", number.CCA_NUMBERS),
        ]

        for platform_name, descriptions in platform_groups:
            expected_keys = {desc.translation_key for desc in descriptions}
            self.assertEqual(set(icons_data[platform_name]), expected_keys)
            self.assertEqual(set(en_data[platform_name]), expected_keys)
            for desc in descriptions:
                self.assertEqual(desc.translation_key, desc.key)
                self.assertIsNone(
                    desc.icon,
                    f"Hardcoded icon on {platform_name}.{desc.key} overrides icons.json",
                )
                icon_entry = icons_data[platform_name][desc.translation_key]
                self.assertTrue(icon_entry["default"].startswith("mdi:"))
                if platform_name in {"binary_sensor", "switch"}:
                    self.assertIn("state", icon_entry)
                    self.assertTrue(icon_entry["state"]["on"].startswith("mdi:"))
                    self.assertTrue(icon_entry["state"]["off"].startswith("mdi:"))

        cca_by_key = {d.key: d for d in sensor.CCA_SENSORS}
        self.assertNotIn("ble_rssi", cca_by_key)
        for ts_key in ("last_discovery_update", "last_web_report_update"):
            self.assertEqual(
                cca_by_key[ts_key].device_class,
                sensor.SensorDeviceClass.TIMESTAMP,
            )
            self.assertIsNone(cca_by_key[ts_key].state_class)
            self.assertIsNone(cca_by_key[ts_key].native_unit_of_measurement)
            self.assertFalse(cca_by_key[ts_key].entity_registry_enabled_default)

        ts4_by_key = {d.key: d for d in sensor.TS4_SENSORS}
        self.assertIn("energy_kwh", ts4_by_key)
        self.assertIn("ts4_recovered_energy_kwh", ts4_by_key)
        self.assertIn("traceroute", ts4_by_key)
        self.assertFalse(ts4_by_key["traceroute"].entity_registry_enabled_default)
        self.assertEqual(ts4_by_key["serial_number"].entity_category, "diagnostic")
        self.assertEqual(ts4_by_key["pin"].entity_category, "diagnostic")
        self.assertFalse(ts4_by_key["pin"].entity_registry_enabled_default)
        self.assertEqual(ts4_by_key["rssi"].entity_category, "diagnostic")
        self.assertFalse(ts4_by_key["rssi"].entity_registry_enabled_default)
        self.assertEqual(ts4_by_key["impedance"].entity_category, "diagnostic")
        self.assertFalse(ts4_by_key["impedance"].entity_registry_enabled_default)
        self.assertEqual(
            {d.key for d in sensor.CCA_SENSORS if d.entity_registry_enabled_default},
            {"total_pout", "total_energy_kwh"},
        )
        self.assertEqual(
            {d.key for d in sensor.TAP_SENSORS if d.entity_registry_enabled_default},
            {"connected_modules", "total_power"},
        )
        self.assertEqual(
            {d.key for d in sensor.TS4_SENSORS if d.entity_registry_enabled_default},
            {"energy_kwh", "pout"},
        )

        btn_by_key = {d.key: d for d in button.CCA_BUTTONS}
        self.assertEqual(btn_by_key["reboot_cca"].entity_category, "config")
        self.assertEqual(btn_by_key["test_gateways"].entity_category, "diagnostic")
        self.assertFalse(
            btn_by_key["enable_data_logging"].entity_registry_enabled_default
        )

    def test_cca_vs_cca2_hardware_detection_and_timestamp_stabilization(self) -> None:
        """Verify CCA vs CCA2 serial classification and jitter-free UTC timestamp conversion."""
        self.assertEqual(
            detect_cca_model("04C05B8078F5"), "Cloud Connect Advanced (CCA)"
        )
        self.assertEqual(
            detect_cca_model("04C05B9053F8"), "Cloud Connect Advanced (CCA)"
        )
        self.assertEqual(
            detect_cca_model("04C05B9053F9"), "Cloud Connect Advanced (CCA2)"
        )

        ref = datetime(2026, 12, 13, 12, 1, 0, 500_000, tzinfo=UTC)
        ts1 = age_to_utc_timestamp(10, now=ref)
        self.assertEqual(ts1, datetime(2026, 12, 13, 12, 0, 50, tzinfo=UTC))
        # 60.8s later, same snapshot reported as 70s old -> stabilized to exact ts1
        ts_same = age_to_utc_timestamp(70, ts1, now=ref + timedelta(seconds=60.8))
        self.assertEqual(ts_same, ts1)
        # New snapshot 10s old 60s later -> advances cleanly
        ts_new = age_to_utc_timestamp(10, ts1, now=ref + timedelta(seconds=60))
        self.assertEqual(ts_new, datetime(2026, 12, 13, 12, 1, 50, tzinfo=UTC))
        self.assertIsNone(age_to_utc_timestamp(None, ts1, now=ref))
        self.assertIsNone(age_to_utc_timestamp(-1, ts1, now=ref))

    def test_derived_sensors_math_and_bypass_noise(self) -> None:
        """Verify derived metrics, bypass noise floor, and split-gateway mismatch."""
        self.assertIsNone(TapGatewayData(mac="04C05B300000C153").total_power)

        # Module without Vout
        mod_partial = Ts4ModuleData(
            mac="04C05B4000000001",
            label="000001",
            vin=38.0,
            iin=8.0,
            pin=304.0,
            rssi=195,
        )
        self.assertEqual(mod_partial.ts4_power_consumption, 3.8)
        self.assertEqual(mod_partial.pout, 300.2)
        self.assertIsNone(mod_partial.iout)
        self.assertEqual(mod_partial.efficiency, 98.75)
        self.assertEqual(mod_partial.impedance, 4.75)
        self.assertIsNone(mod_partial.recovered_power)

        mod_estimated_pin = Ts4ModuleData(
            mac="04C05B4000000007",
            label="A3",
            vin=40.0,
            vout=35.0,
            iin=10.0,
            pin=None,
        )
        self.assertEqual(
            mod_estimated_pin.efficiency,
            round((mod_estimated_pin.pout / 400.0) * 100.0, 2),
        )

        # Buck optimization module
        mod_buck = Ts4ModuleData(
            mac="04C05B4000000002",
            label="A1",
            vin=40.0,
            vout=32.0,
            iin=10.0,
            pin=400.0,
            pwm=200,
            temp=45.0,
            rssi=190,
        )
        self.assertEqual(mod_buck.buck_ratio, 20.0)
        self.assertEqual(mod_buck.ts4_power_consumption, 6.55)
        self.assertEqual(mod_buck.pout, 393.45)
        self.assertEqual(mod_buck.iout, 12.3)
        self.assertEqual(mod_buck.recovered_power, 73.45)

        # Bypass quantization noise check (PWM = 255)
        mod_bypass = Ts4ModuleData(
            mac="04C05B4000000003",
            label="A2",
            gateway_mac="04C05B300000C153",
            vin=40.3,
            vout=40.0,
            iin=10.0,
            pin=403.0,
            pwm=255,
        )
        self.assertEqual(mod_bypass.buck_ratio, 0.0)
        self.assertEqual(mod_bypass.recovered_power, 0.0)

        east2 = Ts4ModuleData(
            mac="04C05B4000000004",
            label="E2",
            gateway_mac="04C05B300000C153",
            pin=403.0,
        )
        west1 = Ts4ModuleData(
            mac="04C05B4000000005",
            label="W1",
            gateway_mac="04C05B300000C154",
            mppt="1",
            string_id="shared",
            pin=150.0,
        )
        west2 = Ts4ModuleData(
            mac="04C05B4000000006",
            label="W2",
            gateway_mac="04C05B300000C154",
            mppt="1",
            string_id="shared",
            pin=150.0,
        )
        same_string_other_gateway = Ts4ModuleData(
            mac="04C05B4000000008",
            label="W3",
            gateway_mac="04C05B300000C155",
            mppt="1",
            string_id="shared",
            pin=100.0,
        )
        east2.mppt = "1"
        east2.string_id = "shared"
        west1.mppt = "1"
        west1.string_id = "shared"
        cca = CcaSystemData(
            serial="04C05B9053F9",
            modules={
                east2.mac: east2,
                west1.mac: west1,
                west2.mac: west2,
                same_string_other_gateway.mac: same_string_other_gateway,
            },
        )
        self.assertEqual(cca.array_mismatch_pct, 0.0)
        self.assertIsNone(cca.avg_rssi)
        east2.rssi = -60
        west1.rssi = -80
        cca.invalidate_aggregates()
        self.assertEqual(cca.avg_rssi, -70.0)
        self.assertEqual(cca.min_rssi, -80)

    def test_sid_ble_packet_and_address_normalization(self) -> None:
        """Verify DEVICE_INFO uts -> sid SHA-512 derivation, BLE packet encoding, and MAC validation."""
        self.assertEqual(
            compute_sid(100000),
            "3055b94124cd033676e40bbbacd74d218ba298df5c4b334f21577535dc8b104d"
            "fb159b6969118ab21d28c9e295b3b7dd647494a7e3923ed2e2044a85b788f779",
        )
        self.assertEqual(len(compute_sid(100000)), 128)
        pkt = build_ble_packet(5, {"cmd": "DISCOVERY_STATUS", "gwt": "1"})
        self.assertEqual(pkt, b"\x05cmd=DISCOVERY_STATUS gwt=1\x00")

        self.assertEqual(
            normalize_ble_address("04-c0-5b-80-78-f6"), "04:C0:5B:80:78:F6"
        )
        self.assertEqual(normalize_ble_address("04c05b8078f6"), "04:C0:5B:80:78:F6")
        self.assertIsNone(normalize_ble_address("not-a-mac"))
        self.assertIsNone(normalize_ble_address(""))

    async def test_ble_session_reuse_and_chunk_sequence_ordering(self) -> None:
        """Verify BLE session reuses one connection and reassembles out-of-order ChunkSeq."""
        fake_ble_client = MagicMock()
        notify_cb_holder: list = []

        async def _start_notify(uuid, cb):
            notify_cb_holder.append(cb)

        async def _write_char(uuid, data: bytes, response: bool = True):
            req_id = data[0]
            cb = notify_cb_holder[0]
            if b"DEVICE_INFO" in data:
                # Simulate real btserver 20-byte ATT notifications (3B header [req_id, seq_hi, seq_lo] + 17B slice)
                full_payload = (
                    b'{ "code": 0, "serial": "04C05B901C63", "software": "4.0.1-nd-1", '
                    b'"uts": 42, "sysconfig_ts": 1764152185, "sysid": 190983, "status": [ '
                    b'{ "id": 1, "name": "Cloud Connection", "status": 0 }, '
                    b'{ "id": 3, "name": "Gateway Communication", "status": 0 }, '
                    b'{ "id": 4, "name": "Modules Communication", "status": 2 }, '
                    b'{ "id": 5, "name": "Discovery: 0/36", "status": 3 }, '
                    b'{ "id": 8, "name": "Last Data Sync: a long time ago", "status": 2 }, '
                    b'{ "id": 11, "name": "Kernel: 3.12.9-gm08", "status": 0 } ] }\n\x00'
                )
                for seq_idx, offset in enumerate(range(0, len(full_payload), 17)):
                    chunk_slice = full_payload[offset : offset + 17]
                    header = bytes([req_id]) + seq_idx.to_bytes(2, "big")
                    cb(None, bytearray(header + chunk_slice))
            else:
                cb(None, bytearray([req_id, 0, 1]) + b'"ip": "10.0.0.2"}\x00')
                cb(None, bytearray([req_id, 0, 0]) + b'{"code": 0, ')

        fake_ble_client.start_notify = AsyncMock(side_effect=_start_notify)
        fake_ble_client.stop_notify = AsyncMock()
        fake_ble_client.write_gatt_char = AsyncMock(side_effect=_write_char)
        fake_ble_client.disconnect = AsyncMock()

        import custom_components.tigo_cca.api as api_mod

        self.assertFalse(hasattr(api_mod, "establish_connection"))

        with patch.object(
            sys.modules["bleak_retry_connector"],
            "establish_connection",
            AsyncMock(return_value=fake_ble_client),
        ) as est_mock:
            client = TigoCcaClient(
                ble_device_lookup=lambda: MagicMock(),
                address="04:C0:5B:80:78:F6",
            )
            async with client.async_ble_session():
                r1 = await client.async_get_device_info()
                r2 = await client.async_get_network_info()

            self.assertEqual(r1["uts"], 42)
            self.assertEqual(r2["code"], 0)
            est_mock.assert_awaited_once()
            fake_ble_client.stop_notify.assert_awaited_once()
            fake_ble_client.disconnect.assert_awaited_once()

    async def test_ble_concurrent_tasks_serialize_safely(self) -> None:
        """Verify a second task calling async_ble_session waits for the active owner task."""
        order: list[str] = []
        gate = asyncio.Event()

        fake_client_1 = MagicMock()
        fake_client_1.start_notify = AsyncMock()
        fake_client_1.stop_notify = AsyncMock()
        fake_client_1.disconnect = AsyncMock()

        fake_client_2 = MagicMock()
        fake_client_2.start_notify = AsyncMock()
        fake_client_2.stop_notify = AsyncMock()
        fake_client_2.disconnect = AsyncMock()

        with patch.object(
            sys.modules["bleak_retry_connector"],
            "establish_connection",
            AsyncMock(side_effect=[fake_client_1, fake_client_2]),
        ):
            client = TigoCcaClient(
                ble_device_lookup=lambda: MagicMock(),
                address="04:C0:5B:80:78:F6",
            )

            async def _task_a() -> None:
                async with client.async_ble_session():
                    order.append("a_enter")
                    await gate.wait()
                    order.append("a_exit")

            async def _task_b() -> None:
                await asyncio.sleep(0.01)
                async with client.async_ble_session():
                    order.append("b_enter")

            ta = asyncio.create_task(_task_a())
            tb = asyncio.create_task(_task_b())
            await asyncio.sleep(0.03)
            self.assertEqual(order, ["a_enter"])
            gate.set()
            await asyncio.gather(ta, tb)
            self.assertEqual(order, ["a_enter", "a_exit", "b_enter"])

    async def test_http_status_and_diagnostics(self) -> None:
        """Read hub status and topology without treating snapshot watts as live."""
        responses = {
            "DEVICE_INFO": {
                "code": 0,
                "serial": "04C05B905400",
                "software": "4.0.8",
                "uts": 500,
                "status": [
                    {"id": 1, "status": 0, "name": "Internet Connection"},
                    {"id": 3, "status": 0, "name": "Gateway Communication"},
                    {"id": 4, "status": 0, "name": "Modules Communication"},
                    {"id": 8, "status": 0, "name": "Last Data Sync: 5 mins ago"},
                    {"id": 9, "status": 1, "name": "Cellular detected"},
                    {"id": 10, "status": 1, "name": "Cellular up"},
                    {"id": 11, "status": 0, "name": "Kernel: 2.6.35.3"},
                ],
            },
            "DISCOVERY_STATUS": {
                "code": 0,
                "state": 0,
                "percent": 100,
                "last_update": 14,
                "found_modules": 2,
                "total_modules": 2,
                "found_gateways": 1,
                "total_gateways": 1,
                "gateways": ["04C05B300000C153"],
                "modules": [
                    {
                        "mac": "04C05B4000000001",
                        "hardware_version": 4,
                        "V": "38.5",
                        "I": "8.0",
                        "P": "308.0",
                        "RSSI": 205,
                    },
                    {
                        "mac": "04C05B4000000002",
                        "hardware_version": 4,
                        "RSSI": 0,
                    },
                ],
                "enemies": ["04C05B4000DEAD01"],
            },
            "NETWORK_INFO": {
                "code": 0,
                "ip": "192.168.1.50",
                "dev": "eth0",
                "mac": "04:C0:5B:90:54:00",
            },
            "GET_LED_STATUS": {
                "code": 0,
                "led_status": {"led_colour": "green", "verbose": "Solid Green"},
            },
            "CELLULAR_INFO": {
                "code": 0,
                "Carrier": "T-Mobile",
                "SignalQuality": 24,
            },
        }

        client = CcaWebClient(MagicMock(), "http://cca.local")
        client.transport.get = AsyncMock(
            side_effect=lambda path, params: json.dumps(responses[params["cmd"]])
        )
        state = CcaSystemData(serial="CCA")
        await client.async_fetch_device_info(state)
        await client.async_fetch_discovery(state)
        await client.async_fetch_diagnostics(state, {Report.NETWORK, Report.LED, Report.CELLULAR})

        self.assertEqual(state.serial, "04C05B905400")
        self.assertEqual(state.software, "4.0.8")
        self.assertEqual(state.kernel, "2.6.35.3")
        self.assertTrue(state.internet_ok)
        self.assertTrue(state.gateway_comm_ok)
        self.assertTrue(state.modules_comm_ok)
        self.assertTrue(state.cellular_up)
        self.assertEqual(state.last_cloud_sync, "5 mins ago")
        self.assertIsInstance(state.last_discovery_update, datetime)
        self.assertEqual(state.last_discovery_update.tzinfo, UTC)
        self.assertEqual(state.enemies_count, 1)
        self.assertEqual(state.ip_address, "192.168.1.50")
        self.assertEqual(state.led_status, "Solid Green")
        self.assertEqual(state.cellular_carrier, "T-Mobile")

        m1 = state.modules["04C05B4000000001"]
        self.assertIsNone(m1.vin)
        self.assertIsNone(m1.vout)
        self.assertIsNone(m1.iin)
        self.assertIsNone(m1.pin)
        self.assertIsNone(m1.rssi)

        # Sleeping module omitting V/I/P with RSSI=0 cleanly zeroes power and omits 0 RSSI
        m2 = state.modules["04C05B4000000002"]
        self.assertIsNone(m2.vin)
        self.assertIsNone(m2.vout)
        self.assertIsNone(m2.iin)
        self.assertIsNone(m2.pin)
        self.assertIsNone(m2.rssi)

        # Verify nested eth/wlan NETWORK_INFO and APK CELLULAR_INFO format
        nested_state = CcaSystemData(serial="04C05B901C63")
        CcaWebClient._apply_network_info(
            nested_state,
            {
                "code": 0,
                "eth": {
                    "dev": "eth0",
                    "mac": "04:C0:5B:90:1C:64",
                    "dhcp": True,
                    "ip": "0.0.0.0",
                    "subnet": "0.0.0.0",
                    "gateway": "0.0.0.0",
                },
                "wlan": {
                    "dev": "wlan0",
                    "mac": "04:C0:5B:90:1C:63",
                    "ssid": "SolarWiFi",
                    "dhcp": True,
                    "ip": "192.168.1.99",
                    "subnet": "255.255.255.0",
                    "gateway": "192.168.1.1",
                },
            },
        )
        self.assertEqual(nested_state.ip_address, "192.168.1.99")
        self.assertEqual(nested_state.network_type, "wlan0")
        self.assertEqual(nested_state.wifi_ssid, "SolarWiFi")
        self.assertEqual(nested_state.mac_address, "04:C0:5B:90:1C:63")

        no_ip_state = CcaSystemData(serial="04C05B901C63")
        CcaWebClient._apply_network_info(
            no_ip_state,
            {
                "code": 0,
                "dev": "wlan0",
                "eth": {"dev": "eth0", "mac": "04:C0:5B:90:1C:64", "ip": "0.0.0.0"},
                "wlan": {"dev": "wlan0", "mac": "04:C0:5B:90:1C:63", "ip": "0.0.0.0"},
            },
        )
        self.assertIsNone(no_ip_state.ip_address)
        self.assertEqual(no_ip_state.mac_address, "04:C0:5B:90:1C:63")

        active_wlan_state = CcaSystemData(serial="04C05B901C63")
        CcaWebClient._apply_network_info(
            active_wlan_state,
            {
                "code": 0,
                "dev": "wlan0",
                "eth": {
                    "dev": "eth0",
                    "mac": "04:C0:5B:90:1C:64",
                    "ip": "192.168.1.64",
                },
                "wlan": {
                    "dev": "wlan0",
                    "mac": "04:C0:5B:90:1C:63",
                    "ip": "192.168.1.63",
                },
            },
        )
        self.assertEqual(active_wlan_state.ip_address, "192.168.1.63")
        self.assertEqual(active_wlan_state.mac_address, "04:C0:5B:90:1C:63")

        CcaWebClient._apply_cellular_info(
            nested_state,
            {
                "code": 0,
                "is_detected": "1",
                "is_up": "1",
                "rssi": "-45",
                "iccid": "89852350823010286036",
            },
        )
        self.assertTrue(nested_state.cellular_detected)
        self.assertTrue(nested_state.cellular_up)
        self.assertEqual(nested_state.cellular_signal, -45)
        self.assertEqual(nested_state.cellular_carrier, "89852350823010286036")

        CcaWebClient._apply_led_status(
            nested_state,
            {
                "code": 0,
                "led_status": {
                    "status": "3",
                    "led_colour": "GREEN/OFF",
                    "verbose": "not implemented",
                },
            },
        )
        self.assertEqual(nested_state.led_colour, "GREEN/OFF")
        self.assertEqual(nested_state.led_status, "3")

    async def test_transient_discovery_failure_keeps_previous_timestamp(self) -> None:
        from custom_components.tigo_cca.web_report import CcaHttpUnavailable

        client = CcaWebClient(MagicMock(), "http://cca.local")
        client._command = AsyncMock(side_effect=CcaHttpUnavailable("offline"))
        previous = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
        state = CcaSystemData(serial="CCA", last_discovery_update=previous)

        await client.async_fetch_discovery(state)

        self.assertEqual(state.last_discovery_update, previous)

    async def test_mobile_diagnostics_stop_after_transport_failure(self) -> None:
        from custom_components.tigo_cca.web_report import CcaHttpUnavailable

        client = CcaWebClient(MagicMock(), "http://cca.local")
        client._command = AsyncMock(side_effect=CcaHttpUnavailable("offline"))

        await client.async_fetch_diagnostics(
            CcaSystemData(serial="CCA"), {Report.NETWORK, Report.LED}
        )

        client._command.assert_awaited_once_with("NETWORK_INFO")

    async def test_user_commands_do_not_wait_for_session_handshake_lock(self) -> None:
        client = CcaWebClient(MagicMock(), "http://cca.local")
        client._sid = "active-session"
        client._request = AsyncMock(return_value={"code": 0})

        async with client._session_lock:
            await asyncio.wait_for(client.async_run_network_test(), timeout=0.1)

        client._request.assert_awaited_once_with(
            "NETWORK_RUN_TEST", sid="active-session", rts="1"
        )

    async def test_http_installer_buttons(self) -> None:
        """All installer buttons share the HTTP API, not the discovery client."""
        sent_cmds: list[tuple[str, dict]] = []

        async def _fake_cmd(cmd: str, **params) -> dict:
            sent_cmds.append((cmd, params))
            return {"code": 0}

        client = CcaWebClient(MagicMock(), "http://cca.local")
        client._command = AsyncMock(side_effect=_fake_cmd)

        for desc in button.CCA_BUTTONS:
            await desc.press_fn(client)

        self.assertEqual(
            sent_cmds,
            [
                ("REBOOT", {}),
                ("DEVICE_DATA_EXPORT", {}),
                ("DISCOVERY_INIT", {}),
                ("DEVICE_FIND_GW", {"gwt": "1"}),
                ("DEVICE_MODULES_ON", {}),
                ("SET_DCID_CONFIGS", {}),
                ("NETWORK_RUN_TEST", {"rts": "1"}),
            ],
        )

    async def test_keepalive_does_not_depend_on_entity_listeners(self) -> None:
        from custom_components.tigo_cca import async_setup_entry

        hass, entry = MagicMock(), MagicMock()
        entry.data = {CONF_WEB_ORIGIN: "http://cca.local"}
        coord = coordinator_mod.TigoCoordinator(hass, entry)
        client = coord.client
        client.transport.get = AsyncMock(return_value='{"code": 0, "uts": 1}')
        client.transport._request = AsyncMock(return_value="")
        client.transport.power_report = AsyncMock(return_value={})
        await coord._async_update_data()
        client.transport.get.assert_awaited_once_with("/cgi-bin/mobile_api", {"cmd": "DEVICE_INFO"})
        client.transport._request.assert_not_awaited()
        client.transport.power_report.assert_not_awaited()
        self.assertLessEqual(coord.update_interval.total_seconds(), 3600)
        self.assertEqual(coord._poll_interval(Report.DISCOVERY), 3600)

        hass.config_entries.async_forward_entry_setups = AsyncMock()
        entry.async_create_background_task.side_effect = (
            lambda _hass, task, _name: task.close()
        )
        with patch("custom_components.tigo_cca.TigoCoordinator") as cls:
            cls.return_value.async_config_entry_first_refresh = AsyncMock()
            cls.return_value.async_request_refresh = AsyncMock()
            await async_setup_entry(hass, entry)
            cls.return_value.async_add_listener.assert_called_once()
            entry.async_on_unload.assert_called_with(cls.return_value.async_add_listener.return_value)
            entry.async_create_background_task.assert_called_once()
            self.assertEqual(
                entry.async_create_background_task.call_args.args[2],
                "tigo_cca_initial_refresh",
            )

    async def test_mesh_reports_fetch_concurrently(self) -> None:
        entry = MagicMock(
            unique_id="04C05B8078F5", data={CONF_WEB_ORIGIN: "http://cca.local"}
        )
        coord = coordinator_mod.TigoCoordinator(MagicMock(), entry)
        coord.client.async_fetch_device_info = AsyncMock()
        coord.client.async_fetch_discovery = AsyncMock()
        coord.client.async_fetch_diagnostics = AsyncMock()
        coord.register_new_modules_callback(lambda _: None)
        coord.async_add_listener(
            lambda: None,
            (
                Report.MODULE_VERSIONS,
                Report.GATEWAY_VERSIONS,
                Report.GATEWAY_CONFIG,
                Report.GATEWAY_DISCOVERY,
            ),
        )

        active = 0
        max_active = 0
        module_mac = "04C05B4000000001"

        async def fetch_report(name: str) -> dict:
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.02 if name == "mesh_nodes" else 0)
            active -= 1
            if name == "mesh_nodes":
                return {
                    module_mac: {
                        "label": "Panel",
                        "gateway_mac": "04C05B300000C153",
                        "nwid": "00A1",
                        "parent_nwid": "1201",
                    }
                }
            if name == "version_cache":
                return {module_mac: {"version": "1.2.3", "cal_string": "!ES123"}}
            return {}

        for name in (
            "mesh_nodes",
            "mesh_sysconfig",
            "version_cache",
            "gateway_versions",
            "gateway_cfg",
            "gateway_disc",
        ):
            setattr(
                coord.client.transport,
                name,
                lambda name=name: fetch_report(name),
            )

        await coord._async_update_data()

        self.assertGreater(max_active, 1)
        self.assertEqual(max_active, 6)
        self.assertEqual(coord.state.modules[module_mac].version, "1.2.3")
        self.assertEqual(coord.state.modules[module_mac].cal_string, "!ES123")

    async def test_unavailable_inventory_retries_on_next_coordinator_poll(self) -> None:
        from custom_components.tigo_cca.web_report import CcaHttpUnavailable

        entry = MagicMock(
            unique_id="04C05B8078F5", data={CONF_WEB_ORIGIN: "http://cca.local"}
        )
        coord = coordinator_mod.TigoCoordinator(MagicMock(), entry)
        coord.client.async_fetch_device_info = AsyncMock()
        coord.client.async_fetch_discovery = AsyncMock(return_value=False)
        coord.client.async_fetch_diagnostics = AsyncMock(return_value=False)
        coord.register_new_modules_callback(lambda _: None)
        coord.client.transport.mesh_nodes = AsyncMock(
            side_effect=CcaHttpUnavailable("offline")
        )
        for name in (
            "mesh_sysconfig",
            "version_cache",
            "gateway_versions",
            "gateway_cfg",
            "gateway_disc",
        ):
            setattr(coord.client.transport, name, AsyncMock(return_value={}))

        await coord._async_update_data()
        self.assertNotIn(Report.INVENTORY, coord._last_poll)
        await coord._async_update_data()

        self.assertEqual(coord.client.transport.mesh_nodes.await_count, 2)

    def test_empty_power_table_is_available_zero_output(self) -> None:
        entry = MagicMock(
            unique_id="04C05B8078F5", data={CONF_WEB_ORIGIN: "http://cca.local"}
        )
        coord = coordinator_mod.TigoCoordinator(MagicMock(), entry)
        coord._apply_report({}, 100)
        total_pout = next(d for d in sensor.CCA_SENSORS if d.key == "total_pout")
        entity = sensor.TigoCcaSensor(coord, total_pout)

        self.assertTrue(coord.state.power_available)
        self.assertEqual(entity.native_value, 0.0)
        coord._apply_report({}, 110, available=False)
        self.assertIsNone(entity.native_value)

    async def test_only_loaded_entities_request_shared_power_report(self) -> None:
        entry = MagicMock(
            unique_id="04C05B8078F5", data={CONF_WEB_ORIGIN: "http://cca.local"}
        )
        coord = coordinator_mod.TigoCoordinator(MagicMock(), entry)
        transport = coord.client.transport
        transport.get = AsyncMock(return_value='{"code": 0, "uts": 1}')
        mac = "04C05B4000000001"
        transport.power_report = AsyncMock(return_value={mac: {"pin": 200, "age": 1}})
        sensors = {
            d.key: (
                sensor.TigoCcaEnergySensor
                if d.key in {"total_energy_kwh", "recovered_energy_kwh"}
                else sensor.TigoCcaSensor
            )(coord, d)
            for d in sensor.CCA_SENSORS
        }
        power = sensors["total_pin"]
        energy = sensors["total_energy_kwh"]
        await power.async_added_to_hass()
        await energy.async_added_to_hass()
        clock = types.SimpleNamespace(monotonic=lambda: now)
        with patch.object(coordinator_mod, "time", clock):
            now = 1000
            await coord._async_update_data()
            transport.power_report.assert_awaited_once()
            self.assertEqual(power.native_value, 200)

            power.remove_listener()
            now += 60
            await coord._async_update_data()
            self.assertEqual(transport.power_report.await_count, 2)
            last_energy = energy.native_value
            self.assertGreater(last_energy, 0)

            energy.remove_listener()
            now += 60
            await coord._async_update_data()
            self.assertEqual(transport.power_report.await_count, 2)
            self.assertIsNone(power.native_value)
            self.assertFalse(coord._module_energy_samples)

            await energy.async_added_to_hass()
            now += 60
            await coord._async_update_data()
            self.assertEqual(transport.power_report.await_count, 3)
            self.assertEqual(energy.native_value, last_energy)

    async def test_inventory_discovers_devices_without_enabled_entities(self) -> None:
        entry = MagicMock(
            unique_id="04C05B8078F5", data={CONF_WEB_ORIGIN: "http://cca.local"}
        )
        coord = coordinator_mod.TigoCoordinator(MagicMock(), entry)
        client = coord.client
        tap = "04C05B300000C153"
        module = "04C05B4000000001"
        client.transport.get = AsyncMock(return_value='{"code": 0, "uts": 1}')
        client.transport.mesh_nodes = AsyncMock(return_value={module: {"gateway_mac": tap}})
        client.transport.mesh_sysconfig = AsyncMock(return_value={})
        client.transport.version_cache = AsyncMock(return_value={})
        client.transport.gateway_cfg = AsyncMock()
        client.transport.gateway_disc = AsyncMock()
        client.transport.gateway_versions = AsyncMock()
        client.transport._request = AsyncMock()
        discovered = MagicMock()
        coord.register_new_modules_callback(discovered)

        await coord._async_update_data()
        discovered.assert_called_once_with([module])
        self.assertEqual(coord.state.taps[tap].connected_modules, 1)
        client.transport.version_cache.assert_awaited_once()
        client.transport.gateway_cfg.assert_not_awaited()
        client.transport.gateway_disc.assert_not_awaited()
        client.transport.gateway_versions.assert_not_awaited()
        client.transport._request.assert_not_awaited()

        client.transport.get.reset_mock()
        await coord._async_update_data()
        client.transport.get.assert_awaited_once_with("/cgi-bin/mobile_api", {"cmd": "DEVICE_INFO"})
        client.transport.mesh_nodes.assert_awaited_once()

    async def test_diagnostics_start_on_demand_at_independent_intervals(self) -> None:
        entry = MagicMock(
            unique_id="04C05B8078F5", data={CONF_WEB_ORIGIN: "http://cca.local"}
        )
        coord = coordinator_mod.TigoCoordinator(MagicMock(), entry)
        client = coord.client
        client.async_get_device_info = AsyncMock(return_value={
            "status": [{"id": 9, "status": 1, "name": "Cellular detected"}],
        })
        client._command = AsyncMock(return_value={"code": 0})
        sensors = {d.key: sensor.TigoCcaSensor(coord, d) for d in sensor.CCA_SENSORS}
        led = sensors["led_status"]
        await led.async_added_to_hass()
        await coord._async_update_data()
        client._command.assert_awaited_once_with("GET_LED_STATUS")

        client._command.reset_mock()
        ip_address = sensors["ip_address"]
        await ip_address.async_added_to_hass()
        await coord._async_update_data()
        client._command.assert_awaited_once_with("NETWORK_INFO")

        client._command.reset_mock()
        ip_address.remove_listener()
        await coord._async_update_data()
        client._command.assert_not_awaited()

        await ip_address.async_added_to_hass()
        await coord._async_update_data()
        client._command.assert_awaited_once_with("NETWORK_INFO")

    async def test_shutdown_fallbacks_are_read_only_for_requested_states(self) -> None:
        entry = MagicMock(
            unique_id="04C05B8078F5", data={CONF_WEB_ORIGIN: "http://cca.local"}
        )
        coord = coordinator_mod.TigoCoordinator(MagicMock(), entry)
        mac = "04C05B4000000001"
        coord.state.modules[mac] = Ts4ModuleData(mac=mac, label="A1")
        transport = coord.client.transport
        transport.powersets = AsyncMock(return_value=types.SimpleNamespace(
            ac_loss_enabled=False, hw_vout_limit=None,
        ))
        transport.node_smrt = AsyncMock(return_value={mac: {"hw_vout_limit": 52.5}})
        transport.pv_off_state = AsyncMock(side_effect=coordinator_mod.PowerReportError("unavailable"))
        transport.pv_off_table = AsyncMock(return_value=(False, {}))

        await coord._async_refresh_shutdown_reports({Report.AC_LOSS})
        self.assertIs(coord.state.ac_loss_enabled, False)
        transport.node_smrt.assert_not_awaited()
        transport.pv_off_state.assert_not_awaited()
        transport.pv_off_table.assert_not_awaited()

        await coord._async_refresh_shutdown_reports({Report.PV_OFF, Report.VOUT_LIMIT})
        self.assertIs(coord.state.pv_off_active, False)
        self.assertEqual(coord.state.hw_vout_limit, 52.5)
        transport.node_smrt.assert_awaited_once()
        transport.pv_off_table.assert_awaited_once()

    async def test_http_outage_repair_lifecycle(self) -> None:
        hass, entry = MagicMock(), MagicMock(entry_id="entry1", unique_id="04C05B8078F5")
        entry.data = {CONF_WEB_ORIGIN: "http://cca.local"}
        hass.config.components = {"bluetooth"}
        coord = coordinator_mod.TigoCoordinator(hass, entry)
        nearby = types.SimpleNamespace(name="04C05B8078F5", device=object(), address="04:C0:5B:80:78:F6")
        bluetooth = sys.modules["homeassistant.components.bluetooth"]
        with (
            patch.object(bluetooth, "async_discovered_service_info", return_value=[nearby]) as lookup,
            patch.object(coordinator_mod, "ir") as registry,
            patch.object(coord.client, "async_fetch_device_info", AsyncMock()) as status,
            patch.object(TigoCcaClient, "async_ble_session") as session,
        ):
            status.side_effect = TigoConnectionError("connection refused")
            with self.assertRaises(_FakeHomeAssistantError) as err_ctx:
                await coord._async_update_data()
            self.assertEqual(err_ctx.exception.kwargs["translation_domain"], DOMAIN)
            self.assertEqual(
                err_ctx.exception.kwargs["translation_key"], "update_failed"
            )
            lookup.assert_called_once_with(hass, connectable=True)
            issue = registry.async_create_issue.call_args
            self.assertEqual(issue.args, (hass, DOMAIN, "http_unavailable_entry1"))
            self.assertTrue(issue.kwargs["is_fixable"])
            self.assertEqual(issue.kwargs["config_entry_id"], "entry1")

            nearby.name = "04C05B999999"
            nearby.address = "04:C0:5B:99:99:9A"
            with self.assertRaises(_FakeHomeAssistantError):
                await coord._async_update_data()
            registry.async_delete_issue.assert_called_with(*issue.args)
            hass.config.components = set()
            lookup.reset_mock()
            with self.assertRaises(_FakeHomeAssistantError):
                await coord._async_update_data()
            lookup.assert_not_called()
            status.side_effect = TigoError("unauthorized or malformed")
            with self.assertRaises(_FakeHomeAssistantError):
                await coord._async_update_data()
            status.side_effect = None
            await coord._async_update_data()
            registry.async_create_issue.assert_called_once()
            session.assert_not_called()

    async def test_http_repair_requires_confirmation_and_rechecks_transports(self) -> None:
        from custom_components.tigo_cca import repairs

        serial = "04C05B8078F5"
        hass = MagicMock()
        entry = hass.config_entries.async_get_entry.return_value
        entry.data = {CONF_WEB_ORIGIN: "http://cca.local", CONF_SERIAL: serial}
        entry.disabled_by = None
        issue_id = "http_unavailable_entry1"
        flow = await repairs.async_create_fix_flow(hass, issue_id, {"entry_id": "entry1"})
        flow.hass, flow.issue_id = hass, issue_id
        with (
            patch.object(CcaWebClient, "async_get_device_info", new_callable=AsyncMock) as probe,
            patch.object(repairs, "find_repair_device") as lookup,
            patch.object(TigoCcaClient, "async_reboot_cca", new_callable=AsyncMock) as reboot,
        ):
            form = await flow.async_step_init({"issue_id": issue_id})
            self.assertEqual(form["step_id"], "confirm")
            probe.assert_not_awaited()
            lookup.assert_not_called()

            result = await flow.async_step_confirm({})
            self.assertEqual(result["description"], "http_recovered")
            probe.side_effect = TigoError("authentication failed")
            result = await flow.async_step_confirm({})
            self.assertEqual(result["description"], "check_configuration")
            lookup.assert_not_called()

            probe.side_effect = TigoConnectionError("connection refused")
            lookup.return_value = None
            result = await flow.async_step_confirm({})
            self.assertEqual(result["errors"], {"base": "ble_unavailable"})
            reboot.assert_not_awaited()
            lookup.return_value = MagicMock()
            reboot.side_effect = TigoError("timeout")
            result = await flow.async_step_confirm({})
            self.assertEqual(result["errors"], {"base": "reboot_failed"})
            reboot.side_effect = None
            result = await flow.async_step_confirm({})
            self.assertEqual(result["type"], "create_entry")
            reboot.assert_awaited_with(serial)

    async def test_status_distinguishes_http_outages_from_invalid_responses(self) -> None:
        from custom_components.tigo_cca import web_report

        session = MagicMock()
        client = CcaWebClient(MagicMock(), "http://cca.local")
        with patch.object(web_report, "async_get_clientsession", lambda _hass: session):
            for error in (aiohttp.ClientConnectionError(), TimeoutError()):
                session.request.side_effect = error
                with self.assertRaises(TigoConnectionError):
                    await client.async_get_device_info()
            session.request.side_effect = None
            response = MagicMock()
            session.request.return_value.__aenter__.return_value = response
            for status in (401, 403, 404, 500, 200):  # empty body for the final 200
                response.status = status
                with self.assertRaises(TigoError) as ctx:
                    await client.async_get_device_info()
                self.assertNotIsInstance(ctx.exception, TigoConnectionError)

    async def test_confirmed_ble_reboot_checks_identity_and_reply(self) -> None:
        serial = "04C05B8078F5"
        client = TigoCcaClient(lambda: MagicMock(address="04:C0:5B:80:78:F6"))
        for candidate, code, expected_commands in (
            ("wrong-device", 0, ["DEVICE_INFO"]),
            (serial, 3, ["DEVICE_INFO", "REBOOT"]),
            (serial, 0, ["DEVICE_INFO", "REBOOT"]),
        ):
            client._send_raw_ble = AsyncMock(side_effect=[
                {"code": 0, "serial": candidate, "uts": 42}, {"code": code}
            ])
            if candidate == serial and code == 0:
                await client.async_reboot_cca(serial)
            else:
                with self.assertRaises(TigoError):
                    await client.async_reboot_cca(serial)
            payloads = [c.args[0] for c in client._send_raw_ble.await_args_list]
            self.assertEqual([p["cmd"] for p in payloads], expected_commands)
            if len(payloads) == 2:
                self.assertEqual(payloads[1], {"cmd": "REBOOT", "sid": compute_sid(42)})

    def test_power_report_uses_detailed_columns_for_each_module(self) -> None:
        """Parse the detailed scaled values after the report's summary columns."""
        from custom_components.tigo_cca.web_report import parse_power_report

        html = """
        <table>
          <tr><th>Node MAC</th><th>Label</th><th>Since Measured</th>
              <th>Measurd</th><th>Since Received</th><th>Receivd</th>
              <th>Latency</th><th>Vin</th><th>Vout</th><th>Iin</th><th>Temp</th>
              <th>Vin</th><th>Vout</th><th>Iin</th><th>Pin</th><th>Pwm</th>
              <th>Temp</th><th>Dets</th><th>Js</th><th>Stat</th><th>RSSI</th>
              <th>PLC RSSI</th></tr>
          <tr><td>04:C0:5B:40:00:00:00:01</td><td>Panel 1</td>
              <td><div>1&nbsp;min&nbsp;12&nbsp;sec</div></td><td>2</td><td>3</td><td>4</td><td>5</td>
              <td>99</td><td>98</td><td>97</td><td>96</td>
              <td>42.12 V</td><td>34.56 V</td><td>7.89 A</td><td>333.33 W</td>
              <td>128</td><td>45 C</td><td>0</td><td>0</td><td>00</td>
              <td>72</td><td>0</td></tr>
        </table>
        """

        report = parse_power_report(html)

        self.assertEqual(
            report["04C05B4000000001"],
            {
                "vin": 42.12,
                "age": 72,
                "latency": 5.0,
                "vout": 34.56,
                "iin": 7.89,
                "pin": 333.33,
                "pwm": 128,
                "temp": 45.0,
                "rssi": 72,
            },
        )
        self.assertIsInstance(report["04C05B4000000001"]["pwm"], int)
        self.assertIsInstance(report["04C05B4000000001"]["rssi"], int)

    def test_power_report_rejects_empty_or_unrecognized_pages(self) -> None:
        """Do not treat login pages, empty reports, or partial HTML as fresh samples."""
        from custom_components.tigo_cca.web_report import (
            PowerReportError,
            parse_power_report,
        )

        for html in (
            "",
            "<html><body>Login</body></html>",
            "<H1>Access Denied.</H1>",
            "<table><tr><th>Node MAC</th><th>Label</th></tr></table>",
        ):
            with self.subTest(html=html), self.assertRaises(PowerReportError):
                parse_power_report(html)

    def test_power_report_keeps_blank_sleeping_module_fields_as_unknown(self) -> None:
        """A sleeping row clears prior live values instead of preserving stale numbers."""
        from custom_components.tigo_cca.web_report import parse_power_report

        html = """
        <table id="MainTable">
          <tr><td><table id="MainWindow"><tr><td>
            <table id="tabmenu"><tr><td>Power</td><td>NetDiag</td><td>?</td></tr></table>
          </td></tr><tr><td>
            <table id="groupmenu"><tr><td>Panels</td></tr><tr><td>Reports</td></tr></table>
          </td><td>
            <table>
              <tr><th colspan="23">Power reports from Mesh nodes</th></tr>
              <tr>
                <th></th><th>Node MAC</th><th>Label</th><th>Since Measured</th><th>Measurd</th>
                <th>Since Received</th><th>Receivd</th><th>Latency</th>
                <th>Vin</th><th>Vout</th><th>Iin</th><th>Temp</th>
                <th>Vin</th><th>Vout</th><th>Iin</th><th>Pin</th><th>Pwm</th><th>Temp</th>
                <th>Dets</th><th>Js</th><th>Stat</th><th>RSSI</th><th>PLC RSSI</th>
              </tr>
              <tr>
                <td>1</td><td>04C05B4000000001</td><td>C1</td><td></td><td></td>
                <td></td><td></td><td></td>
                <td></td><td></td><td></td><td></td>
                <td></td><td></td><td></td><td></td><td></td><td></td>
                <td></td><td></td><td></td><td></td><td></td>
              </tr>
              <tr>
                <td>2</td><td>04C05B4000000002</td><td>C2</td><td>12 sec</td><td>12:00:00</td>
                <td>11 sec</td><td>12:00:01</td><td>1 sec</td>
                <td>40</td><td>34</td><td>8</td><td>42</td>
                <td>40.25</td><td>34.50</td><td>8.10</td><td>326.03</td><td>200</td><td>42.4</td>
                <td>0</td><td>0</td><td>0</td><td>185</td><td>99</td>
              </tr>
            </table>
          </td></tr></table></td></tr>
        </table>
        """

        self.assertEqual(
            parse_power_report(html),
            {
                "04C05B4000000001": {
                    "vin": None,
                    "vout": None,
                    "iin": None,
                    "pin": None,
                    "pwm": None,
                    "temp": None,
                    "rssi": None,
                    "age": None,
                    "latency": None,
                },
                "04C05B4000000002": {
                    "vin": 40.25,
                    "vout": 34.50,
                    "iin": 8.10,
                    "pin": 326.03,
                    "pwm": 200,
                    "temp": 42.4,
                    "rssi": 185,
                    "age": 12.0,
                    "latency": 1.0,
                },
            },
        )

    def test_power_report_rejects_firmware_old_table_warning(self) -> None:
        from custom_components.tigo_cca.web_report import (
            PowerReportError,
            parse_power_report,
        )

        table = "<table><tr><th></th><th># Node MAC</th><th>Since Measured</th><th>Vin</th><th>Vout</th><th>Iin</th><th>Pin</th></tr><tr><td>1</td><td>04C05B4000000001</td><td><div>1&nbsp;min</div></td><td>40</td><td>39</td><td>2</td><td>80</td></tr></table>"
        page = f"<table><tr><td>{table}</td></tr></table>"
        aged = parse_power_report(page + "Data is at least <div>2&nbsp;min</div> old.")
        self.assertEqual(aged["04C05B4000000001"]["age"], 180)
        with self.assertRaises(PowerReportError):
            parse_power_report("The table below is <div>2&nbsp;hrs</div> old!" + page)

    def test_sample_age_supports_multi_unit_and_millisecond_values(self) -> None:
        from custom_components.tigo_cca.web_report import _sample_age

        self.assertEqual(_sample_age("1 hr 2 min 5 sec"), 3725)
        self.assertEqual(_sample_age("1 ms"), 0.001)

    def test_mesh_nodes_parser_closes_optional_html_tags(self) -> None:
        from custom_components.tigo_cca.web_report import parse_mesh_nodes

        html = """
            <table><tr><th>Node MAC<th>Label<th>Gateway MAC<th>NWID
            <tr><td>04:C0:5B:40:00:00:00:01<td>Panel 1
            <td>04:C0:5B:30:00:00:C1:53<td>1201
        """
        nodes = parse_mesh_nodes(html)
        self.assertEqual(nodes["04C05B4000000001"]["label"], "Panel 1")
        self.assertEqual(
            nodes["04C05B4000000001"]["gateway_mac"], "04C05B300000C153"
        )

    async def test_version_cache_remembers_successful_fallback_path(self) -> None:
        from custom_components.tigo_cca.web_report import (
            CcaHttpTransport,
            MESH_NODE_VER_PATH,
            MESH_VERSION_CACHE_PATH,
            PowerReportError,
        )

        html = """
            <table><tr><th>Node MAC<th>Version String<th>CAL String
            <tr><td>04C05B4000000001<td>1.2.3<td>!ESO080V700W
        """
        transport = CcaHttpTransport(MagicMock(), "http://cca.local", None, None)
        transport.get = AsyncMock(side_effect=[PowerReportError("not found"), html, html])

        await transport.version_cache()
        await transport.version_cache()

        self.assertEqual(
            [call.args[0] for call in transport.get.await_args_list],
            [MESH_VERSION_CACHE_PATH, MESH_NODE_VER_PATH, MESH_NODE_VER_PATH],
        )

    def test_mesh_nodes_parser_and_stale_or_malformed_pages(self) -> None:
        from custom_components.tigo_cca.web_report import (
            PowerReportError,
            parse_mesh_nodes,
        )

        html = """
        <table>
          <tr><th>Node MAC</th><th>Barcode</th><th>Label</th><th>Gateway MAC</th>
              <th>NWID</th><th>ParN</th><th>Traceroute</th></tr>
          <tr><td>04:C0:5B:40:00:00:00:02</td><td>TS4-SERIAL-2</td><td>A2</td>
              <td>04:C0:5B:30:00:00:C1:53</td><td>00A2</td><td>00A1</td>
              <td>1001&gt;1002&gt;00A2</td></tr>
          <tr><td>04C05B4000000001</td><td>TS4-SERIAL-1</td><td>A1</td>
              <td>04C05B300000C153</td><td>00A1</td><td>1201</td><td>1201&gt;00A1</td></tr>
          <tr><td>not-a-mac</td><td>bad</td><td>bad</td><td>bad</td><td>bad</td><td>bad</td><td>bad</td></tr>
        </table>
        """
        nodes = parse_mesh_nodes(html)
        self.assertEqual(set(nodes), {"04C05B4000000001", "04C05B4000000002"})
        self.assertEqual(nodes["04C05B4000000002"]["label"], "A2")
        self.assertEqual(nodes["04C05B4000000002"]["barcode"], "TS4-SERIAL-2")
        self.assertEqual(
            nodes["04C05B4000000002"]["gateway_mac"], "04C05B300000C153"
        )
        self.assertEqual(nodes["04C05B4000000002"]["parent_nwid"], "00A1")

        self.assertEqual(
            parse_mesh_nodes(
                "<table><tr><th>Node MAC</th><th>Label</th></tr></table>"
            ),
            {},
        )
        stale_row = """
        <table>
          <tr><th>Node MAC</th><th>Barcode</th><th>Label</th><th>Since Report</th></tr>
          <tr><td>04C05B4000000001</td><td>OLD-SERIAL</td><td>A1</td><td>1 day</td></tr>
        </table>
        """
        for page in (
            "",
            "<html>login</html>",
            "<H1>Access Denied.</H1>",
            "Data is at least <div>2&nbsp;hrs</div> old." + html,
            stale_row,
        ):
            with self.subTest(page=page), self.assertRaises(PowerReportError):
                parse_mesh_nodes(page)

    async def test_manual_http_setup_and_credentials(self) -> None:
        flow = config_flow.TigoCcaConfigFlow()
        saved = {
            CONF_WEB_ORIGIN: "https://cca.local",
            CONF_WEB_USERNAME: "operator",
            CONF_WEB_PASSWORD: "secret",
        }
        flow._get_reconfigure_entry = MagicMock(return_value=MagicMock(data=saved))
        with patch.object(
            CcaWebClient,
            "async_get_device_info",
            AsyncMock(return_value={"serial": "04C05B905400"}),
        ):
            result = await flow.async_step_user(saved)
            self.assertEqual(result["type"], "create_entry")
            self.assertEqual(flow.unique_id, "04C05B905400")
            unchanged = await flow.async_step_reconfigure(
                {**saved, CONF_WEB_PASSWORD: ""}
            )
            self.assertEqual(unchanged["data_updates"][CONF_WEB_PASSWORD], "secret")
            changed = await flow.async_step_reconfigure(
                {
                    **saved,
                    CONF_WEB_ORIGIN: "https://another.local",
                    CONF_WEB_PASSWORD: "",
                }
            )
            self.assertEqual(changed["errors"], {"base": "web_auth_incomplete"})
            invalid = await flow.async_step_user(
                {CONF_WEB_ORIGIN: "http://cca.local/cgi-bin"}
            )
            self.assertIn(CONF_WEB_ORIGIN, invalid["errors"])
            # Real voluptuous schema validation on user/reconfigure forms
            validated = invalid["data_schema"](
                {
                    CONF_WEB_ORIGIN: "http://cca.local",
                    CONF_DIAG_INTERVAL: "3600",
                    CONF_DISABLE_CLOUD: False,
                    CONF_INSTALLER_ACCESS: False,
                }
            )
            self.assertEqual(validated[CONF_DIAG_INTERVAL], "3600")
            with self.assertRaises(_vol.Invalid):
                invalid["data_schema"](
                    {
                        CONF_WEB_ORIGIN: "http://cca.local",
                        CONF_ADDRESS: "04:C0:5B:80:78:F6",
                    }
                )
            with self.assertRaises(_vol.Invalid):
                invalid["data_schema"](
                    {
                        CONF_WEB_ORIGIN: "http://cca.local",
                        CONF_DIAG_INTERVAL: "999",
                        CONF_DISABLE_CLOUD: False,
                        CONF_INSTALLER_ACCESS: False,
                    }
                )
            # SSH management requires installer_access AND authenticated HTTPS
            ssh_no_installer = await flow.async_step_user(
                {
                    **saved,
                    CONF_INSTALLER_ACCESS: False,
                    CONF_SSH_MANAGEMENT: True,
                }
            )
            self.assertEqual(
                ssh_no_installer["errors"],
                {CONF_SSH_MANAGEMENT: "ssh_requires_installer"},
            )
            ssh_http = await flow.async_step_user(
                {
                    CONF_WEB_ORIGIN: "http://cca.local",
                    CONF_WEB_USERNAME: "operator",
                    CONF_WEB_PASSWORD: "secret",
                    CONF_INSTALLER_ACCESS: True,
                    CONF_SSH_MANAGEMENT: True,
                }
            )
            self.assertEqual(
                ssh_http["errors"],
                {CONF_SSH_MANAGEMENT: "ssh_requires_https"},
            )

    async def test_reconfigure_can_clear_powersets_password(self) -> None:
        saved = {
            CONF_WEB_ORIGIN: "http://cca.local",
            CONF_POWERSETS_PASSWORD: "old-powersets-password",
            CONF_SERIAL: "04C05B905400",
        }
        entry = MagicMock(data=saved)

        # Leaving powersets_password blank ("" or omitted) preserves the saved password
        for blank_payload in (
            {
                CONF_WEB_ORIGIN: "http://cca.local",
                CONF_POWERSETS_PASSWORD: "",
                CONF_DIAG_INTERVAL: "3600",
                CONF_DISABLE_CLOUD: False,
                CONF_INSTALLER_ACCESS: False,
            },
            {
                CONF_WEB_ORIGIN: "http://cca.local",
                CONF_DIAG_INTERVAL: "3600",
                CONF_DISABLE_CLOUD: False,
                CONF_INSTALLER_ACCESS: False,
            },
        ):
            preserve_flow = config_flow.TigoCcaConfigFlow()
            preserve_flow._get_reconfigure_entry = MagicMock(return_value=entry)
            with patch.object(
                CcaWebClient,
                "async_get_device_info",
                AsyncMock(return_value={"serial": "04C05B905400"}),
            ):
                unchanged = await preserve_flow.async_step_reconfigure(blank_payload)
            self.assertEqual(
                unchanged["data_updates"][CONF_POWERSETS_PASSWORD],
                "old-powersets-password",
            )

        # Explicit clear_powersets_password toggle clears the saved password
        clear_flow = config_flow.TigoCcaConfigFlow()
        clear_flow._get_reconfigure_entry = MagicMock(return_value=entry)
        with patch.object(
            CcaWebClient,
            "async_get_device_info",
            AsyncMock(return_value={"serial": "04C05B905400"}),
        ):
            form = await clear_flow.async_step_reconfigure()
            validated = form["data_schema"](
                {
                    CONF_WEB_ORIGIN: "http://cca.local",
                    CONF_CLEAR_POWERSETS_PASSWORD: True,
                    CONF_DIAG_INTERVAL: "3600",
                    CONF_DISABLE_CLOUD: False,
                    CONF_INSTALLER_ACCESS: False,
                }
            )
            cleared = await clear_flow.async_step_reconfigure(validated)
        self.assertIsNone(cleared["data_updates"][CONF_POWERSETS_PASSWORD])

    async def test_web_report_request_uses_basic_auth_without_redirects(self) -> None:
        """Send credentials only to the configured endpoint and never follow redirects."""
        from custom_components.tigo_cca.web_report import CcaHttpTransport

        html = """
        <table>
          <tr><th>Node MAC</th><th>Vin</th><th>Vout</th><th>Iin</th><th>Pin</th></tr>
          <tr><td>04C05B4000000001</td><td>40</td><td>35</td><td>8</td><td>320</td></tr>
        </table>
        """

        class _Response:
            status = 200
            content_length = len(html)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            @property
            def content(self):
                return self

            async def iter_chunked(self, size):
                yield html.encode()

        class _Session:
            def __init__(self) -> None:
                self.requests: list[tuple[str, dict]] = []

            def request(self, method: str, url: str, **kwargs):
                self.requests.append((url, kwargs))
                return _Response()

        session = _Session()
        from custom_components.tigo_cca import web_report
        nodes_html = """
        <table>
          <tr><th colspan="14">All known nodes in Mesh network</th></tr>
          <tr><th></th><th>Node MAC</th><th>Barcode</th><th>Label</th><th>Since Answer</th>
              <th>Since Report</th><th>Since Parent Move</th><th>Gateway MAC</th>
              <th>Chan</th><th>TUID</th><th>NWID</th><th>ParN</th><th>RSSI</th><th>Traceroute</th></tr>
          <tr><td>1</td><td>04C05B4000000001</td><td>4-000001S</td><td>C1</td><td></td>
              <td></td><td></td><td>04C05B300000C153</td>
              <td>20</td><td>0031</td><td></td><td></td><td></td><td>C1 [Parent-Unreported]</td></tr>
        </table>
        """
        with patch.object(web_report, "async_get_clientsession", lambda _hass: session):
            transport = CcaHttpTransport(
                MagicMock(),
                "http://192.168.1.50",
                "operator",
                "secret",
            )
            report = await transport.power_report()
            html = nodes_html
            nodes = await transport.mesh_nodes()

        self.assertEqual(
            session.requests[0][0],
            "http://192.168.1.50/cgi-bin/meshdatapower?api=/cgi-bin/mobile_api",
        )
        self.assertEqual(
            session.requests[1][0],
            "http://192.168.1.50/cgi-bin/meshnodes?api=/cgi-bin/mobile_api",
        )
        self.assertIsNone(session.requests[0][1].get("params"))
        self.assertIsNone(session.requests[1][1].get("params"))
        self.assertEqual(
            session.requests[0][1]["headers"]["Authorization"],
            "Basic b3BlcmF0b3I6c2VjcmV0",
        )
        self.assertFalse(session.requests[0][1]["allow_redirects"])
        self.assertIn("04C05B4000000001", report)
        self.assertEqual(
            nodes["04C05B4000000001"],
            {
                "barcode": "4-000001S",
                "label": "C1",
                "gateway_mac": "04C05B300000C153",
                "channel": 20,
                "nwid": None,
                "parent_nwid": None,
                "traceroute": "C1 [Parent-Unreported]",
            },
        )

    def test_web_report_failure_resets_energy_baseline(self) -> None:
        """BLE snapshot freshness cannot authorize energy while web reports are active."""
        entry = MagicMock(
            unique_id="04C05B905400",
            data={CONF_WEB_ORIGIN: "http://192.168.1.50"},
        )
        coordinator = coordinator_mod.TigoCoordinator(MagicMock(), entry)
        module = Ts4ModuleData(mac="04C05B4000000001", label="A1", pin=200.0)
        coordinator.state.modules[module.mac] = module
        coordinator.state.last_discovery_update = 0

        coordinator._apply_report({module.mac: {"pin": 200, "age": 1}}, 100)
        coordinator._apply_report({}, 160)
        self.assertEqual(coordinator.state.total_energy_kwh, 0.0)
        self.assertNotIn(module.mac, coordinator._module_energy_samples)
        self.assertIsNone(module.pin)

    async def test_live_report_updates_ts4_without_ble_or_new_discovery(self) -> None:
        """Use each successful local report even when BLE and discovery do not update."""
        mac = "04C05B4000000001"
        entry = MagicMock(
            unique_id="04C05B905400",
            data={CONF_WEB_ORIGIN: "http://192.168.1.50"},
        )
        coordinator = coordinator_mod.TigoCoordinator(MagicMock(), entry)
        disc_ts = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
        coordinator.state.last_discovery_update = disc_ts

        coordinator.client.async_fetch_device_info = AsyncMock()
        coordinator.async_add_listener(lambda: None, (Report.POWER,))
        samples = [
            {"vin": 41.0, "vout": 34.0, "iin": 8.0, "pin": 328.0},
            {"vin": 42.5, "vout": 35.0, "iin": 8.5, "pin": 361.25},
        ]
        with patch.object(
            coordinator.client.transport,
            "power_report",
            AsyncMock(side_effect=[{mac: samples[0]}, {mac: samples[1]}]),
        ) as fetch_report:
            await coordinator._async_update_data()
            module = coordinator.state.modules[mac]
            self.assertEqual(module.vin, 41.0)
            self.assertEqual(coordinator.state.last_discovery_update, disc_ts)

            await coordinator._async_update_data()

        module = coordinator.state.modules[mac]
        self.assertEqual(module.vin, 42.5)
        self.assertEqual(module.vout, 35.0)
        self.assertEqual(module.iin, 8.5)
        self.assertEqual(module.pin, 361.25)
        self.assertEqual(coordinator.state.last_discovery_update, disc_ts)
        self.assertIsInstance(coordinator.client, CcaWebClient)
        self.assertEqual(fetch_report.await_count, 2)
        coordinator.client.async_fetch_device_info.assert_awaited_with(coordinator.state)

    async def test_discovery_snapshot_age_and_telemetry_refresh(self) -> None:
        """Only returned panel snapshots update timestamp; status-only polls do not overwrite panel values."""
        mac = "04C05B4000000001"
        module = {"mac": mac, "V": "38.5", "I": "8.0", "P": "308.0"}
        responses = iter(
            [
                {"code": 0, "last_update": 10, "modules": [module]},
                {"code": 0, "last_update": 70, "modules": [module]},
                {"code": 0, "state": 1, "last_update": 0},
                {"code": 2},
                {
                    "code": 0,
                    "last_update": 0,
                    "modules": [{**module, "V": 30.0, "P": 240.0}],
                },
                {"code": 0, "last_update": 0, "modules": []},
            ]
        )
        state = CcaSystemData(serial="04C05B905400")

        panel = Ts4ModuleData(mac=mac, label="A1", vin=41.0, pin=320.0)
        state.modules[mac] = panel
        client = CcaWebClient(MagicMock(), "http://cca.local")
        client.async_get_device_info = AsyncMock(return_value={})
        client._command = AsyncMock(side_effect=responses)
        base_now = datetime(2026, 12, 13, 12, 1, 0, tzinfo=UTC)
        expected_timestamps = [
            base_now - timedelta(seconds=10),
            base_now - timedelta(seconds=10),
            base_now - timedelta(seconds=10),
            base_now - timedelta(seconds=10),
            base_now + timedelta(seconds=240),
            base_now + timedelta(seconds=300),
        ]
        for idx, expected_ts in enumerate(expected_timestamps):
            fake_now = base_now + timedelta(seconds=60 * idx)
            with patch(
                "custom_components.tigo_cca.models.datetime",
                wraps=datetime,
            ) as mock_dt:
                mock_dt.now.return_value = fake_now
                await client.async_fetch_discovery(state)
            self.assertEqual(state.last_discovery_update, expected_ts)
            self.assertIs(state.modules[mac], panel)
            self.assertEqual((panel.vin, panel.pin), (41.0, 320.0))

    def test_energy_does_not_integrate_stale_snapshots(self) -> None:
        """Keep last-known panel readings without counting stale intervals as production."""
        entry = MagicMock(
            unique_id="04C05B905400",
            data={CONF_WEB_ORIGIN: "http://cca.local"},
        )
        coord = coordinator_mod.TigoCoordinator(MagicMock(), entry)
        panel = Ts4ModuleData(mac="04C05B4000000001", label="A1", pin=200.0)
        coord.state.modules[panel.mac] = panel

        def apply(now, age):
            coord._apply_report({panel.mac: {"pin": 200, "age": age}}, now)

        apply(0, 0)
        apply(60, 0)
        energy = panel.pout / 60000
        self.assertAlmostEqual(coord.state.total_energy_kwh, energy)
        apply(300, 300)
        self.assertIsNone(panel.pin)
        apply(360, None)
        apply(420, 0)
        self.assertAlmostEqual(coord.state.total_energy_kwh, energy)
        apply(480, 0)
        self.assertAlmostEqual(coord.state.total_energy_kwh, 2 * energy)

    def test_module_and_tap_energy_preserve_attribution_across_gateway_move(self) -> None:
        entry = MagicMock(
            unique_id="04C05B8078F5",
            entry_id="entry-energy",
            data={CONF_WEB_ORIGIN: "http://cca.local"},
        )
        coord = coordinator_mod.TigoCoordinator(MagicMock(), entry)
        tap_a = TapGatewayData(mac="04C05B300000C153")
        tap_b = TapGatewayData(mac="04C05B300000C154")
        coord.state.taps = {tap_a.mac: tap_a, tap_b.mac: tap_b}
        panel_a = Ts4ModuleData(
            mac="04C05B4000000001", label="A1", gateway_mac=tap_a.mac
        )
        panel_b = Ts4ModuleData(
            mac="04C05B4000000002", label="A2", gateway_mac=tap_b.mac
        )
        coord.state.modules = {panel_a.mac: panel_a, panel_b.mac: panel_b}
        sample = {
            panel_a.mac: {"vin": 40, "vout": 35, "iin": 10, "pin": 400, "age": 0},
            panel_b.mac: {"vin": 40, "vout": 35, "iin": 10, "pin": 400, "age": 0},
        }

        coord._apply_report(sample, 0)
        coord._apply_report(sample, 60)
        one_interval = panel_a.pout * 60 / 3_600_000
        self.assertAlmostEqual(panel_a.energy_kwh, one_interval, places=9)
        self.assertAlmostEqual(tap_a.energy_kwh, one_interval, places=9)
        self.assertAlmostEqual(tap_b.energy_kwh, one_interval, places=9)
        self.assertAlmostEqual(tap_a.recovered_power, panel_a.recovered_power, places=0)
        self.assertAlmostEqual(tap_a.recovered_energy_kwh, panel_a.recovered_energy_kwh)

        coord._apply_mesh_nodes(
            {
                panel_a.mac: {
                    "label": "B1",
                    "barcode": "SERIAL-A1",
                    "gateway_mac": tap_b.mac,
                    "nwid": "00A1",
                    "parent_nwid": "1201",
                    "traceroute": "1201>00A1",
                },
                panel_b.mac: {
                    "label": "A2",
                    "gateway_mac": tap_b.mac,
                    "nwid": "00A2",
                    "parent_nwid": "1201",
                    "traceroute": "1201>00A2",
                },
            }
        )
        self.assertIs(coord.state.modules[panel_a.mac], panel_a)
        self.assertEqual(panel_a.gateway_mac, tap_b.mac)
        self.assertEqual(panel_a.label, "B1")
        self.assertEqual(panel_a.barcode, "SERIAL-A1")
        self.assertEqual(panel_a.parent_mac, tap_b.mac)
        coord._apply_report(sample, 120)
        self.assertAlmostEqual(panel_a.energy_kwh, 2 * one_interval, places=9)
        self.assertAlmostEqual(tap_a.energy_kwh, one_interval, places=9)
        self.assertAlmostEqual(tap_b.energy_kwh, 2 * one_interval, places=9)

        coord._apply_report(sample, 180)
        self.assertAlmostEqual(tap_a.energy_kwh, one_interval, places=9)
        self.assertAlmostEqual(tap_b.energy_kwh, 4 * one_interval, places=9)
        coord._apply_report(
            {
                panel_a.mac: {"pin": 400, "age": 300},
                panel_b.mac: sample[panel_b.mac],
            },
            240,
        )
        coord._apply_report(sample, 300)
        self.assertAlmostEqual(panel_a.energy_kwh, 3 * one_interval, places=9)
        self.assertAlmostEqual(tap_a.energy_kwh, one_interval, places=9)

    def test_nodes_metadata_updates_identity_and_scoped_parent(self) -> None:
        entry = MagicMock(
            unique_id="04C05B8078F5",
            entry_id="entry-mesh",
            data={CONF_WEB_ORIGIN: "http://cca.local"},
        )
        coord = coordinator_mod.TigoCoordinator(MagicMock(), entry)
        registry = MagicMock()
        with patch(
            "custom_components.tigo_cca.coordinator.async_get_device_registry",
            return_value=registry,
        ):
            coord._apply_mesh_nodes(
                {
                    "04C05B4000000001": {
                        "label": "A1",
                        "barcode": "SERIAL-A1",
                        "gateway_mac": "04C05B300000C153",
                        "nwid": "00A1",
                        "parent_nwid": "1201",
                        "traceroute": "1201>00A1",
                    },
                    "04C05B4000000002": {
                        "label": "A2",
                        "barcode": "SERIAL-A2",
                        "gateway_mac": "04C05B300000C153",
                        "nwid": "00A2",
                        "parent_nwid": "00A1",
                        "traceroute": "1201>00A1>00A2",
                    },
                    "04C05B4000000003": {
                        "label": "B1",
                        "barcode": "SERIAL-B1",
                        "gateway_mac": "04C05B300000C154",
                        "nwid": "00A1",
                        "parent_nwid": "1202",
                        "traceroute": "1202>00A1",
                    },
                }
            )
            coord._async_update_module_devices()

        parent = coord.state.modules["04C05B4000000001"]
        child = coord.state.modules["04C05B4000000002"]
        other_gateway_panel = coord.state.modules["04C05B4000000003"]
        self.assertEqual(parent.parent_mac, "04C05B300000C153")
        self.assertEqual(child.parent_mac, parent.mac)
        self.assertEqual(other_gateway_panel.parent_mac, "04C05B300000C154")

        desc = next(d for d in sensor.TS4_SENSORS if d.key == "vin")
        entity = sensor.TigoTs4Sensor(coord, child.mac, desc)
        info = entity.device_info
        self.assertEqual(entity._attr_unique_id, f"ts4_{child.mac}_vin")
        self.assertEqual(info.identifiers, {(DOMAIN, child.mac)})
        self.assertEqual(
            info.via_device_id, f"dev_id_entry-mesh_{parent.mac}"
        )
        self.assertEqual(info.serial_number, "SERIAL-A2")
        self.assertEqual(registry.async_get_or_create.call_count, 3)
        self.assertNotIn(
            "name_by_user",
            registry.async_get_or_create.call_args.kwargs,
        )

        # Unchanged hourly Nodes poll skips redundant registry writes
        with patch(
            "custom_components.tigo_cca.coordinator.async_get_device_registry",
            return_value=registry,
        ):
            coord._apply_mesh_nodes(
                {
                    "04C05B4000000002": {
                        "label": "A2",
                        "barcode": "SERIAL-A2",
                        "gateway_mac": "04C05B300000C153",
                        "nwid": "00A2",
                        "parent_nwid": "00A1",
                        "traceroute": "1201>00A1>00A2",
                    },
                    "04C05B4000000001": {
                        "label": "A1",
                        "barcode": "SERIAL-A1",
                        "gateway_mac": "04C05B300000C153",
                        "nwid": "00A1",
                        "parent_nwid": "1201",
                        "traceroute": "1201>00A1",
                    },
                }
            )
            coord._async_update_module_devices()
        self.assertEqual(registry.async_get_or_create.call_count, 3)

        # Unreported ParN on sleeping nodes falls back to the serving TAP gateway
        with patch(
            "custom_components.tigo_cca.coordinator.async_get_device_registry",
            return_value=registry,
        ):
            coord._apply_mesh_nodes(
                {
                    "04C05B4000000002": {
                        "label": "A2",
                        "barcode": "SERIAL-A2",
                        "gateway_mac": "04C05B300000C153",
                        "nwid": None,
                        "parent_nwid": None,
                        "traceroute": "A2 [Parent-Unreported]",
                    }
                }
            )
            coord._async_update_module_devices()
        self.assertEqual(child.parent_mac, "04C05B300000C153")
        self.assertEqual(registry.async_get_or_create.call_count, 4)

    async def test_nodes_refresh_is_hourly_and_does_not_block_power(self) -> None:
        entry = MagicMock(
            unique_id="04C05B8078F5",
            data={CONF_WEB_ORIGIN: "http://cca.local"},
        )
        coord = coordinator_mod.TigoCoordinator(MagicMock(), entry)
        coord.client.async_fetch_device_info = AsyncMock()
        coord.client.async_fetch_discovery = AsyncMock()
        coord.register_new_modules_callback(lambda _: None)
        coord.async_add_listener(lambda: None, (Report.POWER, Report.MODULE_VERSIONS))
        coord.async_add_listener(lambda: None, (Report.LED,))
        coord.client.transport.mesh_nodes = AsyncMock(
            side_effect=[coordinator_mod.PowerReportError("nodes offline"), {}, {}]
        )
        coord.client.transport.mesh_sysconfig = AsyncMock(return_value={})
        coord.client.transport.version_cache = AsyncMock(return_value={})
        coord.client.transport.gateway_versions = AsyncMock(return_value={})
        coord.client._command = AsyncMock(return_value={})
        coord.client.transport.power_report = AsyncMock(return_value={})

        clock = types.SimpleNamespace(
            monotonic=MagicMock(side_effect=[1000, 1000, 1060, 1060, 4600, 4600])
        )
        with patch.object(coordinator_mod, "time", clock):
            await coord._async_update_data()
            await coord._async_update_data()
            await coord._async_update_data()

        self.assertEqual(coord.client.transport.mesh_nodes.await_count, 2)
        self.assertEqual(coord.client.transport.version_cache.await_count, 2)
        self.assertEqual(coord.client.async_fetch_discovery.await_count, 2)
        self.assertEqual(coord.client._command.await_count, 2)
        coord.client._command.assert_awaited_with("GET_LED_STATUS")
        self.assertEqual(coord.client.transport.power_report.await_count, 3)

    async def test_entity_setup_and_device_hierarchy(self) -> None:
        """Verify enabled sensor metadata and TAP/TS4 device hierarchy."""
        added_default: list = []
        fake_coord = MagicMock()
        fake_coord.hub_id = "04C05B8078F5"
        fake_coord.config_entry.entry_id = "entry_abc"
        fake_coord.state = CcaSystemData(
            serial="04C05B8078F5",
            taps={"04C05B300000C153": TapGatewayData(mac="04C05B300000C153")},
            modules={
                "04C05B4000000001": Ts4ModuleData(
                    mac="04C05B4000000001",
                    label="A1",
                    gateway_mac="04C05B300000C153",
                    vin=38.5,
                    traceroute="1201>00A1",
                )
            },
        )
        fake_coord.register_new_taps_callback = lambda cb: (
            cb(["04C05B300000C153"]) or (lambda: None)
        )
        fake_coord.register_new_modules_callback = lambda cb: (
            cb(["04C05B4000000001"]) or (lambda: None)
        )
        fake_entry = MagicMock()
        fake_entry.runtime_data = fake_coord

        await sensor.async_setup_entry(
            MagicMock(), fake_entry, lambda ents: added_default.extend(list(ents))
        )
        default_keys = {e.entity_description.key for e in added_default}
        self.assertTrue(
            {
                "vin",
                "vout",
                "iin",
                "iout",
                "pin",
                "pout",
                "temp",
                "energy_kwh",
                "ts4_recovered_energy_kwh",
                "serial_number",
                "traceroute",
                "last_discovery_update",
                "last_web_report_update",
                "cellular_carrier",
                "cellular_signal",
            }
            <= default_keys
        )
        self.assertNotIn("base_memory", default_keys)
        vin_ent = next(e for e in added_default if e.entity_description.key == "vin")
        self.assertEqual(vin_ent.native_value, 38.5)
        self.assertFalse(vin_ent.entity_description.entity_registry_enabled_default)
        trace_ent = next(
            e for e in added_default if e.entity_description.key == "traceroute"
        )
        self.assertEqual(trace_ent.native_value, "1201>00A1")
        disc_ts_ent = next(
            e
            for e in added_default
            if e.entity_description.key == "last_discovery_update"
        )
        self.assertFalse(disc_ts_ent.entity_description.entity_registry_enabled_default)

        tap_ent = next(e for e in added_default if isinstance(e, sensor.TigoTapSensor))
        ts4_ent = next(e for e in added_default if isinstance(e, sensor.TigoTs4Sensor))
        self.assertEqual(
            tap_ent.device_info.via_device_id,
            "dev_id_entry_abc_04C05B8078F5",
        )
        self.assertEqual(
            ts4_ent.device_info.via_device_id,
            "dev_id_entry_abc_04C05B300000C153",
        )

    async def test_diagnostics_redaction_and_stale_device_removal(self) -> None:
        """Verify config/device diagnostics MAC redaction, datetime serialization, and stale device removal."""
        mod = Ts4ModuleData(
            mac="04C05B4000000001",
            label="A1",
            barcode="SERIAL-TS4-1",
            vin=40.0,
            vout=35.0,
            iin=10.0,
            pin=400.0,
        )
        state = CcaSystemData(
            serial="04C05B8078F5",
            last_web_report_update=datetime(2026, 12, 13, 12, 0, tzinfo=UTC),
            taps={"04C05B300000C153": TapGatewayData(mac="04C05B300000C153")},
            modules={mod.mac: mod},
        )
        fake_coord = MagicMock()
        fake_coord.state = state
        fake_entry = MagicMock()
        fake_entry.runtime_data = fake_coord
        fake_entry.as_dict.return_value = {
            "entry_id": "123",
            "data": {
                CONF_WEB_ORIGIN: "http://192.168.1.50",
                CONF_WEB_USERNAME: "operator",
                CONF_WEB_PASSWORD: "WebSecretPassword",
                CONF_POWERSETS_PASSWORD: "PowerSetsSecretPassword",
            },
            "unique_id": "04C05B8078F5",
            "title": "Tigo CCA 04C05B8078F5",
        }

        entry_diag = await diagnostics.async_get_config_entry_diagnostics(
            MagicMock(), fake_entry
        )
        json.dumps(entry_diag)
        self.assertEqual(entry_diag["entry"]["data"][CONF_WEB_ORIGIN], "**REDACTED**")
        self.assertEqual(entry_diag["entry"]["data"][CONF_WEB_USERNAME], "**REDACTED**")
        self.assertEqual(entry_diag["entry"]["data"][CONF_WEB_PASSWORD], "**REDACTED**")
        self.assertEqual(
            entry_diag["entry"]["data"][CONF_POWERSETS_PASSWORD], "**REDACTED**"
        )
        self.assertEqual(entry_diag["entry"]["unique_id"], "**REDACTED**")
        self.assertEqual(entry_diag["entry"]["title"], "**REDACTED**")
        self.assertEqual(
            entry_diag["state"]["last_web_report_update"],
            "2026-12-13T12:00:00+00:00",
        )
        self.assertIn("tap_1", entry_diag["state"]["taps"])
        self.assertIn("module_1", entry_diag["state"]["modules"])
        self.assertNotIn(mod.mac, entry_diag["state"]["modules"])
        self.assertNotIn("_cache_sig", entry_diag["state"]["modules"]["module_1"])
        self.assertEqual(
            entry_diag["state"]["modules"]["module_1"]["mac"], "**REDACTED**"
        )
        self.assertEqual(
            entry_diag["state"]["modules"]["module_1"]["barcode"], "**REDACTED**"
        )

        ts4_dev = MagicMock()
        ts4_dev.identifiers = {(DOMAIN, mod.mac)}
        dev_diag = await diagnostics.async_get_device_diagnostics(
            MagicMock(), fake_entry, ts4_dev
        )
        self.assertEqual(dev_diag["device_type"], "ts4")
        self.assertNotIn("serial_number", dev_diag)
        self.assertEqual(dev_diag["module"]["barcode"], "**REDACTED**")
        self.assertIsNone(dev_diag["module"]["parent_mac"])
        self.assertEqual(dev_diag["derived"]["recovered_power"], 44.05)

        self.assertFalse(
            await async_remove_config_entry_device(MagicMock(), fake_entry, ts4_dev)
        )
        state._inventory_received = True
        state._active_modules = {"04C05B4000000002"}
        filtered_diag = await diagnostics.async_get_config_entry_diagnostics(
            MagicMock(), fake_entry
        )
        self.assertEqual(filtered_diag["state"]["modules"], {})
        self.assertTrue(
            await async_remove_config_entry_device(MagicMock(), fake_entry, ts4_dev)
        )
        stale_dev = MagicMock()
        stale_dev.identifiers = {(DOMAIN, "04C05B4000DEAD99")}
        self.assertTrue(
            await async_remove_config_entry_device(MagicMock(), fake_entry, stale_dev)
        )

    async def test_restore_sensor_energy_persistence(self) -> None:
        """Verify TigoCcaSensor restores cumulative energy before writing initial HA state."""
        fake_coord = MagicMock()
        fake_coord.hub_id = "04C05B8078F5"
        fake_coord.state = CcaSystemData(serial="04C05B8078F5", total_energy_kwh=200.0)
        energy_desc = next(d for d in sensor.CCA_SENSORS if d.key == "total_energy_kwh")
        ent = sensor.TigoCcaEnergySensor(fake_coord, energy_desc)
        ent.async_get_last_sensor_data = AsyncMock(
            return_value=MagicMock(native_value=145.6789)
        )
        await ent.async_added_to_hass()
        self.assertEqual(fake_coord.state.total_energy_kwh, 345.6789)
        self.assertEqual(ent.native_value, 345.6789)
        await ent.async_added_to_hass()
        self.assertEqual(fake_coord.state.total_energy_kwh, 345.6789)

        tap = TapGatewayData(mac="04C05B300000C153", energy_kwh=0.25)
        module = Ts4ModuleData(
            mac="04C05B4000000001", label="A1", energy_kwh=0.5
        )
        fake_coord.state.taps = {tap.mac: tap}
        fake_coord.state.modules = {module.mac: module}
        tap_desc = next(d for d in sensor.TAP_SENSORS if d.key == "energy_kwh")
        tap_entity = sensor.TigoTapEnergySensor(fake_coord, tap.mac, tap_desc)
        tap_entity.async_get_last_sensor_data = AsyncMock(
            return_value=MagicMock(native_value=12.0)
        )
        await tap_entity.async_added_to_hass()
        self.assertEqual(tap.energy_kwh, 12.25)
        await tap_entity.async_added_to_hass()
        self.assertEqual(tap.energy_kwh, 12.25)

        ts4_desc = next(d for d in sensor.TS4_SENSORS if d.key == "energy_kwh")
        ts4_entity = sensor.TigoTs4EnergySensor(fake_coord, module.mac, ts4_desc)
        ts4_entity.async_get_last_sensor_data = AsyncMock(
            return_value=MagicMock(native_value=40.0)
        )
        await ts4_entity.async_added_to_hass()
        self.assertEqual(module.energy_kwh, 40.5)
        await ts4_entity.async_added_to_hass()
        self.assertEqual(module.energy_kwh, 40.5)

    async def test_ssh_switch_confirms_service_state(self) -> None:
        entry = MagicMock(
            unique_id="04C05B8078F5",
            data={
                CONF_WEB_ORIGIN: "https://cca.local",
                CONF_WEB_USERNAME: "operator",
                CONF_WEB_PASSWORD: "secret",
                CONF_INSTALLER_ACCESS: True,
            },
        )
        coord = coordinator_mod.TigoCoordinator(MagicMock(), entry)
        coord.async_update_listeners = MagicMock()
        ssh_desc = next(d for d in switch.CCA_SWITCHES if d.key == "ssh_access")
        entity = switch.TigoCcaSwitch(coord, ssh_desc)
        self.assertEqual(entity._attr_unique_id, "04C05B8078F5_ssh_access")
        transport = coord.client.transport
        transport._request = AsyncMock(return_value='{"enabled": true}')
        with self.assertRaises(_FakeHomeAssistantError):
            await entity.async_turn_on()
        transport._request.assert_not_awaited()
        coord.ssh_management = True
        await entity.async_turn_on()
        self.assertTrue(entity.is_on)
        transport._request.assert_awaited_once_with(
            "PUT", "/management/ssh", json={"enabled": True}
        )
        with self.assertRaises(_FakeHomeAssistantError) as err:
            await entity.async_turn_off()
        self.assertEqual(err.exception.kwargs["translation_key"], "ssh_cannot_disable")
        self.assertTrue(entity.is_on)
        transport._request.assert_awaited_once()

        coord.client.async_fetch_device_info = AsyncMock()
        await entity.async_added_to_hass()
        transport._request = AsyncMock(return_value='{"enabled": false}')
        await coord._async_update_data()
        self.assertFalse(entity.is_on)
        transport._request.assert_awaited_once_with("GET", "/management/ssh")

        transport._request = AsyncMock(side_effect=coordinator_mod.PowerReportError("offline"))
        await coord._async_update_data()
        self.assertIsNone(entity.is_on)

    async def test_reconfigure_preserves_ble_address_and_serial(self) -> None:
        flow = config_flow.TigoCcaConfigFlow()
        existing_entry = MagicMock(
            data={
                CONF_WEB_ORIGIN: "http://192.168.1.50",
                CONF_ADDRESS: "04:C0:5B:80:78:F6",
                CONF_SERIAL: "04C05B8078F5",
                CONF_DIAG_INTERVAL: 3600,
                CONF_DISABLE_CLOUD: False,
                CONF_INSTALLER_ACCESS: False,
                CONF_SSH_MANAGEMENT: False,
            },
        )
        flow._get_reconfigure_entry = MagicMock(return_value=existing_entry)
        with (
            patch.object(
                CcaWebClient,
                "async_get_device_info",
                AsyncMock(return_value={"serial": "04C05B8078F5"}),
            ),
            patch.object(CcaWebClient, "_command", AsyncMock()) as command,
        ):
            form = await flow.async_step_reconfigure()
            payload = form["data_schema"]({CONF_WEB_ORIGIN: "http://cca.local"})
            result = await flow.async_step_reconfigure(payload)
        self.assertEqual(result["type"], "abort")
        data = result["data_updates"]
        self.assertIsNone(data[CONF_WEB_PASSWORD])
        self.assertEqual(data[CONF_ADDRESS], "04:C0:5B:80:78:F6")
        self.assertEqual(data[CONF_SERIAL], existing_entry.data[CONF_SERIAL])
        command.assert_not_awaited()

    async def test_cloud_upload_switch_and_config_flow_over_http(self) -> None:
        """Verify native cloud setting changes, error handling, and persistence."""
        raw_calls: list[dict] = []
        next_code = 0

        async def _fake_http(path: str, params: dict) -> str:
            self.assertEqual(path, "/cgi-bin/mobile_api")
            raw_calls.append(dict(params))
            if params["cmd"] == "DEVICE_INFO":
                return json.dumps({"code": 0, "uts": 1000, "serial": "04C05B8078F5"})
            return json.dumps({"code": next_code, "msg": "status"})

        with patch(
            "custom_components.tigo_cca.web_report.CcaHttpTransport.get",
            AsyncMock(side_effect=_fake_http),
        ):
            client = CcaWebClient(MagicMock(), "http://cca.local")

            # 1. Disable cloud uploads -> SET_DCID_CONFIGS host=127.0.0.1
            await client.async_set_cloud_upload(False)
            self.assertEqual(raw_calls[-1]["cmd"], "SET_DCID_CONFIGS")
            self.assertEqual(raw_calls[-1]["host"], DISABLED_CLOUD_HOST)
            self.assertEqual(DISABLED_CLOUD_HOST, "127.0.0.1")

            # 2. Re-enable cloud uploads even when DCID daemon is stopped (code=4 after dcid.ini saved)
            next_code = 4
            await client.async_set_cloud_upload(True)
            self.assertEqual(raw_calls[-1]["cmd"], "SET_DCID_CONFIGS")
            self.assertEqual(raw_calls[-1]["host"], DEFAULT_CLOUD_HOST)
            self.assertEqual(DEFAULT_CLOUD_HOST, "datacenter.tigoenergy.com")

            # 3. Save failure (code=3) still raises TigoError, and invalid host characters are rejected
            next_code = 3
            with self.assertRaises(TigoError):
                await client.async_set_cloud_upload(False)
            with self.assertRaises(TigoError):
                await client.async_set_datacenter_host("bad host; rm")

            # 4. Switch entity toggles cloud_upload_enabled and persists CONF_DISABLE_CLOUD
            next_code = 0
            hass = MagicMock()
            entry = MagicMock()
            entry.unique_id = "04C05B8078F5"
            entry.data = {
                CONF_WEB_ORIGIN: "http://cca.local",
                CONF_ADDRESS: "04:C0:5B:80:78:F6",
                CONF_SERIAL: "04C05B8078F5",
                CONF_DIAG_INTERVAL: 3600,
                CONF_DISABLE_CLOUD: False,
                CONF_INSTALLER_ACCESS: True,
            }
            coord = coordinator_mod.TigoCoordinator(hass, entry)
            coord.client = client
            coord.async_update_listeners = MagicMock()

            cloud_desc = next(d for d in switch.CCA_SWITCHES if d.key == "cloud_upload")
            cloud_ent = switch.TigoCcaSwitch(coord, cloud_desc)
            self.assertTrue(cloud_ent.is_on)

            await cloud_ent.async_turn_off()
            self.assertFalse(cloud_ent.is_on)
            self.assertEqual(raw_calls[-1]["host"], "127.0.0.1")
            self.assertTrue(
                hass.config_entries.async_update_entry.call_args.kwargs["data"][
                    CONF_DISABLE_CLOUD
                ]
            )

            entry.data[CONF_DISABLE_CLOUD] = True
            await cloud_ent.async_turn_on()
            self.assertTrue(cloud_ent.is_on)
            self.assertEqual(raw_calls[-1]["host"], "datacenter.tigoenergy.com")
            self.assertFalse(
                hass.config_entries.async_update_entry.call_args.kwargs["data"][
                    CONF_DISABLE_CLOUD
                ]
            )

            # 5. Setup and reconfigure apply an explicit change over HTTP.
            flow = config_flow.TigoCcaConfigFlow()
            res_setup = await flow.async_step_user(
                {
                    CONF_WEB_ORIGIN: "http://cca.local",
                    CONF_DIAG_INTERVAL: "3600",
                    CONF_DISABLE_CLOUD: True,
                }
            )
            self.assertEqual(res_setup["type"], "create_entry")
            self.assertTrue(res_setup["data"][CONF_DISABLE_CLOUD])
            self.assertEqual(raw_calls[-1]["host"], "127.0.0.1")

            fake_entry = MagicMock()
            fake_entry.data = {
                CONF_WEB_ORIGIN: "http://cca.local",
                CONF_ADDRESS: "04:C0:5B:80:78:F6",
                CONF_SERIAL: "04C05B8078F5",
                CONF_DIAG_INTERVAL: 3600,
                CONF_DISABLE_CLOUD: True,
                CONF_INSTALLER_ACCESS: True,
            }
            fake_entry.runtime_data = coord
            flow._get_reconfigure_entry = MagicMock(return_value=fake_entry)

            reconf_form = await flow.async_step_reconfigure()
            reconf_input = reconf_form["data_schema"](
                {
                    CONF_WEB_ORIGIN: "http://cca.local",
                    CONF_DIAG_INTERVAL: "3600",
                    CONF_DISABLE_CLOUD: False,
                    CONF_INSTALLER_ACCESS: True,
                }
            )
            res_reconf = await flow.async_step_reconfigure(reconf_input)
            self.assertEqual(res_reconf["type"], "abort")
            self.assertFalse(res_reconf["data_updates"][CONF_DISABLE_CLOUD])
            self.assertEqual(raw_calls[-1]["host"], "datacenter.tigoenergy.com")

    async def test_bluetooth_discovery_address_hint(self) -> None:
        """BLE discovery stays nonblocking in background and queries BLE IP hint on user confirm."""
        dummy_adv = MagicMock()
        dummy_adv.name = "CCA"
        dummy_adv.address = "04:C0:5B:80:78:F6"
        dummy_adv.device = MagicMock(address="04:C0:5B:80:78:F6")
        dummy_adv.rssi = -40
        dummy_adv.manufacturer_data = {17001: bytes.fromhex("5469676f4343")}
        dummy_adv.service_data = {}
        dummy_adv.service_uuids = []
        dummy_adv.connectable = True

        # Already-configured entry with +1 BLE address aborts immediately without duplicate card
        dup_flow = config_flow.TigoCcaConfigFlow()
        dup_entry = MagicMock(
            unique_id="04C05B8078F5",
            data={CONF_ADDRESS: "04:C0:5B:80:78:F6"},
        )
        dup_flow._async_current_entries = MagicMock(return_value=[dup_entry])
        dup_res = await dup_flow.async_step_bluetooth(dummy_adv)
        self.assertEqual(dup_res, {"type": "abort", "reason": "already_configured"})

        with patch.object(
            sys.modules["bleak_retry_connector"],
            "establish_connection",
            AsyncMock(),
        ) as establish:
            flow = config_flow.TigoCcaConfigFlow()
            flow._abort_if_unique_id_configured = MagicMock()
            confirm_form = await flow.async_step_bluetooth(dummy_adv)
            self.assertEqual(confirm_form["step_id"], "bluetooth_confirm")
            self.assertEqual(flow.unique_id, "04C05B8078F6")
            flow._abort_if_unique_id_configured.assert_called_once_with(
                updates={CONF_ADDRESS: "04:C0:5B:80:78:F6"}
            )
            establish.assert_not_awaited()

            with (
                patch.object(
                    TigoCcaClient,
                    "async_get_device_info",
                    AsyncMock(return_value={"serial": "04C05B8078F5", "uts": 42}),
                ) as ble_dev_info,
                patch.object(
                    TigoCcaClient,
                    "async_get_network_info",
                    AsyncMock(
                        return_value={
                            "code": 0,
                            "ip": "192.168.1.50",
                            "dev": "eth0",
                            "mac": "04:C0:5B:80:78:F5",
                        }
                    ),
                ) as ble_net_info,
            ):
                establish.return_value = _make_default_ble_mock()
                user_form = await flow.async_step_bluetooth_confirm({})
                ble_dev_info.assert_awaited_once()
                ble_net_info.assert_awaited_once()

            self.assertEqual(user_form["step_id"], "user")
            self.assertEqual(flow.unique_id, "04C05B8078F5")
            validated = user_form["data_schema"](
                {
                    CONF_DIAG_INTERVAL: "3600",
                    CONF_DISABLE_CLOUD: False,
                    CONF_INSTALLER_ACCESS: False,
                }
            )
            self.assertEqual(validated[CONF_WEB_ORIGIN], "http://192.168.1.50")

            with patch.object(
                CcaWebClient,
                "async_get_device_info",
                AsyncMock(return_value={"serial": "04C05B8078F5"}),
            ):
                result = await flow.async_step_user(validated)
            self.assertEqual(result["type"], "create_entry")
            self.assertEqual(flow.unique_id, "04C05B8078F5")
            self.assertEqual(flow._abort_if_unique_id_configured.call_count, 3)

    def test_cal_string_model_and_traceroute_hops_decoding(self) -> None:
        """Verify TS4 calibration string decoding and meshdcd Traceroute hop counting."""
        self.assertEqual(
            parse_cal_string("!ESO080V700W-H462.20.21"),
            ("TS4-O (Optimization)", 80, 700),
        )
        self.assertEqual(
            parse_cal_string("!ESF-080V15A700W"),
            ("TS4-F (Fire Safety)", 80, 700),
        )
        self.assertEqual(parse_cal_string(None), ("TS4", None, None))
        mod = Ts4ModuleData(
            mac="04C05B40009F248C",
            label="A1",
            cal_string="!ESO080V700W-H462.20.21",
        )
        self.assertEqual(mod.model, "TS4-O (Optimization) 80V 700W")

        self.assertEqual(parse_traceroute_hops("A1 <--(195)-- 1201"), 1)
        self.assertEqual(
            parse_traceroute_hops("A2 <--(180)-- A1 <--(195)-- 1201"), 2
        )
        self.assertEqual(parse_traceroute_hops("1201>00A1>00A2"), 2)
        self.assertIsNone(parse_traceroute_hops("C1 [Parent-Unreported]"))
        self.assertIsNone(
            parse_traceroute_hops("A3 <--(180)-- 0005 [NWID-Unknown]")
        )
        self.assertIsNone(parse_traceroute_hops(None))

    def test_tap_device_model_from_firmware(self) -> None:
        tap_mac = "04C05B300000C153"
        coord = MagicMock(
            hub_id="04C05B8078F5", config_entry=MagicMock(entry_id="entry_tap")
        )
        for version, model in (
            (None, "TAP (Mgate)"),
            ("Mgate Version G8.51", "TAP (Mgate) - NXP JN5148"),
            ("Mgate Version G8.53", "TAP (Mgate) - NXP JN5148"),
            ("Mgate Version G8.65 - GW-H158.4.3S0.12", "TAP (Mgate) - NXP JN5148"),
            (
                "Mgate Version H1.0007 - GW-H158.7.10",
                "TAP (Mgate) - Silicon Labs EFR32MG21",
            ),
            ("Mgate Version H1.00070", "TAP (Mgate)"),
            ("Mgate Version G8.66", "TAP (Mgate)"),
            ("Mgate Version H1.05", "TAP (Mgate)"),
            ("Mgate Version G8.66 - Silicon Air 2", "TAP (Mgate) - NXP JN5148"),
            ("Mgate Version H1.0008 - nxp jn5189", "TAP (Mgate) - NXP JN5189"),
            ("Mgate Version H1.0008 - JN51890", "TAP (Mgate)"),
        ):
            with self.subTest(version=version):
                tap = TapGatewayData(mac=tap_mac, version=version)
                info = coordinator_mod.build_tap_device_kwargs(coord, tap_mac, tap)
                self.assertEqual(info.model, model)

    def test_tap_firmware_with_literal_carriage_return_escapes(self) -> None:
        from custom_components.tigo_cca.web_report import parse_gateway_versions

        html = r"""
            <table>
              <tr><th>Gateway MAC</th><th>Gateway Version String</th></tr>
              <tr><td>04C05B300000C153</td>
                  <td>\rMgate Version H1.0007\rApr 22 2025\r15:28:25\rGW-H158.7.10\r</td></tr>
              <tr><td>04C05B300000C154</td><td> \r </td></tr>
            </table>
        """
        self.assertEqual(
            parse_gateway_versions(html),
            {
                "04C05B300000C153": {
                    "version": "Mgate Version H1.0007 - Apr 22 2025 - 15:28:25 - GW-H158.7.10"
                },
                "04C05B300000C154": {"version": None},
            },
        )

    async def test_tap_and_ts4_cgi_parsers_and_device_version_metadata(self) -> None:
        """Verify TAP/TS4 CGI table parsers, sensors, and sw_version/model device metadata."""
        tap_mac = "04C05B300000C153"
        ts4_mac = "04C05B40009F248C"
        tap_firmware = " \rMgate Version G8.65\rMay  9 2025\r13:52:34\rGW-H158.4.3S0.12\r "
        pages = {
            "/cgi-bin/meshnodes?api=/cgi-bin/mobile_api": f"""
                <table>
                  <tr><th>Node MAC</th><th>Barcode</th><th>Label</th><th>Gateway MAC</th>
                      <th>Chan</th><th>NWID</th><th>ParN</th><th>Traceroute</th></tr>
                  <tr><td>{ts4_mac}</td><td>4-9F248CM</td><td>A1</td><td>{tap_mac}</td>
                      <td>18</td><td>0002</td><td>1201</td>
                      <td>A1 &lt;--(204)-- B1 &lt;--(210)-- 1201</td></tr>
                </table>
            """,
            "/cgi-bin/meshsysconfig?api=/cgi-bin/mobile_api": f"""
                <table>
                  <tr><th>Node MAC</th><th>Barcode</th><th>Label</th><th>Chan</th><th>MPPT</th><th>String</th></tr>
                  <tr><td>{ts4_mac}</td><td>4-9F248CM</td><td>A1</td><td>18</td><td>1</td><td>2</td></tr>
                </table>
            """,
            "/cgi-bin/meshversioncache?api=/cgi-bin/mobile_api": f"""
                <p>The table below is 3 days old!</p>
                <table>
                  <tr><th>Node MAC</th><th>Version String</th><th>CAL String</th></tr>
                  <tr><td>{ts4_mac}</td><td>Mnode Version H9.0012 (41)</td>
                      <td>!ESO080V700W-H462.20.21</td></tr>
                </table>
            """,
            "/cgi-bin/meshpermgatewayid?api=/cgi-bin/mobile_api": f"""
                <table>
                  <tr><th>Gateway MAC</th><th>ID</th><th>Gateway Version String</th></tr>
                  <tr><td>{tap_mac}</td><td>1201</td>
                      <td>{tap_firmware}</td></tr>
                </table>
            """,
            "/cgi-bin/meshgatewaycfg?api=/cgi-bin/mobile_api": f"""
                <table>
                  <tr><th>Gateway MAC</th><th>ShID</th><th>Active</th><th>Chan</th></tr>
                  <tr><td>{tap_mac}</td><td>1201</td><td>Verified</td><td>18</td></tr>
                </table>
            """,
            "/cgi-bin/meshgatewaydisc?api=/cgi-bin/mobile_api": f"""
                <table>
                  <tr><th>Gateway MAC</th><th>Discovery</th><th>Disc Type</th></tr>
                  <tr><td>{tap_mac}</td><td>Enabled</td><td>Traditional</td></tr>
                </table>
            """,
            "/cgi-bin/meshpvoff?api=/cgi-bin/mobile_api": f"""
                <table>
                  <tr><th>Gateway MAC</th><th>Chan</th><th>Desired</th><th>Actual</th></tr>
                  <tr><td>{tap_mac}</td><td>18</td><td>On</td><td>On</td></tr>
                </table>
            """,
            "/cgi-bin/meshnodesmrt?api=/cgi-bin/mobile_api": f"""
                <table>
                  <tr><th>Node MAC</th><th>Label</th><th>HwVout</th><th>AcLoss</th></tr>
                  <tr><td>{ts4_mac}</td><td>A1</td><td>52.50</td><td>Enabled</td></tr>
                </table>
            """,
            "/cgi-bin/lmudui?api=/cgi-bin/mobile_api": """
                <html><body>PV-OFF Control
                <form><INPUT TYPE="button" value="Turn Modules OFF" onClick="parent.location='/cgi-bin/lmudui?State=3'"></form>
                <img src="/images/green-on.gif" alt="LEDoff" />
                </body></html>
            """,
            "/cgi-bin/powersets?api=/cgi-bin/mobile_api": """
                <html><body>Power Production Settings
                <form method="post"><table>
                  <tr><td><strong>System set to enforce AcLoss ON</strong></td></tr>
                  <tr><td><input type="radio" name="VOL" value="0" checked="checked" />Leave this setting unchanged</td></tr>
                  <tr><td><input type="radio" name="VOL" value="1" />Set the Vout Limit at <input type="text" name="HWVOUT" value="52.50" /></td></tr>
                  <tr><td><input type="radio" name="ACL" value="1" checked="checked" />AC Loss rapid shutdown feature will be enabled</td></tr>
                </table></form></body></html>
            """,
            "/cgi-bin/meshdatapower?api=/cgi-bin/mobile_api": f"""
                <table>
                  <tr><th>Node MAC</th><th>Since Measured</th><th>Latency</th>
                      <th>Vin</th><th>Vout</th><th>Iin</th><th>Pin</th><th>Pwm</th><th>Temp</th><th>RSSI</th></tr>
                  <tr><td>{ts4_mac}</td><td>5 sec</td><td>1 sec 250000 us</td>
                      <td>41.5</td><td>36.0</td><td>8.0</td><td>332.0</td><td>210</td><td>40.0</td><td>198</td></tr>
                </table>
            """,
        }

        entry = MagicMock(
            entry_id="entry_meta",
            unique_id="04C05B8078F5",
            data={CONF_WEB_ORIGIN: "http://192.168.1.50"},
        )
        hass = MagicMock()
        dev_reg = MagicMock()
        with patch.object(
            coordinator_mod, "async_get_device_registry", return_value=dev_reg
        ):
            coord = coordinator_mod.TigoCoordinator(hass, entry)
            coord.client.async_fetch_device_info = AsyncMock()
            coord.client.async_fetch_discovery = AsyncMock()
            coord.state._active_taps = {tap_mac}
            coord.register_new_modules_callback(lambda _: None)
            coord.async_add_listener(lambda: None, (
                Report.POWER, Report.MODULE_VERSIONS, Report.GATEWAY_VERSIONS,
                Report.GATEWAY_CONFIG, Report.GATEWAY_DISCOVERY, Report.TAP_PV_OFF,
                Report.PV_OFF, Report.NODE_SETTINGS, Report.AC_LOSS, Report.VOUT_LIMIT,
            ))
            coord.client.transport._request = AsyncMock(
                side_effect=lambda method, path, **kw: pages[path]
            )
            await coord._async_update_data()

        self.assertFalse(coord.state.pv_off_active)
        self.assertTrue(coord.state.ac_loss_enabled)
        self.assertEqual(coord.state.hw_vout_limit, 52.5)

        added: list = []
        entry.runtime_data = coord
        await sensor.async_setup_entry(
            hass, entry, lambda ents: added.extend(list(ents))
        )
        tap_sensors = {
            e.entity_description.key: e
            for e in added
            if isinstance(e, sensor.TigoTapSensor)
        }
        ts4_sensors = {
            e.entity_description.key: e
            for e in added
            if isinstance(e, sensor.TigoTs4Sensor)
        }

        # TAP metadata & sensors
        tap_info = tap_sensors["channel"].device_info
        self.assertEqual(tap_info.name, "Tigo TAP 1201 (00C153)")
        self.assertEqual(tap_info.model, "TAP (Mgate) - NXP JN5148")
        self.assertEqual(
            tap_info.sw_version,
            "Mgate Version G8.65 - May 9 2025 - 13:52:34 - GW-H158.4.3S0.12",
        )
        self.assertEqual(tap_sensors["discovery_mode"].native_value, "Traditional")
        self.assertEqual(tap_sensors["channel"].native_value, 18)
        self.assertEqual(tap_sensors["active_status"].native_value, "Verified")
        self.assertEqual(tap_sensors["pv_off_state"].native_value, "Inactive")

        # TS4 metadata & sensors
        ts4_info = ts4_sensors["vin"].device_info
        self.assertEqual(ts4_info.name, "Tigo TS4 A1")
        self.assertEqual(ts4_info.sw_version, "Mnode Version H9.0012 (41)")
        self.assertEqual(ts4_info.model, "TS4-O (Optimization) 80V 700W")
        self.assertEqual(ts4_sensors["ac_loss"].native_value, "Enabled")
        self.assertEqual(
            ts4_sensors["cal_string"].native_value, "!ESO080V700W-H462.20.21"
        )
        self.assertEqual(ts4_sensors["latency"].native_value, 1.25)
        self.assertEqual(ts4_sensors["channel"].native_value, 18)
        self.assertEqual(ts4_sensors["hops"].native_value, 2)
        self.assertEqual(ts4_sensors["mppt"].native_value, "1")
        self.assertEqual(ts4_sensors["string_id"].native_value, "2")
        self.assertEqual(ts4_sensors["hw_vout_limit"].native_value, 52.5)

    async def test_pv_off_ac_loss_switches_and_hw_vout_limit_number(self) -> None:
        """Verify PV-OFF switch, AC Loss switch, and configurable Hardware Vout Limit number entity."""
        powersets_form_html = """
            <html><body>Power Production Settings
            <form method="post"><table>
              <tr><td><input type="radio" name="PIV" value="0" checked="checked" />Default</td></tr>
              <tr><td><input type="radio" name="PIV" value="3" />Leave this setting unchanged</td></tr>
              <tr><td><input type="radio" name="DIS" value="0" checked="checked" />Leave this setting unchanged</td></tr>
              <tr><td><input type="radio" name="BOV" value="0" checked="checked" />Leave this setting unchanged</td></tr>
              <tr><td><input type="radio" name="VOL" value="0" checked="checked" />Leave this setting unchanged</td></tr>
              <tr><td><input type="radio" name="VOL" value="1" />Set the Vout Limit at <input type="text" name="HWVOUT" value="50.00" /> V DC</td></tr>
              <tr><td><strong>System set to enforce AcLoss OFF</strong></td></tr>
              <tr><td><input type="radio" name="ACL" value="0" />AC Loss rapid shutdown feature will be system determined</td></tr>
              <tr><td><input type="radio" name="ACL" value="1" />AC Loss rapid shutdown feature will be enabled</td></tr>
              <tr><td><input type="radio" name="ACL" value="2" checked="checked" />AC Loss rapid shutdown feature will be disabled</td></tr>
              <tr><td>Password: <input type="password" name="PSWD" /></td></tr>
              <tr><td><input type="submit" name="SUBMIT" value="Save Changes" /></td></tr>
            </table></form></body></html>
        """
        calls: list[tuple[str, str, dict]] = []
        reject_password = False
        lmudui_readonly = False

        async def _fake_request(method: str, path: str, **kwargs):
            calls.append((method, path, kwargs))
            if path == "/cgi-bin/lmudui?api=/cgi-bin/mobile_api" and method == "GET":
                if lmudui_readonly:
                    return "<strong>Error: /mnt/ffs is read-only.</strong>"
                state_param = (kwargs.get("params") or {}).get("State")
                if state_param == "3":
                    return '<img src="/images/red-blink-0.gif" />'
                return '<img src="/images/green-on.gif" />'
            if path == "/cgi-bin/powersets?api=/cgi-bin/mobile_api" and method == "GET":
                return powersets_form_html
            if path == "/cgi-bin/powersets?api=/cgi-bin/mobile_api" and method == "POST":
                if reject_password:
                    return (
                        '<p style="color: red;">Incorrect password! Not applying changes.</p>'
                        + powersets_form_html
                    )
                data = kwargs["data"]
                acl_banner = (
                    "System set to enforce AcLoss ON"
                    if data.get("ACL") == "1"
                    else "System set to enforce AcLoss OFF"
                )
                vout = data.get("HWVOUT", "50.00")
                return f"""
                    <p style="color: green;">Your changes have been saved.</p>
                    <strong>{acl_banner}</strong>
                    <input type="text" name="HWVOUT" value="{vout}" />
                """
            raise coordinator_mod.PowerReportError("not mocked")

        # Non-installer entry creates no switches and no numbers
        non_inst_entry = MagicMock(
            unique_id="04C05B8078F5",
            data={CONF_WEB_ORIGIN: "http://cca.local", CONF_INSTALLER_ACCESS: False},
        )
        non_inst_coord = coordinator_mod.TigoCoordinator(MagicMock(), non_inst_entry)
        non_inst_entry.runtime_data = non_inst_coord
        non_inst_added: list = []
        await switch.async_setup_entry(
            MagicMock(), non_inst_entry, lambda e: non_inst_added.extend(list(e))
        )
        await number.async_setup_entry(
            MagicMock(), non_inst_entry, lambda e: non_inst_added.extend(list(e))
        )
        self.assertEqual(non_inst_added, [])

        # Installer entry exposes pv_off & ac_loss switches + hw_vout_limit number
        entry = MagicMock(
            unique_id="04C05B8078F5",
            data={
                CONF_WEB_ORIGIN: "http://cca.local",
                CONF_INSTALLER_ACCESS: True,
                CONF_POWERSETS_PASSWORD: "eng-password",
            },
        )
        coord = coordinator_mod.TigoCoordinator(MagicMock(), entry)
        coord.state.taps["04C05B300000C153"] = TapGatewayData(mac="04C05B300000C153")
        coord.client.transport._request = AsyncMock(side_effect=_fake_request)
        coord.async_update_listeners = MagicMock()
        entry.runtime_data = coord

        switches_added: list = []
        numbers_added: list = []
        await switch.async_setup_entry(
            MagicMock(), entry, lambda e: switches_added.extend(list(e))
        )
        await number.async_setup_entry(
            MagicMock(), entry, lambda e: numbers_added.extend(list(e))
        )
        sw_by_key = {e.entity_description.key: e for e in switches_added}
        num_by_key = {e.entity_description.key: e for e in numbers_added}
        self.assertEqual(
            set(sw_by_key), {"cloud_upload", "pv_off", "ac_loss", "ssh_access"}
        )
        self.assertEqual(set(num_by_key), {"hw_vout_limit"})

        # Initial CGI diagnostic read populates states
        coord.client.async_fetch_device_info = AsyncMock()
        await sw_by_key["pv_off"].async_added_to_hass()
        await sw_by_key["ac_loss"].async_added_to_hass()
        await num_by_key["hw_vout_limit"].async_added_to_hass()
        await coord._async_update_data()
        self.assertEqual(
            [(method, path) for method, path, _ in calls],
            [
                ("GET", "/cgi-bin/lmudui?api=/cgi-bin/mobile_api"),
                ("GET", "/cgi-bin/powersets?api=/cgi-bin/mobile_api"),
            ],
        )
        self.assertIs(sw_by_key["pv_off"].is_on, False)
        self.assertIs(sw_by_key["ac_loss"].is_on, False)
        self.assertEqual(num_by_key["hw_vout_limit"].native_value, 50.0)

        # Toggle PV-OFF switch on -> State=3, then off -> State=1
        await sw_by_key["pv_off"].async_turn_on()
        self.assertIs(sw_by_key["pv_off"].is_on, True)
        self.assertEqual(
            coord.state.taps["04C05B300000C153"].pv_off_state, "Active"
        )
        await sw_by_key["pv_off"].async_turn_off()
        self.assertIs(sw_by_key["pv_off"].is_on, False)
        self.assertEqual(
            coord.state.taps["04C05B300000C153"].pv_off_state, "Inactive"
        )

        lmudui_readonly = True
        with self.assertRaises(_FakeHomeAssistantError):
            await sw_by_key["pv_off"].async_turn_on()
        lmudui_readonly = False

        # Toggle AC Loss switch on -> POST /cgi-bin/powersets with PIV/VOL left unchanged
        await sw_by_key["ac_loss"].async_turn_on()
        self.assertIs(sw_by_key["ac_loss"].is_on, True)
        post_data = calls[-1][2]["data"]
        self.assertEqual(post_data["PIV"], "3")
        self.assertEqual(post_data["VOL"], "0")
        self.assertEqual(post_data["ACL"], "1")
        self.assertEqual(post_data["PSWD"], "eng-password")
        self.assertEqual(post_data["SUBMIT"], "Save Changes")

        # Configure Hardware Vout Limit -> quantized to 0.05 V step
        vout_num = num_by_key["hw_vout_limit"]
        self.assertEqual(vout_num.entity_description.native_min_value, 2.0)
        self.assertEqual(vout_num.entity_description.native_max_value, 200.0)
        self.assertEqual(vout_num.entity_description.native_step, 0.05)
        await vout_num.async_set_native_value(48.56)
        self.assertEqual(vout_num.native_value, 48.55)
        vout_post = calls[-1][2]["data"]
        self.assertEqual(vout_post["VOL"], "1")
        self.assertEqual(vout_post["HWVOUT"], "48.55")
        self.assertEqual(vout_post["ACL"], "2")
        self.assertEqual(vout_post["PSWD"], "eng-password")

        # Wrong PowerSets password raises translated HomeAssistantError
        reject_password = True
        with self.assertRaises(_FakeHomeAssistantError) as ctx:
            await sw_by_key["ac_loss"].async_turn_off()
        self.assertIn(
            "Incorrect password",
            ctx.exception.kwargs["translation_placeholders"]["error"],
        )
        with self.assertRaises(_FakeHomeAssistantError):
            await vout_num.async_set_native_value(250.0)

    def test_large_table_preserves_footer_banner_and_fractional_durations(self) -> None:
        """Footer age banners after 50+ module rows are not truncated, and fractional units parse."""
        from custom_components.tigo_cca.web_report import (
            PowerReportError,
            _sample_age,
            parse_mesh_nodes,
            parse_power_report,
        )

        self.assertAlmostEqual(_sample_age("5.2 ms"), 0.0052)
        self.assertAlmostEqual(_sample_age("5.2ms"), 0.0052)
        self.assertAlmostEqual(_sample_age("1.5 min"), 90.0)
        self.assertAlmostEqual(_sample_age("1 hr 2.5 min 0.5 sec"), 3750.5)

        rows = []
        for idx in range(1, 61):
            mac = f"04C05B400000{idx:04X}"
            rows.append(
                f"<tr><td>{idx}</td><td>{mac}</td><td>Panel-{idx:02d}-LongLabelPadding</td>"
                f"<td>10 sec</td><td>12:00:00</td><td>9 sec</td><td>12:00:01</td><td>5.2 ms</td>"
                f"<td>40.00</td><td>35.00</td><td>8.00</td><td>42.0</td>"
                f"<td>40.25 V</td><td>35.50 V</td><td>8.10 A</td><td>326.03 W</td>"
                f"<td>210</td><td>42.4 C</td><td>0</td><td>0</td><td>00</td><td>190</td><td>0</td></tr>"
            )
        inner_table = (
            "<table><tr><th>#</th><th>Node MAC</th><th>Label</th><th>Since Measured</th>"
            "<th>Measurd</th><th>Since Received</th><th>Receivd</th><th>Latency</th>"
            "<th>Vin</th><th>Vout</th><th>Iin</th><th>Temp</th>"
            "<th>Vin</th><th>Vout</th><th>Iin</th><th>Pin</th><th>Pwm</th><th>Temp</th>"
            "<th>Dets</th><th>Js</th><th>Stat</th><th>RSSI</th><th>PLC RSSI</th></tr>"
            + "".join(rows)
            + "</table>"
        )
        wrapped = (
            f"<table><tr><td>{inner_table}"
            "Data is at least <div>1.5&nbsp;min</div> old.</td></tr></table>"
        )
        self.assertGreater(len(wrapped), 12_000)
        parsed = parse_power_report(wrapped)
        self.assertEqual(len(parsed), 60)
        self.assertAlmostEqual(parsed["04C05B4000000001"]["age"], 100.0)
        self.assertAlmostEqual(parsed["04C05B4000000001"]["latency"], 0.005)

        node_rows = "".join(
            f"<tr><td>04C05B400000{idx:04X}</td><td>SERIAL-{idx:04d}</td>"
            f"<td>Panel-{idx:02d}-LongLabelPadding</td><td>04C05B300000C153</td>"
            f"<td>00{idx:02X}</td><td>1201</td><td>1201&gt;00{idx:02X}</td></tr>"
            for idx in range(1, 61)
        )
        stale_nodes_page = (
            "<table><tr><td><table><tr><th>Node MAC</th><th>Barcode</th><th>Label</th>"
            "<th>Gateway MAC</th><th>NWID</th><th>ParN</th><th>Traceroute</th></tr>"
            + node_rows
            + "</table>Data is at least <div>2&nbsp;hrs</div> old.</td></tr></table>"
        )
        with self.assertRaises(PowerReportError):
            parse_mesh_nodes(stale_nodes_page)

    def test_dawn_wakeup_and_decommissioned_entity_availability(self) -> None:
        """Configured sleeping panels stay active at dawn, waking panels report immediately, and removed devices clear telemetry."""
        entry = MagicMock(
            unique_id="04C05B8078F5", data={CONF_WEB_ORIGIN: "http://cca.local"}
        )
        coord = coordinator_mod.TigoCoordinator(MagicMock(), entry)
        tap_live = "04C05B300000C153"
        tap_dead = "04C05B300000DEAD"
        m_east = "04C05B4000000001"
        m_west = "04C05B4000000002"
        m_waking = "04C05B4000000003"
        m_removed = "04C05B4000000099"

        # Pre-existing removed panel and removed TAP with stale telemetry
        coord.state.taps[tap_dead] = TapGatewayData(
            mac=tap_dead, connected_modules=4, total_power=500.0
        )
        coord.state.modules[m_removed] = Ts4ModuleData(
            mac=m_removed, label="OLD", gateway_mac=tap_dead, vin=39.0, pin=300.0
        )

        # DISCOVERY_STATUS omits tap_live ("gateways": []), while sysconfig lists m_east & m_west
        coord.state._discovery_taps = set()
        coord.state._taps_snapshot_received = True
        coord.state.recompute_active_taps()
        coord._apply_mesh_sysconfig(
            {
                m_east: {"label": "E1", "mppt": "1", "string_id": "1"},
                m_west: {"label": "W1", "mppt": "1", "string_id": "1"},
            }
        )
        # At dawn only m_east is fresh in meshnodes; m_west is still sleeping, tap_live is serving m_east
        coord._apply_mesh_nodes(
            {
                m_east: {"label": "E1", "gateway_mac": tap_live},
            }
        )
        coord.state.modules[m_west].gateway_mac = tap_live

        # Persistent gateway cache must not resurrect tap_dead, while tap_live stays active
        coord._apply_gateway_versions(
            {
                tap_live: {"short_id": "1201", "version": "Mgate Version G8.65"},
                tap_dead: {"short_id": "9999", "version": "Mgate Version G8.51"},
            }
        )
        self.assertTrue(coord.state.is_tap_active(tap_live))
        self.assertFalse(coord.state.is_tap_active(tap_dead))
        self.assertIsNone(coord.state.taps[tap_dead].short_id)

        # Minutes later m_west and unconfigured m_waking report live watts; m_removed has a blank ghost row
        coord._apply_report(
            {
                m_east: {"vin": 40.0, "vout": 35.0, "iin": 5.0, "pin": 200.0, "age": 5},
                m_west: {"vin": 39.0, "vout": 35.0, "iin": 4.0, "pin": 156.0, "age": 4},
                m_waking: {"vin": 38.0, "vout": 35.0, "iin": 3.0, "pin": 114.0, "age": 3},
                m_removed: {"vin": None, "vout": None, "iin": None, "pin": None, "age": None},
            },
            now=100.0,
        )

        self.assertTrue(coord.state.is_module_active(m_east))
        self.assertTrue(coord.state.is_module_active(m_west))
        self.assertTrue(coord.state.is_module_active(m_waking))
        self.assertFalse(coord.state.is_module_active(m_removed))
        self.assertEqual(coord.state.modules[m_west].pin, 156.0)
        self.assertEqual(coord.state.modules[m_waking].pin, 114.0)
        self.assertIsNone(coord.state.modules[m_removed].pin)
        self.assertIsNone(coord.state.modules[m_removed].vin)

        pout_desc = next(d for d in sensor.TS4_SENSORS if d.key == "pout")
        tap_power_desc = next(d for d in sensor.TAP_SENSORS if d.key == "total_power")
        self.assertTrue(sensor.TigoTs4Sensor(coord, m_west, pout_desc).available)
        self.assertFalse(sensor.TigoTs4Sensor(coord, m_removed, pout_desc).available)
        self.assertTrue(sensor.TigoTapSensor(coord, tap_live, tap_power_desc).available)
        self.assertFalse(sensor.TigoTapSensor(coord, tap_dead, tap_power_desc).available)

        # Nighttime empty report sets TAP recovered_power to 0.0 W, while disabling Report.POWER clears derived TAP/module values
        coord._apply_report({}, now=200.0, available=True)
        self.assertEqual(coord.state.taps[tap_live].total_power, 0.0)
        self.assertEqual(coord.state.taps[tap_live].recovered_power, 0.0)
        coord._apply_report({}, now=260.0, available=False)
        self.assertIsNone(coord.state.taps[tap_live].total_power)
        self.assertIsNone(coord.state.taps[tap_live].recovered_power)
        self.assertIsNone(coord.state.modules[m_east].string_performance_ratio)

    async def test_energy_restore_interleaved_with_poll_and_jitter_deadband(self) -> None:
        """Async energy restoration survives concurrent coordinator polls, and <2s age jitter does not tick energy."""
        entry = MagicMock(
            unique_id="04C05B8078F5", data={CONF_WEB_ORIGIN: "http://cca.local"}
        )
        coord = coordinator_mod.TigoCoordinator(MagicMock(), entry)
        coord.client.async_fetch_device_info = AsyncMock()
        mac = "04C05B4000000001"
        coord.state.modules[mac] = Ts4ModuleData(mac=mac, label="A1")

        # Fallback effective_pin (Pin=None, Vin*Iin=400W) integrates energy and ignores <2s jitter
        sample = {mac: {"vin": 40.0, "vout": 35.0, "iin": 10.0, "pin": None, "age": 10.0}}
        coord._apply_report(sample, now=110.0)
        self.assertEqual(coord.state.total_pin, 400.0)
        self.assertLessEqual(coord.state.total_pout, coord.state.total_pin)

        # Same packet seen 60s later with 0.8s integer-rounding drift -> 0 energy added, baseline kept
        coord._apply_report(
            {mac: {"vin": 40.0, "vout": 35.0, "iin": 10.0, "pin": None, "age": 69.2}},
            now=170.0,
        )
        self.assertEqual(coord.state.modules[mac].energy_kwh, 0.0)

        # Genuinely new packet at sample_time=160.0 integrates full 60.0s from original baseline (100.0)
        coord._apply_report(sample, now=170.0)
        expected_kwh = coord.state.modules[mac].pout * 60.0 / 3_600_000
        self.assertAlmostEqual(coord.state.modules[mac].energy_kwh, expected_kwh, places=9)

        # Interleave coordinator._async_update_data() while async_get_last_sensor_data() is suspended
        ts4_energy_desc = next(d for d in sensor.TS4_SENSORS if d.key == "energy_kwh")
        ent = sensor.TigoTs4EnergySensor(coord, mac, ts4_energy_desc)

        async def _slow_last_data():
            await coord._async_update_data()
            return MagicMock(native_value=10.0)

        ent.async_get_last_sensor_data = _slow_last_data
        await ent.async_added_to_hass()
        self.assertAlmostEqual(
            coord.state.modules[mac].energy_kwh, 10.0 + expected_kwh, places=9
        )

    async def test_button_invalidation_partial_failure_isolation_and_parent_ordering(self) -> None:
        """Buttons invalidate throttled reports, late poll failures keep succeeded hourly stamps, and relay parents register before children."""
        from custom_components.tigo_cca import (
            _async_initial_refresh,
            async_unload_entry,
            repairs,
        )
        from custom_components.tigo_cca.web_report import (
            CcaHttpTransport,
            CcaHttpUnavailable,
        )

        # 1. Parent-first ordering when child MAC < parent MAC
        tap_mac = "04C05B300000C153"
        child_mac = "04C05B4000000001"
        parent_mac = "04C05B4000000009"
        entry = MagicMock(
            entry_id="entry_order",
            unique_id="04C05B8078F5",
            data={
                CONF_WEB_ORIGIN: "https://cca.local",
                CONF_WEB_USERNAME: "op",
                CONF_WEB_PASSWORD: "pw",
                CONF_INSTALLER_ACCESS: True,
                CONF_SSH_MANAGEMENT: True,
            },
        )
        hass = MagicMock()
        coord = coordinator_mod.TigoCoordinator(hass, entry)
        coord.client.async_fetch_device_info = AsyncMock()
        coord.client.async_fetch_discovery = AsyncMock(return_value=False)
        coord.client.async_fetch_diagnostics = AsyncMock(return_value=False)
        coord.client.transport.mesh_nodes = AsyncMock(
            return_value={
                child_mac: {
                    "label": "Child",
                    "gateway_mac": tap_mac,
                    "nwid": "0002",
                    "parent_nwid": "0009",
                },
                parent_mac: {
                    "label": "Parent",
                    "gateway_mac": tap_mac,
                    "nwid": "0009",
                    "parent_nwid": "1201",
                },
            }
        )
        coord.client.transport.mesh_sysconfig = AsyncMock(return_value={})
        coord.client.transport.version_cache = AsyncMock(return_value={})
        coord.client.transport.gateway_versions = AsyncMock(return_value={})
        # Late SSH failure must NOT evict INVENTORY / MODULE_VERSIONS / GATEWAY_VERSIONS
        coord.client.transport.ssh_state = AsyncMock(
            side_effect=CcaHttpUnavailable("ssh endpoint down")
        )
        ssh_desc = next(d for d in switch.CCA_SWITCHES if d.key == "ssh_access")
        ssh_ent = switch.TigoCcaSwitch(coord, ssh_desc)
        await ssh_ent.async_added_to_hass()

        added_order: list[list[str]] = []
        coord.register_new_taps_callback(lambda _: None)
        coord.register_new_modules_callback(added_order.append)
        await coord._async_update_data()

        self.assertEqual(added_order, [[parent_mac, child_mac]])
        self.assertIn(Report.INVENTORY, coord._last_poll)
        self.assertIn(Report.MODULE_VERSIONS, coord._last_poll)
        self.assertIn(Report.GATEWAY_VERSIONS, coord._last_poll)
        self.assertNotIn(Report.SSH, coord._last_poll)

        # 2. Pressing start_discovery invalidates Report.DISCOVERY & Report.GATEWAY_DISCOVERY and refreshes
        coord.async_request_refresh = AsyncMock()
        coord._last_poll[Report.DISCOVERY] = 1000.0
        coord._last_poll[Report.GATEWAY_DISCOVERY] = 1000.0
        coord.client.async_start_discovery = AsyncMock()
        disc_btn_desc = next(
            d for d in button.CCA_BUTTONS if d.key == "start_discovery"
        )
        await button.TigoCcaButton(coord, disc_btn_desc).async_press()
        self.assertNotIn(Report.DISCOVERY, coord._last_poll)
        self.assertNotIn(Report.GATEWAY_DISCOVERY, coord._last_poll)
        coord.async_request_refresh.assert_awaited_once()

        # Pressing sync_cloud_now also refreshes
        coord.async_request_refresh.reset_mock()
        coord.client.async_sync_cloud_now = AsyncMock()
        sync_btn_desc = next(
            d for d in button.CCA_BUTTONS if d.key == "sync_cloud_now"
        )
        await button.TigoCcaButton(coord, sync_btn_desc).async_press()
        coord.async_request_refresh.assert_awaited_once()

        # 3. _async_initial_refresh follows up only when child entities add unpolled reports
        refresh_calls = 0

        async def _count_refresh() -> None:
            nonlocal refresh_calls
            refresh_calls += 1
            if refresh_calls == 1:
                coord.async_add_listener(lambda: None, (Report.NODE_SETTINGS,))
            else:
                coord._last_poll[Report.NODE_SETTINGS] = 2000.0

        coord.async_request_refresh = AsyncMock(side_effect=_count_refresh)
        await _async_initial_refresh(coord)
        self.assertEqual(refresh_calls, 2)

        # 4. Zero/broadcast MACs are rejected by _apply_network_info, unload clears repair issue, and http_recovered refreshes
        net_state = CcaSystemData(serial="04C05B8078F5")
        CcaWebClient._apply_network_info(
            net_state,
            {"code": 0, "dev": "eth0", "eth": {"mac": "00:00:00:00:00:00"}},
        )
        self.assertIsNone(net_state.mac_address)

        hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
        with patch("custom_components.tigo_cca.ir") as unload_ir:
            self.assertTrue(await async_unload_entry(hass, entry))
            unload_ir.async_delete_issue.assert_called_once_with(
                hass, DOMAIN, "http_unavailable_entry_order"
            )

        entry.runtime_data = coord
        entry.disabled_by = None
        hass.config_entries.async_get_entry.return_value = entry
        coord.async_request_refresh = AsyncMock()
        flow = await repairs.async_create_fix_flow(
            hass, "http_unavailable_entry_order", {"entry_id": "entry_order"}
        )
        flow.hass, flow.issue_id = hass, "http_unavailable_entry_order"
        with (
            patch.object(CcaWebClient, "async_get_device_info", AsyncMock()),
            patch.object(repairs, "ir") as repair_ir,
        ):
            res = await flow.async_step_confirm({})
        self.assertEqual(res["description"], "http_recovered")
        repair_ir.async_delete_issue.assert_called_once_with(
            hass, DOMAIN, "http_unavailable_entry_order"
        )
        coord.async_request_refresh.assert_awaited_once()

        # 5. CcaHttpTransport bounds concurrent HTTP requests to _MAX_CONCURRENT_REQUESTS (3)
        in_flight = 0
        peak_in_flight = 0

        class _SlowResponse:
            status = 200

            async def __aenter__(self):
                nonlocal in_flight, peak_in_flight
                in_flight += 1
                peak_in_flight = max(peak_in_flight, in_flight)
                await asyncio.sleep(0.02)
                return self

            async def __aexit__(self, *_args):
                nonlocal in_flight
                in_flight -= 1

            @property
            def content(self):
                return self

            async def iter_chunked(self, _size):
                yield b'{"code": 0}'

        session = MagicMock()
        session.request.side_effect = lambda *_a, **_kw: _SlowResponse()
        with patch(
            "custom_components.tigo_cca.web_report.async_get_clientsession",
            lambda _h: session,
        ):
            transport = CcaHttpTransport(MagicMock(), "http://cca.local", None, None)
            await asyncio.gather(
                *(transport.get("/cgi-bin/mobile_api", {"cmd": "DEVICE_INFO"}) for _ in range(7))
            )
        self.assertEqual(peak_in_flight, 3)

    async def test_startup_imports_and_all_audit_findings(self) -> None:
        """Verify UnitOfElectricResistance removal, zero event-loop imports, and all audit fixes."""
        import custom_components.tigo_cca as init_mod
        from custom_components.tigo_cca import _async_initial_refresh
        from custom_components.tigo_cca.api import (
            extract_serial_from_service_info,
            find_repair_device,
            serial_matches_ble_address,
        )
        from custom_components.tigo_cca.const import UNIT_OHM
        from custom_components.tigo_cca.web_report import (
            CcaHttpTransport,
            CcaHttpUnavailable,
            PowerReportError,
            parse_lmudui_pv_off,
            parse_power_report,
            parse_powersets,
        )

        # 1. No UnitOfElectricResistance on homeassistant.const; impedance uses UNIT_OHM ("Ω")
        self.assertFalse(hasattr(ha_const, "UnitOfElectricResistance"))
        imp_desc = next(d for d in sensor.TS4_SENSORS if d.key == "impedance")
        self.assertEqual(imp_desc.native_unit_of_measurement, UNIT_OHM)
        self.assertEqual(UNIT_OHM, "Ω")

        # 2. All platforms preloaded in __init__.py; no function-level imports in integration files
        self.assertEqual(
            set(init_mod._PRELOADED_PLATFORMS),
            {binary_sensor, button, number, sensor, switch},
        )
        base = pathlib.Path("custom_components/tigo_cca")
        for py_file in base.rglob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for child in ast.walk(node):
                        self.assertNotIsInstance(
                            child,
                            (ast.Import, ast.ImportFrom),
                            f"Blocking runtime import inside {py_file.name}:{node.name}",
                        )

        # 3. CcaHttpTransport fast-fails queued requests behind semaphore when abort_if_unavailable is True
        unavailable_flag = False
        req_calls = 0

        class _FailFirstResponse:
            async def __aenter__(self):
                nonlocal unavailable_flag, req_calls
                req_calls += 1
                await asyncio.sleep(0.01)
                unavailable_flag = True
                raise aiohttp.ClientConnectionError("down")

            async def __aexit__(self, *_args):
                return None

        fail_session = MagicMock()
        fail_session.request.side_effect = lambda *_a, **_kw: _FailFirstResponse()
        with patch(
            "custom_components.tigo_cca.web_report.async_get_clientsession",
            lambda _h: fail_session,
        ):
            transport = CcaHttpTransport(MagicMock(), "http://cca.local", None, None)
            transport.abort_if_unavailable = lambda: unavailable_flag
            results = await asyncio.gather(
                *(
                    transport.get("/cgi-bin/mobile_api", {"cmd": "DEVICE_INFO"})
                    for _ in range(6)
                ),
                return_exceptions=True,
            )
        self.assertTrue(all(isinstance(r, CcaHttpUnavailable) for r in results))
        self.assertEqual(req_calls, 3)

        # 4. _TableParser inline tags inside cells & footer banner after 3x3 outer layout table
        outer_3x3_stale_html = """
        <table>
          <tr><td>H1</td><td>H2</td><td>H3</td></tr>
          <tr><td>R1C1</td><td>R1C2</td><td>R1C3</td></tr>
          <tr><td>R2C1</td><td>R2C2</td><td>
            <table>
              <tr><th>Node MAC</th><th>Vin</th><th>Vout</th><th>Iin</th><th>Pin</th></tr>
              <tr><td><span>04C05B40</span><span>00000001</span></td><td>40</td><td>35</td><td>8</td><td>320</td></tr>
            </table>
            The table below is 2 hrs old!
          </td></tr>
        </table>
        """
        with self.assertRaises(PowerReportError):
            parse_power_report(outer_3x3_stale_html)

        inline_ok_html = outer_3x3_stale_html.replace(
            "The table below is 2 hrs old!", ""
        )
        parsed_inline = parse_power_report(inline_ok_html)
        self.assertIn("04C05B4000000001", parsed_inline)

        # 5. _PowersetsParser nested <td> radio labels & parse_lmudui_pv_off query params / case-insensitive
        nested_ps_html = """
        <html><body>Power Production Settings
        <table><tr><td>
          <table><tr><td>Inner cell</td></tr></table>
          <input type="radio" name="ACL" value="1" checked="checked" />AC Loss enabled
        </td></tr></table></body></html>
        """
        ps_state = parse_powersets(nested_ps_html)
        self.assertIs(ps_state.ac_loss_enabled, True)
        self.assertIs(
            parse_lmudui_pv_off(
                '<a href="/cgi-bin/lmudui?api=/cgi-bin/mobile_api&State=1">On</a>'
            ),
            True,
        )
        with self.assertRaises(PowerReportError):
            parse_lmudui_pv_off("<h1>access denied</h1>")

        # 6. BLE >= 256 chunks reassembly in both big-endian and little-endian without truncation
        for endian in ("big", "little"):
            ble_client = MagicMock()
            cb_list: list = []
            ble_client.start_notify = AsyncMock(
                side_effect=lambda _u, cb: cb_list.append(cb)
            )
            ble_client.stop_notify = AsyncMock()
            ble_client.disconnect = AsyncMock()
            items = [f'"k{i}":{i}' for i in range(500)]
            big_json = ("{" + ",".join(items) + "}\x00").encode("ascii")
            chunks = [
                big_json[offset : offset + 17]
                for offset in range(0, len(big_json), 17)
            ]
            self.assertGreater(len(chunks), 256)

            async def _write_big(_u, data: bytes, response: bool = True, endian=endian, chunks=chunks):
                req_id = data[0]
                cb = cb_list[0]
                for idx, chunk in enumerate(chunks):
                    cb(
                        None,
                        bytearray(bytes([req_id]) + idx.to_bytes(2, endian) + chunk),
                    )

            ble_client.write_gatt_char = AsyncMock(side_effect=_write_big)
            with patch.object(
                sys.modules["bleak_retry_connector"],
                "establish_connection",
                AsyncMock(return_value=ble_client),
            ):
                tclient = TigoCcaClient(lambda: MagicMock(), "04:C0:5B:80:78:F6")
                res = await tclient._send_raw_ble({"cmd": "TEST"})
                self.assertEqual(len(res), 500)
                self.assertEqual(res["k499"], 499)

        # 7. +1 BLE MAC matching in config flow and find_repair_device, and strict serial extraction
        self.assertTrue(
            serial_matches_ble_address("04C05B8078F5", "04:C0:5B:80:78:F6")
        )
        self.assertFalse(
            serial_matches_ble_address("04C05B8078F5", "04:C0:5B:80:78:F7")
        )
        non_hex_adv = types.SimpleNamespace(
            name="SolarCCA", address="04:C0:5B:80:78:F6", device=object()
        )
        self.assertEqual(
            extract_serial_from_service_info(non_hex_adv), "04C05B8078F6"
        )
        http_only_entry = MagicMock(
            unique_id="04C05B8078F5",
            data={CONF_SERIAL: "04C05B8078F5", CONF_ADDRESS: None},
        )
        bt_flow = config_flow.TigoCcaConfigFlow()
        bt_flow._async_current_entries = MagicMock(return_value=[http_only_entry])
        bt_flow._abort_if_unique_id_configured = MagicMock()
        await bt_flow.async_step_bluetooth(non_hex_adv)
        self.assertEqual(bt_flow.unique_id, "04C05B8078F5")

        hass = MagicMock()
        hass.config.components = {"bluetooth"}
        bt_mod = sys.modules["homeassistant.components.bluetooth"]
        with patch.object(
            bt_mod, "async_discovered_service_info", return_value=[non_hex_adv]
        ):
            self.assertIs(
                find_repair_device(hass, None, "04C05B8078F5"),
                non_hex_adv.device,
            )

        # 8. Removed device forget_device re-registers entities when panel wakes back up
        entry = MagicMock(
            entry_id="entry_forget",
            unique_id="04C05B8078F5",
            data={CONF_WEB_ORIGIN: "http://cca.local"},
        )
        coord = coordinator_mod.TigoCoordinator(MagicMock(), entry)
        entry.runtime_data = coord
        mod_mac = "04C05B4000000001"
        coord._apply_mesh_nodes({mod_mac: {"label": "A1"}})
        added_batches: list[list[str]] = []
        coord.register_new_modules_callback(added_batches.append)
        self.assertEqual(added_batches, [])
        coord._known["modules"].add(mod_mac)
        coord.state._live_node_modules = set()
        coord.state.recompute_active_modules()
        dev_entry = MagicMock(identifiers={(DOMAIN, mod_mac)})
        self.assertTrue(
            await async_remove_config_entry_device(MagicMock(), entry, dev_entry)
        )
        self.assertNotIn(mod_mac, coord._known["modules"])
        self.assertNotIn(mod_mac, coord.state.modules)

        # Panel wakes back up on next poll -> callback fires without entry reload
        coord.client.async_fetch_device_info = AsyncMock()
        coord.client.async_fetch_discovery = AsyncMock(return_value=False)
        coord.client.async_fetch_diagnostics = AsyncMock(return_value=False)
        coord.client.transport.mesh_nodes = AsyncMock(
            return_value={mod_mac: {"label": "A1"}}
        )
        coord.client.transport.mesh_sysconfig = AsyncMock(return_value={})
        coord.client.transport.version_cache = AsyncMock(return_value={})
        await coord._async_update_data()
        self.assertEqual(added_batches, [[mod_mac]])

        # 9. Invalidated report retries on PowerReportError & targeted refresh skips redundant Report.POWER
        coord.client.transport.power_report = AsyncMock(
            return_value={mod_mac: {"vin": 40.0, "vout": 35.0, "iin": 5.0, "pin": 200.0, "age": 1.0}}
        )
        coord.client.transport.node_smrt = AsyncMock(
            side_effect=[PowerReportError("meshdcd restarting"), {mod_mac: {"ac_loss": "Enabled"}}]
        )
        coord.async_add_listener(lambda: None, (Report.POWER,))
        clock = types.SimpleNamespace(monotonic=lambda: now)
        with patch.object(coordinator_mod, "time", clock):
            now = 1000.0
            await coord._async_update_data()
            self.assertEqual(coord.client.transport.power_report.await_count, 1)

            # Follow-up refresh 0.1s later for newly added NODE_SETTINGS skips re-fetching POWER
            # and does not lock out invalidated NODE_SETTINGS on PowerReportError
            now = 1000.1
            coord.invalidate_reports(Report.NODE_SETTINGS)
            coord.async_add_listener(lambda: None, (Report.NODE_SETTINGS,))
            await coord._async_update_data()
            self.assertEqual(coord.client.transport.power_report.await_count, 1)
            self.assertNotIn(Report.NODE_SETTINGS, coord._last_poll)

            # Next poll succeeds and stamps NODE_SETTINGS
            now = 1060.0
            await coord._async_update_data()
            self.assertIn(Report.NODE_SETTINGS, coord._last_poll)
            self.assertEqual(coord.state.modules[mod_mac].ac_loss, "Enabled")

        # 10. Mid-poll DISCOVERY_STATUS connection failure clears power_available
        coord.invalidate_reports(Report.DISCOVERY)
        coord.client.async_fetch_discovery = AsyncMock(return_value=True)
        await coord._async_update_data()
        self.assertFalse(coord.state.power_available)

        # 11. Unlabelled module MAC suffix redaction in diagnostics & 4-decimal energy rounding
        unlabelled_mac = "04C05B4000ABCDEF"
        coord.state.modules[unlabelled_mac] = Ts4ModuleData(
            mac=unlabelled_mac,
            label="ABCDEF",
            traceroute="ABCDEF <--(200)-- 1201",
            energy_kwh=1.23456789,
        )
        coord.state._live_node_modules.add(unlabelled_mac)
        coord.state.recompute_active_modules()
        ts4_energy_desc = next(d for d in sensor.TS4_SENSORS if d.key == "energy_kwh")
        energy_ent = sensor.TigoTs4EnergySensor(coord, unlabelled_mac, ts4_energy_desc)
        self.assertEqual(energy_ent.native_value, 1.2346)
        self.assertAlmostEqual(
            coord.state.modules[unlabelled_mac].energy_kwh, 1.23456789, places=8
        )
        unlabelled_dev = MagicMock(identifiers={(DOMAIN, unlabelled_mac)})
        diag_out = await diagnostics.async_get_device_diagnostics(
            MagicMock(), entry, unlabelled_dev
        )
        self.assertEqual(diag_out["module"]["label"], "**REDACTED**")
        self.assertEqual(
            diag_out["module"]["traceroute"], "**REDACTED** <--(200)-- 1201"
        )

        # 12. Delayed child entity registration caught by multi-tick _async_initial_refresh
        delayed_calls = 0

        async def _delayed_refresh() -> None:
            nonlocal delayed_calls
            delayed_calls += 1
            if delayed_calls == 1:
                async def _register_later() -> None:
                    await asyncio.sleep(0)
                    coord.async_add_listener(lambda: None, (Report.GATEWAY_CONFIG,))

                asyncio.create_task(_register_later())
            else:
                coord._last_poll[Report.GATEWAY_CONFIG] = 3000.0

        coord.async_request_refresh = AsyncMock(side_effect=_delayed_refresh)
        await _async_initial_refresh(coord)
        self.assertEqual(delayed_calls, 2)

        # 13. Report.GATEWAY_DISCOVERY timeout does not lock out subsequent polls' DEVICE_INFO via abort_if_unavailable
        rec_entry = MagicMock(
            entry_id="entry_recover",
            unique_id="04C05B8078F5",
            data={CONF_WEB_ORIGIN: "http://cca.local"},
        )
        rec_coord = coordinator_mod.TigoCoordinator(MagicMock(), rec_entry)
        rec_coord.async_add_listener(
            lambda: None, (Report.POWER, Report.GATEWAY_DISCOVERY)
        )
        gw_disc_calls = 0

        async def _fake_transport_get(path: str, params: dict | None = None) -> str:
            nonlocal gw_disc_calls
            # Verify abort_if_unavailable inside _request never blocks a new poll
            self.assertFalse(rec_coord.client.transport.abort_if_unavailable())
            if path == "/cgi-bin/mobile_api":
                return json.dumps({"code": 0, "uts": 1000, "serial": "04C05B8078F5"})
            if path == "/cgi-bin/meshdatapower":
                return (
                    "<table><tr><th>Node MAC</th><th>Vin</th><th>Vout</th><th>Iin</th><th>Pin</th></tr>"
                    f"<tr><td>{mod_mac}</td><td>40</td><td>35</td><td>5</td><td>200</td></tr></table>"
                )
            if path == "/cgi-bin/meshgatewaydisc":
                gw_disc_calls += 1
                if gw_disc_calls == 1:
                    raise CcaHttpUnavailable("CCA web server did not respond")
                return (
                    "<table><tr><th>Gateway MAC</th><th>Discovery</th><th>Disc Type</th></tr>"
                    "<tr><td>04C05B300000C153</td><td>Enabled</td><td>Traditional</td></tr></table>"
                )
            return "<table></table>"

        rec_coord.client.transport.get = AsyncMock(side_effect=_fake_transport_get)
        await rec_coord._async_update_data()
        self.assertFalse(rec_coord._http_unavailable)
        self.assertNotIn(Report.GATEWAY_DISCOVERY, rec_coord._last_poll)

        # Next poll recovers cleanly instead of failing in 0.000s in async_fetch_device_info
        await rec_coord._async_update_data()
        self.assertEqual(gw_disc_calls, 2)
        self.assertIn(Report.GATEWAY_DISCOVERY, rec_coord._last_poll)

        # 14. _resolve_via_device_id creates missing parent device when async_get_device_id_by_identifier raises ValueError
        reg_mock = MagicMock()
        reg_mock.async_get_or_create.side_effect = lambda **kw: types.SimpleNamespace(
            id=f"created_{next(iter(kw['identifiers']))[1]}"
        )
        with (
            patch.object(
                coordinator_mod,
                "async_get_device_id_by_identifier",
                side_effect=ValueError("parent not yet registered"),
            ),
            patch.object(
                coordinator_mod,
                "async_get_device_registry",
                return_value=reg_mock,
            ),
        ):
            rec_coord._tap_device_info_cache.clear()
            tap_obj = TapGatewayData(mac="04C05B300000C153", short_id="1201")
            rec_coord.state.taps[tap_obj.mac] = tap_obj
            tap_dev_info = coordinator_mod.build_tap_device_kwargs(
                rec_coord, tap_obj.mac, tap_obj
            )
            self.assertEqual(tap_dev_info.via_device_id, "created_04C05B8078F5")
            self.assertNotIn("via_device", tap_dev_info.as_dict())


if __name__ == "__main__":
    unittest.main()
