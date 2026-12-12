"""Sensor entities for Tigo CCA, TAP gateways, and TS4 modules."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from operator import attrgetter
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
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
from .entity import TigoCcaEntity, TigoTapEntity, TigoTs4Entity, default_translation_key
from .models import CcaSystemData, TapGatewayData, Ts4ModuleData

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class TigoSensorDescription[T](SensorEntityDescription):
    """Describe a Tigo CCA, TAP, or TS4 sensor."""

    value_fn: Callable[[T], Any]
    reports: tuple[Report, ...] = (Report.POWER,)
    entity_category: EntityCategory | None = EntityCategory.DIAGNOSTIC
    entity_registry_enabled_default: bool = False
    requires_power: bool = False
    energy_attr: str | None = None

    def __post_init__(self) -> None:
        default_translation_key(self)


def _sensor[T](
    key: str,
    attr: str | None = None,
    *,
    unit: str | None = None,
    device_class: SensorDeviceClass | None = None,
    state_class: SensorStateClass | None = None,
    precision: int | None = None,
    reports: tuple[Report, ...] = (Report.POWER,),
    primary: bool = False,
    enabled: bool | None = None,
    requires_power: bool = False,
    energy_attr: str | None = None,
) -> TigoSensorDescription[T]:
    return TigoSensorDescription(
        key=key,
        value_fn=attrgetter(attr or key),
        native_unit_of_measurement=unit,
        device_class=device_class,
        state_class=state_class,
        suggested_display_precision=precision,
        reports=reports,
        entity_category=None if primary else EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=primary if enabled is None else enabled,
        requires_power=requires_power,
        energy_attr=energy_attr,
    )


def _power[T](
    key: str,
    *,
    precision: int = 1,
    primary: bool = False,
    requires_power: bool = False,
) -> TigoSensorDescription[T]:
    return _sensor(
        key,
        unit=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        precision=precision,
        primary=primary,
        requires_power=requires_power,
    )


def _energy[T](
    key: str,
    attr: str | None = None,
    *,
    primary: bool = False,
) -> TigoSensorDescription[T]:
    energy_attr = attr or key
    return _sensor(
        key,
        energy_attr,
        unit=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        precision=3,
        primary=primary,
        energy_attr=energy_attr,
    )


def _meas[T](
    key: str,
    *,
    unit: str | None = None,
    device_class: SensorDeviceClass | None = None,
    precision: int = 0,
    reports: tuple[Report, ...] = (Report.POWER,),
    enabled: bool = False,
    requires_power: bool = False,
) -> TigoSensorDescription[T]:
    return _sensor(
        key,
        unit=unit,
        device_class=device_class,
        state_class=SensorStateClass.MEASUREMENT,
        precision=precision,
        reports=reports,
        enabled=enabled,
        requires_power=requires_power,
    )


_V = UnitOfElectricPotential.VOLT
_A = UnitOfElectricCurrent.AMPERE
_C = UnitOfTemperature.CELSIUS

CCA_SENSORS: tuple[TigoSensorDescription[CcaSystemData], ...] = (
    _power("total_pin", requires_power=True),
    _power("total_pout", primary=True, requires_power=True),
    _power("total_ts4_consumption", precision=2, requires_power=True),
    _power("total_recovered_power", requires_power=True),
    _energy("total_energy_kwh", primary=True),
    _energy("recovered_energy_kwh"),
    _meas("optimizing_modules_count", requires_power=True),
    _meas("array_mismatch_pct", unit=PERCENTAGE, precision=1, requires_power=True),
    _meas("max_temp", unit=_C, device_class=SensorDeviceClass.TEMPERATURE, precision=1),
    _meas("avg_temp", unit=_C, device_class=SensorDeviceClass.TEMPERATURE, precision=1),
    _meas("avg_rssi", precision=1),
    _meas("min_rssi"),
    _meas("found_modules", reports=()),
    _meas("total_modules", reports=()),
    _meas("found_gateways", reports=(Report.DISCOVERY,)),
    _meas("total_gateways", reports=(Report.DISCOVERY,)),
    _meas("discovery_percent", unit=PERCENTAGE, reports=(Report.DISCOVERY,)),
    _sensor(
        "last_discovery_update",
        device_class=SensorDeviceClass.TIMESTAMP,
        reports=(Report.DISCOVERY,),
    ),
    _sensor("last_web_report_update", device_class=SensorDeviceClass.TIMESTAMP),
    _meas("enemies_count", reports=(Report.DISCOVERY,)),
    _sensor("ip_address", reports=(Report.NETWORK,)),
    _sensor("network_type", reports=(Report.NETWORK,)),
    _sensor("wifi_ssid", reports=(Report.NETWORK,)),
    _sensor("led_colour", reports=(Report.LED,)),
    _sensor("led_status", reports=(Report.LED,)),
    _sensor("last_cloud_sync", reports=()),
    _sensor("cellular_carrier", reports=(Report.CELLULAR,)),
    _meas("cellular_signal", reports=(Report.CELLULAR,)),
)

TAP_SENSORS: tuple[TigoSensorDescription[TapGatewayData], ...] = (
    _meas("connected_modules", reports=(), enabled=True),
    _power("total_power", primary=True),
    _power("recovered_power"),
    _energy("energy_kwh"),
    _energy("tap_recovered_energy_kwh", "recovered_energy_kwh"),
    _meas("avg_rssi", precision=1),
    _sensor("discovery_mode", reports=(Report.GATEWAY_DISCOVERY,)),
    _sensor("channel", reports=(Report.GATEWAY_CONFIG,)),
    _sensor("active_status", reports=(Report.GATEWAY_CONFIG,)),
    _sensor("pv_off_state", reports=(Report.TAP_PV_OFF,)),
)

TS4_SENSORS: tuple[TigoSensorDescription[Ts4ModuleData], ...] = (
    _energy("energy_kwh", primary=True),
    _energy("ts4_recovered_energy_kwh", "recovered_energy_kwh"),
    _sensor("serial_number", "barcode", reports=()),
    _meas("vin", unit=_V, device_class=SensorDeviceClass.VOLTAGE, precision=2),
    _meas("vout", unit=_V, device_class=SensorDeviceClass.VOLTAGE, precision=2),
    _meas("iin", unit=_A, device_class=SensorDeviceClass.CURRENT, precision=2),
    _meas("iout", unit=_A, device_class=SensorDeviceClass.CURRENT, precision=2),
    _power("pin"),
    _power("pout", primary=True),
    _power("recovered_power"),
    _meas("buck_ratio", unit=PERCENTAGE, precision=1),
    _power("ts4_power_consumption", precision=2),
    _meas("efficiency", unit=PERCENTAGE, precision=1),
    _meas("string_performance_ratio", unit=PERCENTAGE, precision=1),
    _meas("temp", unit=_C, device_class=SensorDeviceClass.TEMPERATURE, precision=1),
    _meas("pwm_percent", unit=PERCENTAGE, precision=1),
    _meas("pwm"),
    _meas("impedance", unit=UNIT_OHM, precision=2),
    _meas("rssi"),
    _sensor("traceroute", reports=()),
    _meas("hops", reports=()),
    _sensor("channel", reports=()),
    _meas(
        "latency",
        unit=UnitOfTime.SECONDS,
        device_class=SensorDeviceClass.DURATION,
        precision=2,
    ),
    _sensor("mppt", reports=()),
    _sensor("string_id", reports=()),
    _sensor("cal_string", reports=(Report.MODULE_VERSIONS,)),
    _sensor("ac_loss", reports=(Report.NODE_SETTINGS,)),
    _sensor(
        "hw_vout_limit",
        unit=_V,
        device_class=SensorDeviceClass.VOLTAGE,
        precision=2,
        reports=(Report.NODE_SETTINGS,),
    ),
)


class TigoCcaSensor(TigoCcaEntity, SensorEntity):
    """CCA hub sensor entity."""

    entity_description: TigoSensorDescription[CcaSystemData]

    @property
    def native_value(self) -> Any:
        """Return the sensor value."""
        if (
            self.entity_description.requires_power
            and not self.coordinator.state.power_available
        ):
            return None
        return self.entity_description.value_fn(self.coordinator.state)


class _TigoEnergyRestoreMixin(RestoreSensor):
    """Shared cumulative energy restoration and Recorder-friendly 0.1 Wh rounding."""

    entity_description: TigoSensorDescription[Any]

    def _get_energy_target(self) -> Any:
        raise NotImplementedError

    async def async_added_to_hass(self) -> None:
        """Restore cumulative energy before writing the first entity state."""
        key = self.entity_description.energy_attr or self.entity_description.key
        target = self._get_energy_target()
        if target is not None and key not in target._restored_energy:
            last_data = await self.async_get_last_sensor_data()
            target = self._get_energy_target()
            if target is not None and key not in target._restored_energy:
                target._restored_energy.add(key)
                if last_data is not None and last_data.native_value is not None:
                    try:
                        restored = float(last_data.native_value)
                    except (TypeError, ValueError):
                        restored = math.nan
                    if math.isfinite(restored) and restored >= 0:
                        current = float(getattr(target, key, 0.0) or 0.0)
                        setattr(target, key, restored + current)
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

    entity_description: TigoSensorDescription[CcaSystemData]

    def _get_energy_target(self) -> CcaSystemData:
        return self.coordinator.state


class TigoTapSensor(TigoTapEntity, SensorEntity):
    """TAP gateway sensor entity."""

    entity_description: TigoSensorDescription[TapGatewayData]

    @property
    def native_value(self) -> Any:
        """Return the TAP sensor value."""
        return self.entity_description.value_fn(self.tap) if self.tap else None


class TigoTapEnergySensor(_TigoEnergyRestoreMixin, TigoTapEntity):
    """TAP cumulative energy sensor."""

    entity_description: TigoSensorDescription[TapGatewayData]

    def _get_energy_target(self) -> TapGatewayData | None:
        return self.tap


class TigoTs4Sensor(TigoTs4Entity, SensorEntity):
    """TS4 module sensor entity."""

    entity_description: TigoSensorDescription[Ts4ModuleData]

    @property
    def native_value(self) -> Any:
        """Return the TS4 sensor value."""
        return self.entity_description.value_fn(self.module) if self.module else None


class TigoTs4EnergySensor(_TigoEnergyRestoreMixin, TigoTs4Entity):
    """TS4 cumulative energy sensor."""

    entity_description: TigoSensorDescription[Ts4ModuleData]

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
        (TigoCcaEnergySensor if d.energy_attr else TigoCcaSensor)(coordinator, d)
        for d in CCA_SENSORS
    )

    @callback
    def _async_add_taps(tap_macs: list[str]) -> None:
        async_add_entities(
            (TigoTapEnergySensor if d.energy_attr else TigoTapSensor)(
                coordinator, mac, d
            )
            for mac in tap_macs
            for d in TAP_SENSORS
        )

    @callback
    def _async_add_modules(mod_macs: list[str]) -> None:
        async_add_entities(
            (TigoTs4EnergySensor if d.energy_attr else TigoTs4Sensor)(
                coordinator, mac, d
            )
            for mac in mod_macs
            for d in TS4_SENSORS
        )

    entry.async_on_unload(coordinator.register_new_taps_callback(_async_add_taps))
    entry.async_on_unload(coordinator.register_new_modules_callback(_async_add_modules))
