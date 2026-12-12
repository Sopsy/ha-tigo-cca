"""Installer-gated HTTP action buttons for the Tigo CCA."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from homeassistant.components.button import (
    ButtonDeviceClass,
    ButtonEntity,
    ButtonEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import CcaWebClient
from .const import Report
from .coordinator import TigoConfigEntry
from .entity import TigoCcaEntity, async_run_cca_command, default_translation_key

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class TigoCcaButtonDescription(ButtonEntityDescription):
    """Describe an installer-gated Tigo CCA action button."""

    press_fn: Callable[[CcaWebClient], Awaitable[None]]
    refresh_reports: tuple[Report, ...] | None = None
    entity_category: EntityCategory = EntityCategory.CONFIG

    def __post_init__(self) -> None:
        default_translation_key(self)


CCA_BUTTONS: tuple[TigoCcaButtonDescription, ...] = (
    TigoCcaButtonDescription(
        key="reboot_cca",
        device_class=ButtonDeviceClass.RESTART,
        press_fn=lambda c: c.async_reboot_cca(),
    ),
    TigoCcaButtonDescription(
        key="sync_cloud_now",
        refresh_reports=(),
        press_fn=lambda c: c.async_sync_cloud_now(),
    ),
    TigoCcaButtonDescription(
        key="start_discovery",
        refresh_reports=(Report.DISCOVERY, Report.GATEWAY_DISCOVERY),
        press_fn=lambda c: c.async_start_discovery(),
    ),
    TigoCcaButtonDescription(
        key="test_gateways",
        entity_category=EntityCategory.DIAGNOSTIC,
        refresh_reports=(
            Report.DISCOVERY,
            Report.INVENTORY,
            Report.GATEWAY_CONFIG,
            Report.GATEWAY_VERSIONS,
        ),
        press_fn=lambda c: c.async_test_gateways(),
    ),
    TigoCcaButtonDescription(
        key="turn_modules_on",
        entity_registry_enabled_default=False,
        refresh_reports=(Report.PV_OFF, Report.TAP_PV_OFF, Report.POWER),
        press_fn=lambda c: c.async_turn_modules_on(),
    ),
    TigoCcaButtonDescription(
        key="enable_data_logging",
        entity_registry_enabled_default=False,
        press_fn=lambda c: c.async_enable_data_logging(),
    ),
    TigoCcaButtonDescription(
        key="run_network_test",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        refresh_reports=(Report.NETWORK,),
        press_fn=lambda c: c.async_run_network_test(),
    ),
)


class TigoCcaButton(TigoCcaEntity, ButtonEntity):
    """Installer-gated button entity on the Tigo CCA hub."""

    entity_description: TigoCcaButtonDescription

    async def async_press(self) -> None:
        """Handle button press."""
        await async_run_cca_command(
            self.entity_description.press_fn(self.coordinator.client)
        )
        if self.entity_description.refresh_reports is not None:
            if self.entity_description.refresh_reports:
                self.coordinator.invalidate_reports(
                    *self.entity_description.refresh_reports
                )
            await self.coordinator.async_request_refresh()


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TigoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up installer-gated Tigo CCA buttons."""
    coordinator = entry.runtime_data
    if not coordinator.installer_access:
        return
    async_add_entities(TigoCcaButton(coordinator, d) for d in CCA_BUTTONS)
