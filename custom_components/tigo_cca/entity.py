"""Base entity classes for Tigo CCA, TAP gateways, and TS4 modules."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import (
    TigoCoordinator,
    build_cca_device_kwargs,
    build_tap_device_kwargs,
    build_ts4_device_kwargs,
)
from .models import TapGatewayData, Ts4ModuleData


class TigoCcaEntity(CoordinatorEntity[TigoCoordinator]):
    """Base entity attached to the Tigo CCA hub device."""

    _attr_has_entity_name = True

    def __init__(
        self, coordinator: TigoCoordinator, description: EntityDescription
    ) -> None:
        """Initialize the CCA entity."""
        super().__init__(coordinator, context=getattr(description, "reports", ()))
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.hub_id}_{description.key}"

    @property
    def device_info(self) -> DeviceInfo:
        """Return DeviceInfo for the Tigo CCA hub."""
        return build_cca_device_kwargs(self.coordinator)


class TigoTapEntity(CoordinatorEntity[TigoCoordinator]):
    """Base entity attached to an individual Tigo TAP (Mgate) gateway device."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: TigoCoordinator,
        tap_mac: str,
        description: EntityDescription,
    ) -> None:
        """Initialize the TAP entity."""
        super().__init__(
            coordinator,
            context=getattr(description, "reports", ()),
        )
        self.tap_mac = tap_mac
        self.entity_description = description
        self._attr_unique_id = f"tap_{tap_mac}_{description.key}"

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
        return build_tap_device_kwargs(
            self.coordinator, self.tap_mac, self.tap
        )


class TigoTs4Entity(CoordinatorEntity[TigoCoordinator]):
    """Base entity attached to an individual Tigo TS4 module device."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: TigoCoordinator,
        module_mac: str,
        description: EntityDescription,
    ) -> None:
        """Initialize the TS4 entity."""
        super().__init__(
            coordinator,
            context=getattr(description, "reports", ()),
        )
        self.module_mac = module_mac
        self.entity_description = description
        self._attr_unique_id = f"ts4_{module_mac}_{description.key}"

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
        return build_ts4_device_kwargs(
            self.coordinator, self.module_mac, self.module
        )
