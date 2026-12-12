"""Installer-gated switch entities for the Tigo CCA."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN, Report
from .coordinator import TigoConfigEntry, TigoCoordinator
from .entity import TigoCcaEntity, async_run_cca_command, default_translation_key
from .models import CcaSystemData

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class TigoCcaSwitchDescription(SwitchEntityDescription):
    """Describe an installer-gated Tigo CCA switch."""

    value_fn: Callable[[CcaSystemData], bool | None]
    turn_on_fn: Callable[[TigoCoordinator], Awaitable[None]]
    turn_off_fn: Callable[[TigoCoordinator], Awaitable[None]] | None = None
    reports: tuple[Report, ...] = ()
    entity_category: EntityCategory = EntityCategory.CONFIG

    def __post_init__(self) -> None:
        default_translation_key(self)


CCA_SWITCHES: tuple[TigoCcaSwitchDescription, ...] = (
    TigoCcaSwitchDescription(
        key="cloud_upload",
        value_fn=lambda s: s.cloud_upload_enabled,
        turn_on_fn=lambda coord: coord.async_set_cloud_upload(True),
        turn_off_fn=lambda coord: coord.async_set_cloud_upload(False),
    ),
    TigoCcaSwitchDescription(
        key="pv_off",
        reports=(Report.PV_OFF,),
        value_fn=lambda s: s.pv_off_active,
        turn_on_fn=lambda coord: coord.async_set_pv_off(True),
        turn_off_fn=lambda coord: coord.async_set_pv_off(False),
    ),
    TigoCcaSwitchDescription(
        key="ac_loss",
        reports=(Report.AC_LOSS,),
        value_fn=lambda s: s.ac_loss_enabled,
        turn_on_fn=lambda coord: coord.async_set_ac_loss(True),
        turn_off_fn=lambda coord: coord.async_set_ac_loss(False),
    ),
    TigoCcaSwitchDescription(
        key="ssh_access",
        reports=(Report.SSH,),
        value_fn=lambda s: s.ssh_enabled,
        turn_on_fn=lambda coord: coord.async_start_ssh(),
    ),
)


class TigoCcaSwitch(TigoCcaEntity, SwitchEntity):
    """Installer-gated switch entity on the Tigo CCA hub."""

    entity_description: TigoCcaSwitchDescription

    @property
    def available(self) -> bool:
        """Return False for SSH access until an endpoint confirms its state."""
        return super().available and (
            self.entity_description.key != "ssh_access"
            or self.coordinator.state.ssh_enabled is not None
        )

    @property
    def is_on(self) -> bool | None:
        """Return True if the switch is currently on."""
        return self.entity_description.value_fn(self.coordinator.state)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the switch on."""
        await async_run_cca_command(
            self.entity_description.turn_on_fn(self.coordinator)
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the switch off."""
        action = self.entity_description.turn_off_fn
        if action is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="ssh_cannot_disable",
            )
        await async_run_cca_command(action(self.coordinator))


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TigoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up installer-gated Tigo CCA switches."""
    coordinator = entry.runtime_data
    if not coordinator.installer_access:
        return
    async_add_entities(TigoCcaSwitch(coordinator, d) for d in CCA_SWITCHES)
