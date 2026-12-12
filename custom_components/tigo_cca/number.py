"""Installer-gated number entities for the Tigo CCA."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.const import EntityCategory, UnitOfElectricPotential
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import (
    HW_VOUT_LIMIT_MAX,
    HW_VOUT_LIMIT_MIN,
    HW_VOUT_LIMIT_STEP,
    Report,
)
from .coordinator import TigoConfigEntry, TigoCoordinator
from .entity import TigoCcaEntity, async_run_cca_command, default_translation_key
from .models import CcaSystemData

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class TigoCcaNumberDescription(NumberEntityDescription):
    """Describe an installer-gated Tigo CCA number entity."""

    value_fn: Callable[[CcaSystemData], float | None]
    set_value_fn: Callable[[TigoCoordinator, float], Awaitable[None]]
    reports: tuple[Report, ...] = (Report.VOUT_LIMIT,)
    entity_category: EntityCategory = EntityCategory.CONFIG

    def __post_init__(self) -> None:
        default_translation_key(self)


CCA_NUMBERS: tuple[TigoCcaNumberDescription, ...] = (
    TigoCcaNumberDescription(
        key="hw_vout_limit",
        device_class=NumberDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        native_min_value=HW_VOUT_LIMIT_MIN,
        native_max_value=HW_VOUT_LIMIT_MAX,
        native_step=HW_VOUT_LIMIT_STEP,
        mode=NumberMode.BOX,
        value_fn=lambda s: s.hw_vout_limit,
        set_value_fn=lambda coord, val: coord.async_set_hw_vout_limit(val),
    ),
)


class TigoCcaNumber(TigoCcaEntity, NumberEntity):
    """Installer-gated number entity on the Tigo CCA hub."""

    entity_description: TigoCcaNumberDescription

    @property
    def native_value(self) -> float | None:
        """Return the current configured value."""
        return self.entity_description.value_fn(self.coordinator.state)

    async def async_set_native_value(self, value: float) -> None:
        """Apply a new numeric setting to the CCA."""
        await async_run_cca_command(
            self.entity_description.set_value_fn(self.coordinator, value)
        )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TigoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up installer-gated Tigo CCA number entities."""
    coordinator = entry.runtime_data
    if not coordinator.installer_access:
        return
    async_add_entities(TigoCcaNumber(coordinator, d) for d in CCA_NUMBERS)
