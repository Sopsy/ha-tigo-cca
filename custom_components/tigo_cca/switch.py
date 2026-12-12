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

from .api import TigoError
from .const import DOMAIN, Report
from .coordinator import TigoConfigEntry, TigoCoordinator
from .entity import TigoCcaEntity
from .models import CcaSystemData
from .web_report import PowerReportError

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class TigoCcaSwitchDescription(SwitchEntityDescription):
    """Describe an installer-gated Tigo CCA switch."""

    value_fn: Callable[[CcaSystemData], bool | None]
    turn_on_fn: Callable[[TigoCoordinator], Awaitable[None]]
    turn_off_fn: Callable[[TigoCoordinator], Awaitable[None]] | None = None
    reports: tuple[Report, ...] = ()


CCA_SWITCHES: tuple[TigoCcaSwitchDescription, ...] = (
    TigoCcaSwitchDescription(
        key="cloud_upload",
        translation_key="cloud_upload",
        entity_category=EntityCategory.CONFIG,
        value_fn=lambda s: s.cloud_upload_enabled,
        turn_on_fn=lambda coord: coord.async_set_cloud_upload(True),
        turn_off_fn=lambda coord: coord.async_set_cloud_upload(False),
    ),
    TigoCcaSwitchDescription(
        key="pv_off",
        reports=(Report.PV_OFF,),
        translation_key="pv_off",
        entity_category=EntityCategory.CONFIG,
        value_fn=lambda s: s.pv_off_active,
        turn_on_fn=lambda coord: coord.async_set_pv_off(True),
        turn_off_fn=lambda coord: coord.async_set_pv_off(False),
    ),
    TigoCcaSwitchDescription(
        key="ac_loss",
        reports=(Report.AC_LOSS,),
        translation_key="ac_loss",
        entity_category=EntityCategory.CONFIG,
        value_fn=lambda s: s.ac_loss_enabled,
        turn_on_fn=lambda coord: coord.async_set_ac_loss(True),
        turn_off_fn=lambda coord: coord.async_set_ac_loss(False),
    ),
    TigoCcaSwitchDescription(
        key="ssh_access",
        reports=(Report.SSH,),
        translation_key="ssh_access",
        entity_category=EntityCategory.CONFIG,
        value_fn=lambda s: s.ssh_enabled,
        turn_on_fn=lambda coord: coord.async_start_ssh(),
    ),
)


class TigoCcaSwitch(TigoCcaEntity, SwitchEntity):
    """Installer-gated switch entity on the Tigo CCA hub."""

    entity_description: TigoCcaSwitchDescription

    @property
    def available(self) -> bool:
        return super().available and (
            self.entity_description.key != "ssh_access"
            or self.coordinator.state.ssh_enabled is not None
        )

    @property
    def is_on(self) -> bool | None:
        """Return True if the switch is currently on."""
        return self.entity_description.value_fn(self.coordinator.state)

    async def _async_apply(
        self, action: Callable[[TigoCoordinator], Awaitable[None]]
    ) -> None:
        """Execute switch state transition with translated Home Assistant errors."""
        try:
            await action(self.coordinator)
        except (TigoError, PowerReportError) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": str(err)},
            ) from err

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the switch on."""
        await self._async_apply(self.entity_description.turn_on_fn)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the switch off."""
        action = self.entity_description.turn_off_fn
        if action is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="ssh_cannot_disable",
            )
        await self._async_apply(action)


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
