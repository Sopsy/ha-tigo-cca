"""Offline stubs and helpers for Home Assistant, aiohttp, voluptuous, and bleak."""

from __future__ import annotations

import asyncio
import sys
import types
from dataclasses import dataclass
from functools import cache
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock

try:
    import aiohttp
except ImportError:
    aiohttp = types.ModuleType("aiohttp")
    aiohttp.ClientConnectionError = type("ClientConnectionError", (Exception,), {})
    aiohttp.ClientSSLError = type(
        "ClientSSLError", (aiohttp.ClientConnectionError,), {}
    )
    aiohttp.ServerFingerprintMismatch = type(
        "ServerFingerprintMismatch", (aiohttp.ClientConnectionError,), {}
    )
    sys.modules["aiohttp"] = aiohttp

try:
    import voluptuous as vol
except ImportError:
    vol = types.ModuleType("voluptuous")

    _VolInvalid = type("Invalid", (Exception,), {})
    _VolMultipleInvalid = type("MultipleInvalid", (_VolInvalid,), {})
    _VOL_UNDEF = object()

    class _Marker:
        def __init__(self, schema: str, default: object = _VOL_UNDEF) -> None:
            self.schema, self.default = schema, default

    _Required = type("Required", (_Marker,), {})
    _Optional = type("Optional", (_Marker,), {})

    class _Schema:
        def __init__(self, schema: dict[Any, Any]) -> None:
            self.schema = schema

        def __call__(self, data: dict[str, Any]) -> dict[str, Any]:
            if not isinstance(data, dict):
                raise _VolMultipleInvalid("expected a dictionary")
            allowed = {
                (k.schema if isinstance(k, _Marker) else k): (k, v)
                for k, v in self.schema.items()
            }
            if unknown := set(data) - set(allowed):
                raise _VolMultipleInvalid(
                    f"extra keys not allowed @ data[{sorted(unknown)!r}]"
                )
            out: dict[str, Any] = {}
            for key, (marker, validator) in allowed.items():
                if key in data:
                    val = data[key]
                elif isinstance(marker, _Marker) and marker.default is not _VOL_UNDEF:
                    val = marker.default
                elif isinstance(marker, _Required):
                    raise _VolMultipleInvalid(f"required key not provided: {key}")
                else:
                    continue
                if validator in (str, bool):
                    if not isinstance(val, validator):
                        raise _VolMultipleInvalid(f"expected {validator} for {key}")
                elif callable(validator):
                    try:
                        val = validator(val)
                    except _VolInvalid as err:
                        raise _VolMultipleInvalid(str(err)) from err
                out[key] = val
            return out

    vol.Invalid, vol.MultipleInvalid = _VolInvalid, _VolMultipleInvalid
    vol.Required, vol.Optional, vol.Schema = _Required, _Optional, _Schema
    sys.modules["voluptuous"] = vol


@dataclass(frozen=True, kw_only=True)
class FakeEntityDescription:
    key: str
    translation_key: str | None = None
    icon: str | None = None
    device_class: object | None = None
    entity_category: str | None = None
    entity_registry_enabled_default: bool = True


@dataclass(frozen=True, kw_only=True)
class FakeSensorEntityDescription(FakeEntityDescription):
    native_unit_of_measurement: str | None = None
    state_class: object | None = None
    suggested_display_precision: int | None = None


@dataclass(frozen=True, kw_only=True)
class FakeNumberEntityDescription(FakeEntityDescription):
    native_unit_of_measurement: str | None = None
    native_min_value: float | None = None
    native_max_value: float | None = None
    native_step: float | None = None
    mode: object | None = None


class FakeCoordinatorEntity:
    def __init__(self, coordinator: Any = None, context: Any = None) -> None:
        self.coordinator, self.coordinator_context = coordinator, context

    @property
    def available(self) -> bool:
        return getattr(self.coordinator, "last_update_success", True)

    async def async_added_to_hass(self) -> None:
        self.remove_listener = self.coordinator.async_add_listener(
            lambda: None, self.coordinator_context
        )

    def __class_getitem__(cls, _item: Any) -> type[FakeCoordinatorEntity]:
        return cls


class FakeRestoreSensor:
    async def async_get_last_sensor_data(self) -> Any:
        return None


class FakeDataUpdateCoordinator:
    def __init__(self, hass: Any = None, logger: Any = None, **kw: Any) -> None:
        self.hass = hass
        self.config_entry = kw.get("config_entry")
        self.update_interval = kw.get("update_interval")
        self.data, self.last_update_success = None, True
        self._test_listeners: dict[Any, Any] = {}

    def async_add_listener(self, listener: Any, context: Any = None) -> Any:
        self._test_listeners[listener] = context
        return lambda: self._test_listeners.pop(listener)

    def async_contexts(self) -> set[Any]:
        return set(self._test_listeners.values()) - {None}

    def __class_getitem__(cls, _item: Any) -> type[FakeDataUpdateCoordinator]:
        return cls


class FakeHomeAssistantError(Exception):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args)
        self.kwargs = kwargs


