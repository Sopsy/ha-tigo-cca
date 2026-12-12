"""Diagnostics support for the Tigo CCA integration."""

from __future__ import annotations

from dataclasses import fields, is_dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntry

from .const import (
    CONF_ADDRESS,
    CONF_POWERSETS_PASSWORD,
    CONF_SERIAL,
    CONF_WEB_ORIGIN,
    CONF_WEB_PASSWORD,
    CONF_WEB_USERNAME,
    DOMAIN,
)
from .coordinator import TigoConfigEntry

TO_REDACT = {
    CONF_ADDRESS,
    CONF_POWERSETS_PASSWORD,
    CONF_SERIAL,
    CONF_WEB_ORIGIN,
    CONF_WEB_PASSWORD,
    CONF_WEB_USERNAME,
    "gateway_mac",
    "barcode",
    "ip_address",
    "mac",
    "mac_address",
    "password",
    "parent_mac",
    "serial",
    "serial_number",
    "title",
    "unique_id",
    "wifi_ssid",
    "cellular_carrier",
    "iccid",
}


def _serialize(obj: Any) -> Any:
    """Serialize dataclasses while omitting internal cache fields in one pass."""
    if isinstance(obj, datetime):
        return obj.isoformat()
    if is_dataclass(obj) and not isinstance(obj, type):
        return {
            item.name: _serialize(getattr(obj, item.name))
            for item in fields(obj)
            if not item.name.startswith("_")
        }
    if isinstance(obj, dict):
        return {
            k: _serialize(v)
            for k, v in obj.items()
            if not str(k).startswith("_")
        }
    if isinstance(obj, (list, tuple)):
        return [_serialize(item) for item in obj]
    return obj


def _redact_module_dict(mod: Any, mod_dict: dict[str, Any]) -> dict[str, Any]:
    """Redact fallback 6-hex MAC suffix labels on unlabelled modules."""
    mac = getattr(mod, "mac", "")
    suffix = mac[-6:] if isinstance(mac, str) and len(mac) >= 6 else ""
    if suffix and getattr(mod, "label", None) == suffix:
        mod_dict["label"] = "**REDACTED**"
        traceroute = mod_dict.get("traceroute")
        if isinstance(traceroute, str) and suffix in traceroute:
            mod_dict["traceroute"] = traceroute.replace(suffix, "**REDACTED**")
    return mod_dict


def _serialize_and_redact_state(state: Any) -> dict[str, Any]:
    """Convert CcaSystemData to a dict and redact MAC-keyed dictionaries and fields."""
    raw = _serialize(state)
    active_taps = [
        tap_dict
        for mac, tap_dict in raw["taps"].items()
        if state.is_tap_active(mac)
    ]
    active_modules = [
        _redact_module_dict(state.modules.get(mac), mod_dict)
        for mac, mod_dict in raw["modules"].items()
        if state.is_module_active(mac)
    ]
    raw["taps"] = {
        f"tap_{idx}": tap_dict
        for idx, tap_dict in enumerate(active_taps, start=1)
    }
    raw["modules"] = {
        f"module_{idx}": mod_dict
        for idx, mod_dict in enumerate(active_modules, start=1)
    }
    return async_redact_data(raw, TO_REDACT)


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: TigoConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a Tigo CCA config entry."""
    coordinator = entry.runtime_data
    return {
        "entry": async_redact_data(entry.as_dict(), TO_REDACT),
        "state": _serialize_and_redact_state(coordinator.state),
    }


async def async_get_device_diagnostics(
    hass: HomeAssistant, entry: TigoConfigEntry, device: DeviceEntry
) -> dict[str, Any]:
    """Return diagnostics for a specific CCA, TAP, or TS4 device."""
    coordinator = entry.runtime_data
    dev_id = next(
        (ident for domain, ident in device.identifiers if domain == DOMAIN),
        None,
    )
    if (
        dev_id
        and dev_id in coordinator.state.taps
        and coordinator.state.is_tap_active(dev_id)
    ):
        tap = coordinator.state.taps[dev_id]
        return {
            "device_type": "tap",
            "tap": async_redact_data(_serialize(tap), TO_REDACT),
        }
    if (
        dev_id
        and dev_id in coordinator.state.modules
        and coordinator.state.is_module_active(dev_id)
    ):
        mod = coordinator.state.modules[dev_id]
        return {
            "device_type": "ts4",
            "module": async_redact_data(
                _redact_module_dict(mod, _serialize(mod)), TO_REDACT
            ),
            "derived": {
                "model": mod.model,
                "pout": mod.pout,
                "iout": mod.iout,
                "recovered_power": mod.recovered_power,
                "ts4_power_consumption": mod.ts4_power_consumption,
                "buck_ratio": mod.buck_ratio,
                "efficiency": mod.efficiency,
                "impedance": mod.impedance,
                "pwm_percent": mod.pwm_percent,
            },
        }
    return {
        "device_type": "cca",
        "state": _serialize_and_redact_state(coordinator.state),
    }
