"""The local HTTP Tigo CCA integration."""

from __future__ import annotations

import asyncio

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import DeviceEntry

from . import binary_sensor, button, number, sensor, switch
from .const import CONF_WEB_ORIGIN, DOMAIN, ISSUE_HTTP_UNAVAILABLE, PLATFORMS
from .coordinator import TigoConfigEntry, TigoCoordinator

_PRELOADED_PLATFORMS = (binary_sensor, button, number, sensor, switch)


async def _async_initial_refresh(coordinator: TigoCoordinator) -> None:
    """Populate initial reports and follow up if discovered child entities add new ones."""
    await coordinator.async_request_refresh()
    for _ in range(3):
        await asyncio.sleep(0)
        if coordinator.has_unpolled_requested_reports():
            await coordinator.async_request_refresh()
            break


async def async_setup_entry(hass: HomeAssistant, entry: TigoConfigEntry) -> bool:
    """Set up an HTTP entry without registering a Bluetooth listener."""
    if not entry.data.get(CONF_WEB_ORIGIN):
        raise ConfigEntryError("Reconfigure Tigo CCA and enter its local web address.")
    coordinator = TigoCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # DEVICE_INFO in each status poll refreshes /tmp/ApLastUse, even if all
    # entities are disabled. Share the coordinator timer with normal polling.
    entry.async_on_unload(coordinator.async_add_listener(lambda: None))
    entry.async_create_background_task(
        hass,
        _async_initial_refresh(coordinator),
        "tigo_cca_initial_refresh",
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: TigoConfigEntry) -> bool:
    """Unload a Tigo CCA config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        ir.async_delete_issue(
            hass, DOMAIN, f"{ISSUE_HTTP_UNAVAILABLE}_{entry.entry_id}"
        )
    return unloaded


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: TigoConfigEntry, device_entry: DeviceEntry
) -> bool:
    """Allow removing a stale TAP or TS4 device if it is no longer active."""
    coordinator = config_entry.runtime_data
    state = coordinator.state
    active_ids = {coordinator.hub_id, state.serial}
    active_ids.update(state.active_tap_macs())
    active_ids.update(state.active_module_macs())
    domain_ids = [
        identifier
        for domain, identifier in device_entry.identifiers
        if domain == DOMAIN
    ]
    if any(identifier in active_ids for identifier in domain_ids):
        return False
    forget = getattr(coordinator, "forget_device", None)
    if callable(forget):
        for identifier in domain_ids:
            forget(identifier)
    return True