class FakeConfigFlow:
    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__()

    def __init__(self) -> None:
        self.hass, self.context, self.unique_id = MagicMock(), {}, None

    def _async_current_entries(self) -> list[Any]:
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
        data_schema: Any = None,
        errors: dict | None = None,
        description_placeholders: dict | None = None,
    ) -> dict[str, Any]:
        return {
            "type": "form",
            "step_id": step_id,
            "data_schema": data_schema,
            "errors": errors or {},
            "description_placeholders": description_placeholders or {},
        }

    def async_create_entry(self, *, title: str, data: dict) -> dict[str, Any]:
        return {"type": "create_entry", "title": title, "data": data}

    def async_abort(self, *, reason: str) -> dict[str, Any]:
        return {"type": "abort", "reason": reason}

    def async_update_reload_and_abort(
        self, entry: Any, *, data_updates: dict
    ) -> dict[str, Any]:
        return {
            "type": "abort",
            "reason": "reconfigure_successful",
            "data_updates": data_updates,
        }


class FakeRepairsFlow(FakeConfigFlow):
    def async_create_entry(
        self, *, data: dict, description: str | None = None
    ) -> dict[str, Any]:
        return {"type": "create_entry", "description": description}


class FakeDeviceInfo(types.SimpleNamespace):
    def as_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


class FakeSelectSelector:
    def __init__(self, config: Any) -> None:
        self.config = config

    def __call__(self, value: object) -> str:
        if not isinstance(value, str) or value not in self.config.options:
            raise vol.Invalid(f"Value {value!r} is not a valid option")
        return value


class FakeTextSelector:
    def __init__(self, config: Any = None) -> None:
        self.config = config

    def __call__(self, value: object) -> str:
        if not isinstance(value, str):
            raise vol.Invalid("Expected text string")
        return value


def _fake_redact(data: Any, to_redact: Any) -> Any:
    if isinstance(data, dict):
        return {
            k: (
                (None if v is None else "**REDACTED**")
                if k in to_redact
                else _fake_redact(v, to_redact)
            )
            for k, v in data.items()
        }
    return (
        [_fake_redact(v, to_redact) for v in data] if isinstance(data, list) else data
    )


def make_default_ble_mock(*_args: Any, **_kwargs: Any) -> MagicMock:
    mock = MagicMock()
    mock.start_notify, mock.stop_notify = AsyncMock(), AsyncMock()
    mock.write_gatt_char, mock.disconnect = AsyncMock(), AsyncMock()
    return mock


_STUB_TREE = {
    "homeassistant": ("const", "core", "exceptions", "config_entries"),
    "homeassistant.components": (
        "bluetooth",
        "bluetooth.match",
        "diagnostics",
        "repairs",
        "sensor",
        "binary_sensor",
        "button",
        "number",
        "switch",
    ),
    "homeassistant.helpers": (
        "aiohttp_client",
        "device_registry",
        "entity",
        "entity_platform",
        "issue_registry",
        "selector",
        "update_coordinator",
    ),
    "bleak": ("backends", "backends.device"),
}


@cache
def install_ha_stubs() -> types.ModuleType:
    """Register stub modules once before importing custom_components.tigo_cca."""
    for pkg, children in _STUB_TREE.items():
        sys.modules.setdefault(pkg, MagicMock())
        for child in children:
            sys.modules.setdefault(f"{pkg}.{child}", MagicMock())
    sys.modules.setdefault("bleak_retry_connector", MagicMock())

    sys.modules["homeassistant.components"].bluetooth = sys.modules[
        "homeassistant.components.bluetooth"
    ]
    sys.modules["homeassistant.components.repairs"].RepairsFlow = FakeRepairsFlow

    c = types.ModuleType("homeassistant.const")
    c.Platform, c.PERCENTAGE = MagicMock(), "%"
    c.EntityCategory = types.SimpleNamespace(CONFIG="config", DIAGNOSTIC="diagnostic")
    c.UnitOfElectricCurrent = MagicMock(AMPERE="A")
    c.UnitOfElectricPotential = MagicMock(VOLT="V")
    c.UnitOfEnergy = MagicMock(KILO_WATT_HOUR="kWh")
    c.UnitOfPower = MagicMock(WATT="W")
    c.UnitOfTemperature = MagicMock(CELSIUS="°C")
    c.UnitOfTime = MagicMock(SECONDS="s")
    sys.modules["homeassistant.const"] = c

    sys.modules["homeassistant.core"].callback = lambda fn: fn
    sys.modules["homeassistant.exceptions"].HomeAssistantError = FakeHomeAssistantError
    sys.modules["homeassistant.config_entries"].ConfigFlow = FakeConfigFlow

    dev_reg = sys.modules["homeassistant.helpers.device_registry"]
    dev_reg.DeviceInfo = FakeDeviceInfo
    dev_reg.async_get_device_id_by_identifier = lambda _h, ident, *, config_entry_id: (
        f"dev_id_{config_entry_id}_{ident[1]}"
    )

    sel = sys.modules["homeassistant.helpers.selector"]
    sel.SelectSelector = FakeSelectSelector
    sel.SelectSelectorConfig = sel.TextSelectorConfig = types.SimpleNamespace
    sel.SelectSelectorMode = types.SimpleNamespace(DROPDOWN="dropdown")
    sel.TextSelector = FakeTextSelector
    sel.TextSelectorType = types.SimpleNamespace(PASSWORD="password")

    sys.modules[
        "homeassistant.helpers.entity"
    ].EntityDescription = FakeEntityDescription
    uc = sys.modules["homeassistant.helpers.update_coordinator"]
    uc.CoordinatorEntity = FakeCoordinatorEntity
    uc.DataUpdateCoordinator = FakeDataUpdateCoordinator
    uc.UpdateFailed = FakeHomeAssistantError

    ha_sensor = sys.modules["homeassistant.components.sensor"]
    ha_sensor.SensorEntityDescription = FakeSensorEntityDescription
    ha_sensor.SensorEntity, ha_sensor.RestoreSensor = object, FakeRestoreSensor

    for comp, desc_name, entity_name in (
        ("binary_sensor", "BinarySensorEntityDescription", "BinarySensorEntity"),
        ("button", "ButtonEntityDescription", "ButtonEntity"),
        ("switch", "SwitchEntityDescription", "SwitchEntity"),
    ):
        mod = sys.modules[f"homeassistant.components.{comp}"]
        setattr(mod, desc_name, FakeEntityDescription)
        setattr(mod, entity_name, object)

    ha_num = sys.modules["homeassistant.components.number"]
    ha_num.NumberEntityDescription = FakeNumberEntityDescription
    ha_num.NumberEntity = object
    ha_num.NumberDeviceClass = MagicMock(VOLTAGE="voltage")
    ha_num.NumberMode = MagicMock(BOX="box")

    sys.modules["homeassistant.components.diagnostics"].async_redact_data = _fake_redact
    sys.modules["bleak"].BleakClient = MagicMock
    sys.modules["bleak.backends.device"].BLEDevice = MagicMock
    sys.modules["bleak_retry_connector"].establish_connection = AsyncMock(
        side_effect=make_default_ble_mock
    )
    return c


