"""Sensor entities for Tigo CCA, TAP gateways, and TS4 modules."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorEntity,
    SensorDeviceClass,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import UNIT_OHM, Report
from .coordinator import TigoConfigEntry
from .entity import TigoCcaEntity, TigoTapEntity, TigoTs4Entity
from .models import CcaSystemData, TapGatewayData, Ts4ModuleData

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class TigoCcaSensorDescription(SensorEntityDescription):
    """Describe a Tigo CCA hub sensor."""

    value_fn: Callable[[CcaSystemData], Any]
    reports: tuple[Report, ...] = (Report.POWER,)
    entity_category: EntityCategory | None = EntityCategory.DIAGNOSTIC
    entity_registry_enabled_default: bool = False


@dataclass(frozen=True, kw_only=True)
class TigoTapSensorDescription(SensorEntityDescription):
    """Describe a Tigo TAP gateway sensor."""

    value_fn: Callable[[TapGatewayData], Any]
    reports: tuple[Report, ...] = (Report.POWER,)
    entity_category: EntityCategory | None = EntityCategory.DIAGNOSTIC
    entity_registry_enabled_default: bool = False


@dataclass(frozen=True, kw_only=True)
class TigoTs4SensorDescription(SensorEntityDescription):
    """Describe a Tigo TS4 module sensor."""

    value_fn: Callable[[Ts4ModuleData], Any]
    reports: tuple[Report, ...] = (Report.POWER,)
    entity_category: EntityCategory | None = EntityCategory.DIAGNOSTIC
    entity_registry_enabled_default: bool = False


CCA_SENSORS: tuple[TigoCcaSensorDescription, ...] = (
    TigoCcaSensorDescription(
        key="total_pin",
        translation_key="total_pin",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda s: s.total_pin,
    ),
    TigoCcaSensorDescription(
        key="total_pout",
        translation_key="total_pout",
        entity_category=None,
        entity_registry_enabled_default=True,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda s: s.total_pout,
    ),
    TigoCcaSensorDescription(
        key="total_ts4_consumption",
        translation_key="total_ts4_consumption",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        value_fn=lambda s: s.total_ts4_consumption,
    ),
    TigoCcaSensorDescription(
        key="total_recovered_power",
        translation_key="total_recovered_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda s: s.total_recovered_power,
    ),
    TigoCcaSensorDescription(
        key="total_energy_kwh",
        translation_key="total_energy_kwh",
        entity_category=None,
        entity_registry_enabled_default=True,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=3,
        value_fn=lambda s: s.total_energy_kwh,
    ),
    TigoCcaSensorDescription(
        key="recovered_energy_kwh",
        translation_key="recovered_energy_kwh",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=3,
        value_fn=lambda s: s.recovered_energy_kwh,
    ),
    TigoCcaSensorDescription(
        key="optimizing_modules_count",
        translation_key="optimizing_modules_count",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda s: s.optimizing_modules_count,
    ),
    TigoCcaSensorDescription(
        key="array_mismatch_pct",
        translation_key="array_mismatch_pct",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda s: s.array_mismatch_pct,
    ),
    TigoCcaSensorDescription(
        key="max_temp",
        translation_key="max_temp",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda s: s.max_temp,
    ),
    TigoCcaSensorDescription(
        key="avg_temp",
        translation_key="avg_temp",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda s: s.avg_temp,
    ),
    TigoCcaSensorDescription(
        key="avg_rssi",
        translation_key="avg_rssi",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda s: s.avg_rssi,
    ),
    TigoCcaSensorDescription(
        key="min_rssi",
        translation_key="min_rssi",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda s: s.min_rssi,
    ),
    TigoCcaSensorDescription(
        key="found_modules",
        reports=(),
        translation_key="found_modules",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda s: s.found_modules,
    ),
    TigoCcaSensorDescription(
        key="total_modules",
        reports=(),
        translation_key="total_modules",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda s: s.total_modules,
    ),
    TigoCcaSensorDescription(
        key="found_gateways",
        reports=(Report.DISCOVERY,),
        translation_key="found_gateways",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda s: s.found_gateways,
    ),
    TigoCcaSensorDescription(
        key="total_gateways",
        reports=(Report.DISCOVERY,),
        translation_key="total_gateways",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda s: s.total_gateways,
    ),
    TigoCcaSensorDescription(
        key="discovery_percent",
        reports=(Report.DISCOVERY,),
        translation_key="discovery_percent",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda s: s.discovery_percent,
    ),
    TigoCcaSensorDescription(
        key="last_discovery_update",
        reports=(Report.DISCOVERY,),
        translation_key="last_discovery_update",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda s: s.last_discovery_update,
    ),
    TigoCcaSensorDescription(
        key="last_web_report_update",
        translation_key="last_web_report_update",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda s: s.last_web_report_update,
    ),
    TigoCcaSensorDescription(
        key="enemies_count",
        reports=(Report.DISCOVERY,),
        translation_key="enemies_count",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda s: s.enemies_count,
    ),
    TigoCcaSensorDescription(
        key="ip_address",
        reports=(Report.NETWORK,),
        translation_key="ip_address",
        value_fn=lambda s: s.ip_address,
    ),
    TigoCcaSensorDescription(
        key="network_type",
        reports=(Report.NETWORK,),
        translation_key="network_type",
        value_fn=lambda s: s.network_type,
    ),
    TigoCcaSensorDescription(
        key="wifi_ssid",
        reports=(Report.NETWORK,),
        translation_key="wifi_ssid",
        value_fn=lambda s: s.wifi_ssid,
    ),
    TigoCcaSensorDescription(
        key="led_colour",
        reports=(Report.LED,),
        translation_key="led_colour",
        value_fn=lambda s: s.led_colour,
    ),
    TigoCcaSensorDescription(
        key="led_status",
        reports=(Report.LED,),
        translation_key="led_status",
        value_fn=lambda s: s.led_status,
    ),
    TigoCcaSensorDescription(
        key="last_cloud_sync",
        reports=(),
        translation_key="last_cloud_sync",
        value_fn=lambda s: s.last_cloud_sync,
    ),
    TigoCcaSensorDescription(
        key="cellular_carrier",
        reports=(Report.CELLULAR,),
        translation_key="cellular_carrier",
        value_fn=lambda s: s.cellular_carrier,
    ),
    TigoCcaSensorDescription(
        key="cellular_signal",
        reports=(Report.CELLULAR,),
        translation_key="cellular_signal",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda s: s.cellular_signal,
    ),
)

TAP_SENSORS: tuple[TigoTapSensorDescription, ...] = (
    TigoTapSensorDescription(
        key="connected_modules",
        reports=(),
        translation_key="connected_modules",
        entity_registry_enabled_default=True,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda t: t.connected_modules,
    ),
    TigoTapSensorDescription(
        key="total_power",
        translation_key="total_power",
        entity_category=None,
        entity_registry_enabled_default=True,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda t: t.total_power,
    ),
    TigoTapSensorDescription(
        key="recovered_power",
        translation_key="recovered_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda t: t.recovered_power,
    ),
    TigoTapSensorDescription(
        key="energy_kwh",
        translation_key="energy_kwh",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=3,
        value_fn=lambda t: t.energy_kwh,
    ),
    TigoTapSensorDescription(
        key="tap_recovered_energy_kwh",
        translation_key="tap_recovered_energy_kwh",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=3,
        value_fn=lambda t: t.recovered_energy_kwh,
    ),
    TigoTapSensorDescription(
        key="avg_rssi",
        translation_key="avg_rssi",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda t: t.avg_rssi,
    ),
    TigoTapSensorDescription(
        key="discovery_mode",
        reports=(Report.GATEWAY_DISCOVERY,),
        translation_key="discovery_mode",
        value_fn=lambda t: t.discovery_mode,
    ),
    TigoTapSensorDescription(
        key="channel",
        translation_key="channel",
        reports=(Report.GATEWAY_CONFIG,),
        value_fn=lambda t: t.channel,
    ),
    TigoTapSensorDescription(
        key="active_status",
        reports=(Report.GATEWAY_CONFIG,),
        translation_key="active_status",
        value_fn=lambda t: t.active_status,
    ),
    TigoTapSensorDescription(
        key="pv_off_state",
        reports=(Report.TAP_PV_OFF,),
        translation_key="pv_off_state",
        value_fn=lambda t: t.pv_off_state,
    ),
)

TS4_SENSORS: tuple[TigoTs4SensorDescription, ...] = (
    TigoTs4SensorDescription(
        key="energy_kwh",
        translation_key="energy_kwh",
        entity_category=None,
        entity_registry_enabled_default=True,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=3,
        value_fn=lambda m: m.energy_kwh,
    ),
    TigoTs4SensorDescription(
        key="ts4_recovered_energy_kwh",
        translation_key="ts4_recovered_energy_kwh",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=3,
        value_fn=lambda m: m.recovered_energy_kwh,
    ),
    TigoTs4SensorDescription(
        key="serial_number",
        reports=(),
        translation_key="serial_number",
        value_fn=lambda m: m.barcode,
    ),
    TigoTs4SensorDescription(
        key="vin",
        translation_key="vin",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        value_fn=lambda m: m.vin,
    ),
    TigoTs4SensorDescription(
        key="vout",
        translation_key="vout",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        value_fn=lambda m: m.vout,
    ),
    TigoTs4SensorDescription(
        key="iin",
        translation_key="iin",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        value_fn=lambda m: m.iin,
    ),
    TigoTs4SensorDescription(
        key="iout",
        translation_key="iout",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        value_fn=lambda m: m.iout,
    ),
    TigoTs4SensorDescription(
        key="pin",
        translation_key="pin",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda m: m.pin,
    ),
    TigoTs4SensorDescription(
        key="pout",
        translation_key="pout",
        entity_category=None,
        entity_registry_enabled_default=True,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda m: m.pout,
    ),
    TigoTs4SensorDescription(
        key="recovered_power",
        translation_key="recovered_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda m: m.recovered_power,
    ),
    TigoTs4SensorDescription(
        key="buck_ratio",
        translation_key="buck_ratio",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda m: m.buck_ratio,
    ),
    TigoTs4SensorDescription(
        key="ts4_power_consumption",
        translation_key="ts4_power_consumption",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        value_fn=lambda m: m.ts4_power_consumption,
    ),
    TigoTs4SensorDescription(
        key="efficiency",
        translation_key="efficiency",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda m: m.efficiency,
    ),
    TigoTs4SensorDescription(
        key="string_performance_ratio",
        translation_key="string_performance_ratio",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda m: m.string_performance_ratio,
    ),
    TigoTs4SensorDescription(
        key="temp",
        translation_key="temp",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda m: m.temp,
    ),
    TigoTs4SensorDescription(
        key="pwm_percent",
        translation_key="pwm_percent",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda m: m.pwm_percent,
    ),
    TigoTs4SensorDescription(
        key="pwm",
        translation_key="pwm",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda m: m.pwm,
    ),
    TigoTs4SensorDescription(
        key="impedance",
        translation_key="impedance",
        native_unit_of_measurement=UNIT_OHM,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        value_fn=lambda m: m.impedance,
    ),
    TigoTs4SensorDescription(
        key="rssi",
        translation_key="rssi",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda m: m.rssi,
    ),
    TigoTs4SensorDescription(
        key="traceroute",
        reports=(),
        translation_key="traceroute",
        value_fn=lambda m: m.traceroute,
    ),
    TigoTs4SensorDescription(
        key="hops",
        reports=(),
        translation_key="hops",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda m: m.hops,
    ),
    TigoTs4SensorDescription(
        key="channel",
        translation_key="channel",
        reports=(),
        value_fn=lambda m: m.channel,
    ),
    TigoTs4SensorDescription(
        key="latency",
        translation_key="latency",
        native_unit_of_measurement=UnitOfTime.SECONDS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        value_fn=lambda m: m.latency,
    ),
    TigoTs4SensorDescription(
        key="mppt",
        reports=(),
        translation_key="mppt",
        value_fn=lambda m: m.mppt,
    ),
    TigoTs4SensorDescription(
        key="string_id",
        reports=(),
        translation_key="string_id",
        value_fn=lambda m: m.string_id,
    ),
    TigoTs4SensorDescription(
        key="cal_string",
        reports=(Report.MODULE_VERSIONS,),
        translation_key="cal_string",
        value_fn=lambda m: m.cal_string,
    ),
    TigoTs4SensorDescription(
        key="ac_loss",
        reports=(Report.NODE_SETTINGS,),
        translation_key="ac_loss",
        value_fn=lambda m: m.ac_loss,
    ),
    TigoTs4SensorDescription(
        key="hw_vout_limit",
        reports=(Report.NODE_SETTINGS,),
        translation_key="hw_vout_limit",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        suggested_display_precision=2,
        value_fn=lambda m: m.hw_vout_limit,
    ),
)


class TigoCcaSensor(TigoCcaEntity, SensorEntity):
    """CCA hub sensor entity."""

    entity_description: TigoCcaSensorDescription

    @property
    def native_value(self) -> Any:
        """Return the sensor value."""
        if (
            self.entity_description.key
            in {
                "total_pin",
                "total_pout",
                "total_ts4_consumption",
                "array_mismatch_pct",
                "optimizing_modules_count",
                "total_recovered_power",
            }
            and not self.coordinator.state.power_available
        ):
            return None
        return self.entity_description.value_fn(self.coordinator.state)


async def _async_restore_energy(
    entity: RestoreSensor, get_target: Callable[[], Any], key: str
) -> None:
    """Add this run's accumulated energy to the entity's previous restored total."""
    target = get_target()
    if target is None or key in target._restored_energy:
        return
    last_data = await entity.async_get_last_sensor_data()
    target = get_target()
    if target is None or key in target._restored_energy:
        return
    target._restored_energy.add(key)
    if last_data is None or last_data.native_value is None:
        return
    try:
        restored = float(last_data.native_value)
    except (TypeError, ValueError):
        return
    if not math.isfinite(restored) or restored < 0:
        return
    current = float(getattr(target, key, 0.0) or 0.0)
    setattr(target, key, restored + current)


class _TigoEnergyRestoreMixin(RestoreSensor):
    """Shared cumulative energy restoration and Recorder-friendly 0.1 Wh rounding."""

    def _get_energy_target(self) -> Any:
        raise NotImplementedError

    @property
    def _energy_attr(self) -> str:
        key = self.entity_description.key
        if key in {"tap_recovered_energy_kwh", "ts4_recovered_energy_kwh"}:
            return "recovered_energy_kwh"
        return key

    async def async_added_to_hass(self) -> None:
        """Restore cumulative energy before writing the first entity state."""
        await _async_restore_energy(
            self, self._get_energy_target, self._energy_attr
        )
        await super().async_added_to_hass()

    @property
    def native_value(self) -> float | None:
        target = self._get_energy_target()
        if target is None:
            return None
        val = self.entity_description.value_fn(target)
        return round(val, 4) if isinstance(val, float) else val


class TigoCcaEnergySensor(_TigoEnergyRestoreMixin, TigoCcaEntity):
    """CCA hub cumulative energy sensor."""

    entity_description: TigoCcaSensorDescription

    def _get_energy_target(self) -> CcaSystemData:
        return self.coordinator.state


class TigoTapSensor(TigoTapEntity, SensorEntity):
    """TAP gateway sensor entity."""

    entity_description: TigoTapSensorDescription

    @property
    def native_value(self) -> Any:
        """Return the TAP sensor value."""
        tap = self.tap
        return self.entity_description.value_fn(tap) if tap else None


class TigoTapEnergySensor(_TigoEnergyRestoreMixin, TigoTapEntity):
    """TAP cumulative energy sensor."""

    entity_description: TigoTapSensorDescription

    def _get_energy_target(self) -> TapGatewayData | None:
        return self.tap


class TigoTs4Sensor(TigoTs4Entity, SensorEntity):
    """TS4 module sensor entity."""

    entity_description: TigoTs4SensorDescription

    @property
    def native_value(self) -> Any:
        """Return the TS4 sensor value."""
        mod = self.module
        return self.entity_description.value_fn(mod) if mod else None


class TigoTs4EnergySensor(_TigoEnergyRestoreMixin, TigoTs4Entity):
    """TS4 cumulative energy sensor."""

    entity_description: TigoTs4SensorDescription

    def _get_energy_target(self) -> Ts4ModuleData | None:
        return self.module


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TigoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Tigo CCA, TAP, and TS4 sensors."""
    coordinator = entry.runtime_data
    async_add_entities(
        (
            TigoCcaEnergySensor
            if d.key in {"total_energy_kwh", "recovered_energy_kwh"}
            else TigoCcaSensor
        )(coordinator, d)
        for d in CCA_SENSORS
    )

    @callback
    def _async_add_taps(tap_macs: list[str]) -> None:
        async_add_entities(
            (
                TigoTapEnergySensor
                if d.key in {"energy_kwh", "tap_recovered_energy_kwh"}
                else TigoTapSensor
            )(coordinator, mac, d)
            for mac in tap_macs
            for d in TAP_SENSORS
        )

    @callback
    def _async_add_modules(mod_macs: list[str]) -> None:
        async_add_entities(
            (
                TigoTs4EnergySensor
                if d.key in {"energy_kwh", "ts4_recovered_energy_kwh"}
                else TigoTs4Sensor
            )(coordinator, mac, d)
            for mac in mod_macs
            for d in TS4_SENSORS
        )

    entry.async_on_unload(coordinator.register_new_taps_callback(_async_add_taps))
    entry.async_on_unload(coordinator.register_new_modules_callback(_async_add_modules))
