"""Binary sensor entities for the Tigo CCA integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import TigoConfigEntry
from .entity import TigoCcaEntity
from .models import CcaSystemData

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class TigoCcaBinarySensorDescription(BinarySensorEntityDescription):
    """Describe a Tigo CCA binary sensor."""

    is_on_fn: Callable[[CcaSystemData], bool | None]


CCA_BINARY_SENSORS: tuple[TigoCcaBinarySensorDescription, ...] = (
    TigoCcaBinarySensorDescription(
        key="internet_ok",
        translation_key="internet_ok",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        is_on_fn=lambda s: s.internet_ok,
    ),
    TigoCcaBinarySensorDescription(
        key="gateway_comm_ok",
        translation_key="gateway_comm_ok",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        is_on_fn=lambda s: s.gateway_comm_ok,
    ),
    TigoCcaBinarySensorDescription(
        key="modules_comm_ok",
        translation_key="modules_comm_ok",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        is_on_fn=lambda s: s.modules_comm_ok,
    ),
    TigoCcaBinarySensorDescription(
        key="cellular_up",
        translation_key="cellular_up",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        is_on_fn=lambda s: s.cellular_up,
    ),
    TigoCcaBinarySensorDescription(
        key="inverter_ok",
        translation_key="inverter_ok",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        is_on_fn=lambda s: s.inverter_ok,
    ),
)


class TigoCcaBinarySensor(TigoCcaEntity, BinarySensorEntity):
    """CCA hub binary sensor entity."""

    entity_description: TigoCcaBinarySensorDescription

    @property
    def is_on(self) -> bool | None:
        """Return True if the binary sensor is on."""
        return self.entity_description.is_on_fn(self.coordinator.state)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TigoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Tigo CCA binary sensors."""
    coordinator = entry.runtime_data
    async_add_entities(TigoCcaBinarySensor(coordinator, d) for d in CCA_BINARY_SENSORS)
