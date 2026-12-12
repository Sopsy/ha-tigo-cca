"""User-confirmed recovery of an unreachable CCA web server."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .api import (
    CcaWebClient,
    TigoCcaClient,
    TigoConnectionError,
    TigoError,
    find_repair_device,
)
from .const import CONF_ADDRESS, CONF_SERIAL, DOMAIN, ISSUE_HTTP_UNAVAILABLE
from .coordinator import TigoCoordinator

_LOGGER = logging.getLogger(__name__)


class HttpRecoveryFlow(RepairsFlow):
    """Offer a reboot only while the configured CCA is unreachable over HTTP."""

    def __init__(self, entry_id: str) -> None:
        """Initialize the repair flow for a specific config entry."""
        super().__init__()
        self.entry_id = entry_id

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Start the repair flow by asking for explicit confirmation."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Recheck HTTP reachability and reboot over BLE only if still unreachable."""
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        if (
            entry is None
            or entry.disabled_by
            or not ir.async_get(self.hass).async_get_issue(DOMAIN, self.issue_id)
        ):
            return self.async_abort(reason="no_longer_available")

        errors: dict[str, str] = {}
        if user_input is not None:
            # A first-refresh failure also raises this issue: runtime_data is
            # not necessarily set. Read the current entry, not saved credentials.
            cfg = entry.data
            try:
                await CcaWebClient.from_config(self.hass, cfg).async_get_device_info()
            except TigoConnectionError:
                pass
            except TigoError:
                # Even an authentication or API error is not a rebootable outage.
                return self.async_create_entry(
                    data={}, description="check_configuration"
                )
            else:
                ir.async_delete_issue(self.hass, DOMAIN, self.issue_id)
                coordinator = getattr(entry, "runtime_data", None)
                if isinstance(coordinator, TigoCoordinator):
                    await coordinator.async_request_refresh()
                return self.async_create_entry(data={}, description="http_recovered")

            serial = cfg.get(CONF_SERIAL) or entry.unique_id
            address = cfg.get(CONF_ADDRESS)
            device = find_repair_device(self.hass, address, serial)
            if device is None:
                errors["base"] = "ble_unavailable"
            else:
                try:
                    client = TigoCcaClient(lambda: device, device.address)
                    async with asyncio.timeout(20):
                        await client.async_reboot_cca(serial)
                except Exception as err:  # noqa: BLE001 -- BLE backends use platform-specific exceptions
                    _LOGGER.debug(
                        "Could not confirm BLE reboot: %s", type(err).__name__
                    )
                    errors["base"] = "reboot_failed"
                else:
                    return self.async_create_entry(data={})

        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders={"name": entry.title},
        )


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None
) -> RepairsFlow:
    """Create the fix flow for an HTTP-unavailable Tigo CCA issue."""
    entry_id = data.get("entry_id") if data else None
    if (
        not isinstance(entry_id, str)
        or issue_id != f"{ISSUE_HTTP_UNAVAILABLE}_{entry_id}"
    ):
        raise ValueError(f"Unknown Tigo CCA repair: {issue_id}")
    return HttpRecoveryFlow(entry_id)
