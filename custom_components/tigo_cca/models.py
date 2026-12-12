"""Data models and derived physics calculations for Tigo CCA, TAP, and TS4."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from .const import CCA2_MIN_SERIAL_INT, TIGO_SERIAL_PREFIX

CAL_PREFIX_MODELS: dict[str, str] = {
    "!ESO": "TS4-O (Optimization)",
    "!ESL": "TS4-L (Long Strings)",
    "!ESS": "TS4-S (Safety)",
    "!ESF": "TS4-F (Fire Safety)",
    "!ESM": "TS4-M (Monitoring)",
    "!ESJ": "TS4-J (Junction Box)",
    "!ESD": "TS4-D (Dual)",
    "!ESX": "TS4-X",
}

CAL_REGEX = re.compile(r"^(!ES[A-Z]?)(?:\d(?=-))?-?(\d{2,3}V)?(?:\d{1,2}A)?(\d{3,4}W)?")
_HOP_ARROW_RE = re.compile(r"<--(?:\(\d+\))?--|<-|->|>")
_MGATE_VERSION_RE = re.compile(r"^\s*Mgate\s+Version\s+(\S+)", re.IGNORECASE)
_MGATE_CHIPS_BY_VERSION = {
    "G8.51": "NXP JN5148",  # Mgate_JN5148_G8_51_compress.img
    "G8.53": "NXP JN5148",  # Mgate_JN5148_G8_53_compress.img
    "G8.65": "NXP JN5148",  # Mgate_JN5148_G8_65_compress.img
    "H1.0006": "Silicon Labs EFR32MG21",
    "H1.0007": "Silicon Labs EFR32MG21",  # Mgate_EFR32MG21_1_0007_compress.img
}
_TAP_CHIP_RE = re.compile(r"\bJN(?:5148|516[89]|5179|518[89]T?)\b", re.IGNORECASE)
_SILICON_AIR_2_RE = re.compile(r"\bSilicon\s*Air\s*2\b", re.IGNORECASE)
_MAC_RE = re.compile(r"(?:[0-9A-F]{12}|[0-9A-F]{16})")


def normalize_mac(value: str | None) -> str | None:
    """Normalize and validate a 12- or 16-digit mesh MAC address."""
    if not isinstance(value, str):
        return None
    mac = value.strip().replace(":", "").replace("-", "").upper()
    return mac if _MAC_RE.fullmatch(mac) else None


def parse_cal_string(cal: str | None) -> tuple[str, int | None, int | None]:
    """Decode a TS4 !ES... calibration string into (model_name, max_volts, max_watts)."""
    if not cal or not (match := CAL_REGEX.match(cal.strip())):
        return ("TS4", None, None)
    prefix, volts_s, watts_s = match.groups()
    return (
        CAL_PREFIX_MODELS.get(prefix, "TS4"),
        int(volts_s[:-1]) if volts_s else None,
        int(watts_s[:-1]) if watts_s else None,
    )


def parse_traceroute_hops(traceroute: str | None) -> int | None:
    """Count completed wireless hops in a meshdcd Traceroute path."""
    if not traceroute or "[" in traceroute:
        return None
    hops = len(_HOP_ARROW_RE.findall(traceroute))
    return hops if hops > 0 else None


def detect_cca_model(serial: str | None) -> str:
    """Classify CCA vs CCA2 hardware generation from the 12-hex Tigo serial."""
    cleaned = normalize_mac(serial)
    if (
        cleaned
        and len(cleaned) == 12
        and cleaned.startswith(TIGO_SERIAL_PREFIX)
        and int(cleaned, 16) >= CCA2_MIN_SERIAL_INT
    ):
        return "Cloud Connect Advanced (CCA2)"
    return "Cloud Connect Advanced (CCA)"


def detect_tap_model(version: str | None) -> str:
    """Add the radio chip to the TAP model when the firmware identifies it."""
    model = "TAP (Mgate)"
    if version:
        if (match := _MGATE_VERSION_RE.match(version)) and (
            chip := _MGATE_CHIPS_BY_VERSION.get(match.group(1).upper())
        ):
            return f"{model} - {chip}"
        if match := _TAP_CHIP_RE.search(version):
            return f"{model} - NXP {match.group().upper()}"
        if _SILICON_AIR_2_RE.search(version):
            # Tigo's SILICON AIR 2 module manual (FCC ID XMYSILICONAIR2).
            return f"{model} - NXP JN5148"
    return model


def age_to_utc_timestamp(
    age_seconds: float | None,
    previous: datetime | None = None,
    *,
    now: datetime | None = None,
) -> datetime | None:
    """Convert a firmware-reported relative age (seconds) into a stable UTC timestamp."""
    if age_seconds is None or age_seconds < 0:
        return None
    ref = (now or datetime.now(UTC)).replace(microsecond=0)
    candidate = ref - timedelta(seconds=round(age_seconds))
    if previous is not None and abs((candidate - previous).total_seconds()) <= 5:
        return previous
    return candidate


@dataclass(slots=True)
class TapGatewayData:
    """State and diagnostics for a single Tigo TAP (Mgate) gateway."""

    mac: str
    short_id: str | None = None
    discovery_mode: str | None = None
    channel: int | None = None
    active_status: str | None = None
    pv_off_state: str | None = None
    version: str | None = None
    connected_modules: int = 0
    total_power: float | None = None
    recovered_power: float | None = None
    energy_kwh: float = 0.0
    recovered_energy_kwh: float = 0.0
    avg_rssi: float | None = None
    _restored_energy: set[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        self._restored_energy = set()

    @property
    def label(self) -> str:
        """Human-readable TAP identifier."""
        return f"{self.short_id} ({self.mac[-6:]})" if self.short_id else self.mac[-6:]


@dataclass(slots=True)
class Ts4ModuleData:
    """Telemetry, diagnostics, and derived metrics for a single Tigo TS4 module."""

    mac: str
    label: str
    barcode: str | None = None
    gateway_mac: str | None = None
    parent_mac: str | None = None
    mppt: str | None = None
    string_id: str | None = None
    channel: int | None = None
    nwid: str | None = None
    parent_nwid: str | None = None
    hops: int | None = None
    traceroute: str | None = None

    # Raw/scaled telemetry
    vin: float | None = None
    vout: float | None = None
    iin: float | None = None
    pin: float | None = None
    temp: float | None = None
    pwm: int | None = None
    rssi: int | None = None
    latency: float | None = None

    # Inventory & Smrt metadata
    hw_version: int | None = None
    version: str | None = None
    cal_string: str | None = None
    ac_loss: str | None = None
    hw_vout_limit: float | None = None

    # Peer-relative derived metric set by coordinator
    string_performance_ratio: float | None = None

    # Integrated energy counters (kWh)
    energy_kwh: float = 0.0
    recovered_energy_kwh: float = 0.0

    # Cached derived telemetry to avoid O(N) recomputations across entity reads
    _cache_sig: tuple[object, ...] | None = field(init=False, repr=False, compare=False)
    _model_cached: str = field(init=False, repr=False, compare=False)
    _model_cal_sig: str | None = field(init=False, repr=False, compare=False)
    _restored_energy: set[str] = field(init=False, repr=False, compare=False)
    _derived_cache: dict[str, float | None] = field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        self._cache_sig = self._model_cal_sig = None
        self._model_cached = "TS4"
        self._restored_energy = set()
        self._derived_cache = {}

    def _ensure_derived(self) -> None:
        """Compute and cache all per-module derived values when inputs change."""
        sig = (self.vin, self.vout, self.iin, self.pin, self.pwm)
        if self._cache_sig == sig:
            return
        self._cache_sig = sig

        # 1. PWM percentage
        pwm_pct = round((self.pwm / 255.0) * 100.0, 1) if self.pwm is not None else None

        # 2. Voltage buck ratio & bypass state
        vin, vout, iin, pin = self.vin, self.vout, self.iin, self.pin
        if pin is None and vin is not None and iin is not None:
            pin = round(vin * iin, 2)

        is_bypass, buck_depth = False, 0.0
        if vin is not None and vout is not None and vin > 0.5:
            buck_depth = max(0.0, 1.0 - (vout / vin))
            is_bypass = buck_depth < 0.01 and (self.pwm is None or self.pwm >= 253)
            buck_ratio: float | None = (
                0.0 if is_bypass else round(buck_depth * 100.0, 1)
            )
        else:
            buck_ratio = None

        # 3. TS4 power consumption (quiescent MCU/radio + MOSFET/buck losses)
        if pin is None or pin <= 0.0:
            loss = 0.0
        elif vin is not None and vout is not None and vin > 0.5:
            if is_bypass:
                cond_loss = (iin * iin * 0.008) if iin is not None else (pin * 0.005)
                loss = round(0.15 + cond_loss, 2)
            else:
                loss = round(0.15 + pin * (0.012 + 0.02 * buck_depth), 2)
        else:
            loss = round(0.15 + pin * 0.012, 2)

        # 4. Net output power (Pout) & output current (Iout)
        pout: float | None = (
            None
            if pin is None
            else 0.0
            if pin <= 0.0
            else round(max(0.0, pin - loss), 2)
        )
        iout = (
            round(pout / vout, 2)
            if pout is not None and vout is not None and vout > 0.5
            else None
        )

        # 5. Recovered power (zero when operating in 100% pass-through bypass)
        if vin is None or vout is None or iin is None:
            recovered: float | None = None
        elif is_bypass or vin <= 0.5 or iin <= 0.01 or vout >= vin:
            recovered = 0.0
        else:
            recovered = round(max(0.0, (vin - vout) * iin - loss), 2)

        # 6. Conversion efficiency & input panel impedance
        efficiency = (
            round(min(100.0, (pout / pin) * 100.0), 2)
            if pout is not None and pin is not None and pin > 1.0
            else None
        )
        v_imp = vin if vin is not None else vout
        impedance = (
            round(v_imp / iin, 2)
            if v_imp is not None and iin is not None and iin > 0.05
            else None
        )

        self._derived_cache = {
            "pwm_percent": pwm_pct,
            "effective_pin": pin,
            "buck_ratio": buck_ratio,
            "ts4_power_consumption": loss if pin is not None else None,
            "pout": pout,
            "iout": iout,
            "recovered_power": recovered,
            "efficiency": efficiency,
            "impedance": impedance,
        }

    def _derived(self, key: str) -> float | None:
        self._ensure_derived()
        return self._derived_cache[key]

    @property
    def model(self) -> str:
        """Return decoded TS4 product model from Cal string."""
        if self._model_cal_sig != self.cal_string:
            self._model_cal_sig = self.cal_string
            model_name, max_v, max_w = parse_cal_string(self.cal_string)
            self._model_cached = " ".join(
                (
                    model_name,
                    *((f"{max_v}V",) if max_v else ()),
                    *((f"{max_w}W",) if max_w else ()),
                )
            )
        return self._model_cached

    @property
    def pwm_percent(self) -> float | None:
        """Duty cycle in percent (0-100%)."""
        return self._derived("pwm_percent")

    @property
    def buck_ratio(self) -> float | None:
        """Voltage buck reduction percentage: (1 - Vout / Vin) * 100."""
        return self._derived("buck_ratio")

    @property
    def ts4_power_consumption(self) -> float | None:
        """Estimated power consumed/dissipated by the TS4 electronics and buck stage (W)."""
        return self._derived("ts4_power_consumption")

    @property
    def effective_pin(self) -> float | None:
        """Return reported Pin or fallback Vin * Iin when Pin is omitted (W)."""
        return self._derived("effective_pin")

    @property
    def pout(self) -> float | None:
        """Estimated DC output power delivered to the string (W)."""
        return self._derived("pout")

    @property
    def iout(self) -> float | None:
        """Derived string output current Iout = Pout / Vout (A)."""
        return self._derived("iout")

    @property
    def recovered_power(self) -> float | None:
        """Power reclaimed by buck impedance matching: max(0, (Vin - Vout) * Iin - loss)."""
        return self._derived("recovered_power")

    @property
    def efficiency(self) -> float | None:
        """DC-DC conversion efficiency percentage (Pout / Pin * 100)."""
        return self._derived("efficiency")

    @property
    def impedance(self) -> float | None:
        """Operating impedance V / I (Ohms)."""
        return self._derived("impedance")


@dataclass(slots=True)
class CcaSystemData:
    """Complete snapshot of Tigo CCA, TAP gateways, and TS4 modules."""

    serial: str
    software: str | None = None
    kernel: str | None = None
    network_type: str | None = None
    ip_address: str | None = None
    wifi_ssid: str | None = None
    mac_address: str | None = None
    last_cloud_sync: str | None = None
    led_colour: str | None = None
    led_status: str | None = None
    cellular_carrier: str | None = None
    cellular_signal: int | None = None

    # Status flags from DEVICE_INFO
    internet_ok: bool | None = None
    gateway_comm_ok: bool | None = None
    modules_comm_ok: bool | None = None
    inverter_ok: bool | None = None
    cellular_detected: bool | None = None
    cellular_up: bool | None = None

    # Discovery & timestamps
    discovery_percent: int | None = None
    last_discovery_update: datetime | None = None
    last_web_report_update: datetime | None = None
    found_modules: int = 0
    total_modules: int = 0
    found_gateways: int = 0
    total_gateways: int = 0
    enemies_count: int = 0

    # State flags & power settings
    cloud_upload_enabled: bool = True
    ssh_enabled: bool | None = None
    pv_off_active: bool | None = None
    ac_loss_enabled: bool | None = None
    hw_vout_limit: float | None = None
    power_available: bool = False

    # Integrated energy counters (kWh)
    total_energy_kwh: float = 0.0
    recovered_energy_kwh: float = 0.0

    # Devices
    taps: dict[str, TapGatewayData] = field(default_factory=dict)
    modules: dict[str, Ts4ModuleData] = field(default_factory=dict)
    _aggregate_cache: dict[str, Any] = field(init=False, repr=False, compare=False)
    _restored_energy: set[str] = field(init=False, repr=False, compare=False)
    _active_modules: set[str] = field(init=False, repr=False, compare=False)
    _active_taps: set[str] = field(init=False, repr=False, compare=False)
    _taps_snapshot_received: bool = field(init=False, repr=False, compare=False)
    _inventory_received: bool = field(init=False, repr=False, compare=False)
    _discovery_modules: set[str] | None = field(init=False, repr=False, compare=False)
    _sysconfig_modules: set[str] | None = field(init=False, repr=False, compare=False)
    _live_node_modules: set[str] | None = field(init=False, repr=False, compare=False)
    _live_power_modules: set[str] = field(init=False, repr=False, compare=False)
    _discovery_taps: set[str] | None = field(init=False, repr=False, compare=False)
    _live_node_taps: set[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        self._aggregate_cache = {}
        self._restored_energy, self._active_modules, self._active_taps = (
            set(),
            set(),
            set(),
        )
        self._live_power_modules, self._live_node_taps = set(), set()
        self._taps_snapshot_received = self._inventory_received = False
        self._discovery_modules = self._sysconfig_modules = None
        self._live_node_modules = self._discovery_taps = None

    def is_module_active(self, mac: str) -> bool:
        """Return True if the TS4 MAC belongs to the active inventory."""
        return not self._inventory_received or mac in self._active_modules

    def is_tap_active(self, mac: str) -> bool:
        """Return True if the TAP MAC belongs to the active inventory."""
        return not self._taps_snapshot_received or mac in self._active_taps

    def active_tap_macs(self) -> set[str]:
        """Return the set of currently active TAP gateway MACs."""
        return (
            set(self._active_taps) if self._taps_snapshot_received else set(self.taps)
        )

    def active_module_macs(self) -> set[str]:
        """Return the set of currently active TS4 module MACs."""
        return (
            set(self._active_modules) if self._inventory_received else set(self.modules)
        )

    def recompute_active_modules(self) -> None:
        """Recompute active TS4 MACs from configured and live mesh sources."""
        sources = (
            self._discovery_modules,
            self._sysconfig_modules,
            self._live_node_modules,
        )
        if all(source is None for source in sources):
            self._active_modules.update(self._live_power_modules)
            return
        active = set(self._live_power_modules)
        for source in sources:
            if source is not None:
                active.update(source)
        self._active_modules = active

    def recompute_active_taps(self) -> None:
        """Recompute active TAP MACs from discovery and live mesh gateways."""
        if (
            self._discovery_taps is None
            and not self._taps_snapshot_received
            and not self._live_node_taps
        ):
            return
        self._active_taps = (self._discovery_taps or set()) | self._live_node_taps

    def invalidate_aggregates(self) -> None:
        """Clear cached array-level values after device telemetry changes."""
        self._aggregate_cache.clear()

    def _ensure_aggregates(self) -> None:
        """Calculate every array-wide aggregate in a single module pass."""
        if self._aggregate_cache:
            return

        total_pin = total_pout = total_consumption = recovered_power = 0.0
        optimizing = 0
        groups: dict[tuple[str | None, str | None, str | None], list[float]] = {}
        all_powers: list[float] = []
        temps: list[float] = []
        rssis: list[int] = []

        for mac, module in self.modules.items():
            if not self.is_module_active(mac):
                continue
            module._ensure_derived()
            d = module._derived_cache
            pin = d["effective_pin"]
            total_pin += pin or 0.0
            total_pout += d["pout"] or 0.0
            total_consumption += d["ts4_power_consumption"] or 0.0
            recovered_power += d["recovered_power"] or 0.0
            optimizing += int((d["buck_ratio"] or 0.0) >= 2.0 and (pin or 0.0) >= 5.0)
            if pin is not None and pin >= 5.0:
                all_powers.append(pin)
                groups.setdefault(
                    (module.gateway_mac, module.mppt, module.string_id), []
                ).append(pin)
            if module.temp is not None:
                temps.append(module.temp)
            if module.rssi is not None and module.rssi != 0:
                rssis.append(module.rssi)

        if len(all_powers) < 2:
            mismatch = 0.0
        else:
            weighted_mismatch = 0.0
            total_weight = 0.0
            for group_powers in groups.values():
                if len(group_powers) < 2:
                    continue
                group_sum = sum(group_powers)
                weighted_mismatch += (
                    max(0.0, 1.0 - (group_sum / len(group_powers) / max(group_powers)))
                    * group_sum
                )
                total_weight += group_sum
            if total_weight:
                mismatch = round((weighted_mismatch / total_weight) * 100.0, 1)
            else:
                peak = max(all_powers)
                avg = sum(all_powers) / len(all_powers)
                mismatch = round(max(0.0, (1.0 - avg / peak) * 100.0), 1)

        self._aggregate_cache.update(
            total_pin=round(total_pin, 1),
            total_pout=round(total_pout, 1),
            total_ts4_consumption=round(total_consumption, 2),
            total_recovered_power=round(recovered_power, 1),
            optimizing_modules_count=optimizing,
            array_mismatch_pct=mismatch,
            max_temp=round(max(temps), 1) if temps else None,
            avg_temp=round(sum(temps) / len(temps), 1) if temps else None,
            avg_rssi=round(sum(rssis) / len(rssis), 1) if rssis else None,
            min_rssi=min(rssis) if rssis else None,
        )

    def _agg(self, key: str) -> Any:
        self._ensure_aggregates()
        return self._aggregate_cache[key]

    @property
    def total_pin(self) -> float:
        """Total array input power (W)."""
        return self._agg("total_pin")

    @property
    def total_pout(self) -> float:
        """Total array net output power (W)."""
        return self._agg("total_pout")

    @property
    def total_ts4_consumption(self) -> float:
        """Total power consumed by all TS4 units (W)."""
        return self._agg("total_ts4_consumption")

    @property
    def total_recovered_power(self) -> float:
        """Total power recovered by TS4 impedance matching across the array (W)."""
        return self._agg("total_recovered_power")

    @property
    def optimizing_modules_count(self) -> int:
        """Number of TS4 modules actively bucking voltage right now."""
        return self._agg("optimizing_modules_count")

    @property
    def array_mismatch_pct(self) -> float:
        """Power-weighted string/gateway mismatch index: (1 - avg_power / peak_power) * 100."""
        return self._agg("array_mismatch_pct")

    @property
    def max_temp(self) -> float | None:
        """Highest TS4 temperature across the array (°C)."""
        return self._agg("max_temp")

    @property
    def avg_temp(self) -> float | None:
        """Average TS4 temperature across the array (°C)."""
        return self._agg("avg_temp")

    @property
    def avg_rssi(self) -> float | None:
        """Average wireless RSSI across reporting TS4s."""
        return self._agg("avg_rssi")

    @property
    def min_rssi(self) -> int | None:
        """Weakest wireless RSSI across reporting TS4s."""
        return self._agg("min_rssi")