ha_const = install_ha_stubs()


def make_entry(
    *,
    unique_id: str = "04C05B8078F5",
    entry_id: str = "entry1",
    origin: str = "http://cca.local",
    **extra: Any,
) -> MagicMock:
    return MagicMock(
        entry_id=entry_id, unique_id=unique_id, data={"web_origin": origin, **extra}
    )


def make_coordinator(
    hass: MagicMock | None = None,
    entry: MagicMock | None = None,
    **extra: Any,
) -> Any:
    from custom_components.tigo_cca.coordinator import TigoCoordinator

    return TigoCoordinator(
        hass if hass is not None else MagicMock(),
        entry if entry is not None else make_entry(**extra),
    )


def stub_coordinator_client(
    coord: Any, *, diagnostics: bool = True, **transport_returns: Any
) -> None:
    coord.client.async_fetch_device_info = AsyncMock()
    coord.client.async_fetch_discovery = AsyncMock(return_value=False)
    if diagnostics:
        coord.client.async_fetch_diagnostics = AsyncMock(return_value=False)
    names = {
        "mesh_nodes",
        "mesh_sysconfig",
        "version_cache",
        "gateway_versions",
        "gateway_cfg",
        "gateway_disc",
        *transport_returns,
    }
    for name in names:
        val = transport_returns.get(name, {})
        setattr(
            coord.client.transport,
            name,
            val if callable(val) else AsyncMock(return_value=val),
        )


def find_desc(descs: Any, key: str) -> Any:
    return next(d for d in descs if d.key == key)


def html_table(headers: str, *rows: str, title: str = "") -> str:
    cols = headers.split("|")
    banner = f'<tr><th colspan="{len(cols)}">{title}</th></tr>' if title else ""
    th = "".join(f"<th>{h}</th>" for h in cols)
    trs = "".join(
        "<tr>" + "".join(f"<td>{c}</td>" for c in r.split("|")) + "</tr>" for r in rows
    )
    return f"<table>{banner}<tr>{th}</tr>{trs}</table>"


async def setup_entities(plat: Any, entry: Any, hass: Any = None) -> list[Any]:
    added: list[Any] = []
    await plat.async_setup_entry(hass or MagicMock(), entry, added.extend)
    return added


class FakeHttpResponse:
    def __init__(
        self,
        body: str | bytes = b'{"code": 0}',
        *,
        status: int = 200,
        delay: float = 0.0,
        on_enter: Any = None,
        on_exit: Any = None,
    ) -> None:
        self._body = body.encode() if isinstance(body, str) else body
        self.status = status
        self._delay, self._on_enter, self._on_exit = delay, on_enter, on_exit

    async def __aenter__(self) -> Self:
        if self._on_enter is not None:
            self._on_enter()
        if self._delay:
            await asyncio.sleep(self._delay)
        return self

    async def __aexit__(self, *_args: object) -> None:
        if self._on_exit is not None:
            self._on_exit()

    @property
    def content(self) -> Self:
        return self

    async def iter_chunked(self, _size: int) -> Any:
        yield self._body
