"""Base entity classes for Tigo CCA, TAP gateways, and TS4 modules."""

from __future__ import annotations

from collections.abc import Awaitable

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import TigoError
from .const import DOMAIN
from .coordinator import (
    TigoCoordinator,
    build_cca_device_kwargs,
    build_tap_device_kwargs,
    build_ts4_device_kwargs,
)
from .models import TapGatewayData, Ts4ModuleData
from .web_report import PowerReportError


def default_translation_key(desc: EntityDescription) -> None:
    """Default translation_key to key on frozen EntityDescription dataclasses."""
    if desc.translation_key is None:
        object.__setattr__(desc, "translation_key", desc.key)


async def async_run_cca_command(coro: Awaitable[None]) -> None:
    """Run a CCA write command, translating transport/API errors for Home Assistant."""
    try:
        await coro
    except (TigoError, PowerReportError) as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="command_failed",
            translation_placeholders={"error": str(err)},
        ) from err


class _TigoBaseEntity(CoordinatorEntity[TigoCoordinator]):
    """Shared coordinator entity setup for CCA, TAP, and TS4 devices."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: TigoCoordinator,
        description: EntityDescription,
        unique_id: str,
    ) -> None:
        super().__init__(coordinator, context=getattr(description, "reports", ()))
        self.entity_description = description
        self._attr_unique_id = unique_id


class TigoCcaEntity(_TigoBaseEntity):
    """Base entity attached to the Tigo CCA hub device."""

    def __init__(
        self, coordinator: TigoCoordinator, description: EntityDescription
    ) -> None:
        """Initialize the CCA entity."""
        super().__init__(
            coordinator, description, f"{coordinator.hub_id}_{description.key}"
        )

    @property
    def device_info(self) -> DeviceInfo:
        """Return DeviceInfo for the Tigo CCA hub."""
        return build_cca_device_kwargs(self.coordinator)


class TigoTapEntity(_TigoBaseEntity):
    """Base entity attached to an individual Tigo TAP (Mgate) gateway device."""

    def __init__(
        self,
        coordinator: TigoCoordinator,
        tap_mac: str,
        description: EntityDescription,
    ) -> None:
        """Initialize the TAP entity."""
        self.tap_mac = tap_mac
        super().__init__(coordinator, description, f"tap_{tap_mac}_{description.key}")

    @property
    def tap(self) -> TapGatewayData | None:
        """Return the current TapGatewayData object."""
        return self.coordinator.state.taps.get(self.tap_mac)

    @property
    def available(self) -> bool:
        """Return True if the TAP gateway is active in the coordinator state."""
        return (
            super().available
            and self.tap is not None
            and self.coordinator.state.is_tap_active(self.tap_mac)
        )

    @property
    def device_info(self) -> DeviceInfo:
        """Return DeviceInfo for the Tigo TAP gateway."""
        return build_tap_device_kwargs(self.coordinator, self.tap_mac, self.tap)


class TigoTs4Entity(_TigoBaseEntity):
    """Base entity attached to an individual Tigo TS4 module device."""

    def __init__(
        self,
        coordinator: TigoCoordinator,
        module_mac: str,
        description: EntityDescription,
    ) -> None:
        """Initialize the TS4 entity."""
        self.module_mac = module_mac
        super().__init__(
            coordinator, description, f"ts4_{module_mac}_{description.key}"
        )

    @property
    def module(self) -> Ts4ModuleData | None:
        """Return the current Ts4ModuleData object."""
        return self.coordinator.state.modules.get(self.module_mac)

    @property
    def available(self) -> bool:
        """Return True if the TS4 module is active in the coordinator state."""
        return (
            super().available
            and self.module is not None
            and self.coordinator.state.is_module_active(self.module_mac)
        )

    @property
    def device_info(self) -> DeviceInfo:
        """Return DeviceInfo for the Tigo TS4 module."""
        return build_ts4_device_kwargs(self.coordinator, self.module_mac, self.module)
