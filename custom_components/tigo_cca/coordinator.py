"""Poll the local CCA web API and power report."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import (
    CONNECTION_BLUETOOTH,
    CONNECTION_NETWORK_MAC,
    DeviceInfo,
    async_get_device_id_by_identifier,
    format_mac,
)
from homeassistant.helpers.device_registry import async_get as async_get_device_registry
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import CcaWebClient, TigoConnectionError, TigoError, find_repair_device
from .const import (
    CONF_ADDRESS,
    CONF_DIAG_INTERVAL,
    CONF_DISABLE_CLOUD,
    CONF_INSTALLER_ACCESS,
    CONF_POWERSETS_PASSWORD,
    CONF_SERIAL,
    CONF_SSH_MANAGEMENT,
    DEFAULT_DIAG_INTERVAL,
    DOMAIN,
    HW_VOUT_LIMIT_STEP,
    ISSUE_HTTP_UNAVAILABLE,
    MESH_NODES_REFRESH_SECONDS,
    MIN_POWER_REFRESH_SECONDS,
    REPORT_STALE_SECONDS,
    TELEMETRY_SCAN_INTERVAL,
    Report,
)
from .models import (
    CcaSystemData,
    TapGatewayData,
    Ts4ModuleData,
    age_to_utc_timestamp,
    detect_cca_model,
    detect_tap_model,
    parse_traceroute_hops,
)
from .web_report import CcaHttpUnavailable, PowerReportError

_LOGGER = logging.getLogger(__name__)
type TigoConfigEntry = ConfigEntry[TigoCoordinator]


def _resolve_via_device_id(
    coordinator: Any,
    parent: str | None,
    _visiting: set[str] | None = None,
) -> str | None:
    """Resolve the Home Assistant device registry ID for a parent CCA, TAP, or TS4."""
    if not parent:
        return None
    entry = getattr(coordinator, "config_entry", None)
    entry_id = getattr(entry, "entry_id", None)
    if not isinstance(entry_id, str):
        entry_id = str(getattr(coordinator, "hub_id", "default"))
    hass = getattr(coordinator, "hass", None)
    try:
        return async_get_device_id_by_identifier(
            hass, (DOMAIN, parent), config_entry_id=entry_id
        )
    except ValueError:
        pass
    if hass is None:
        return None
    visiting = _visiting if _visiting is not None else set()
    if parent in visiting:
        return None
    visiting.add(parent)
    state = getattr(coordinator, "state", None)
    if parent == getattr(coordinator, "hub_id", None):
        parent_info = build_cca_device_kwargs(coordinator)
    elif state is not None and parent in state.taps:
        parent_info = build_tap_device_kwargs(
            coordinator, parent, state.taps.get(parent), _visiting=visiting
        )
    elif state is not None and parent in state.modules:
        parent_info = build_ts4_device_kwargs(
            coordinator, parent, state.modules.get(parent), _visiting=visiting
        )
    else:
        return None
    registry = async_get_device_registry(hass)
    device = registry.async_get_or_create(
        config_entry_id=entry_id, **parent_info.as_dict()
    )
    device_id = getattr(device, "id", None)
    return device_id if isinstance(device_id, str) else None


def build_cca_device_kwargs(coordinator: Any) -> DeviceInfo:
    """Build and cache shared device registry metadata for the CCA hub."""
    state = coordinator.state
    address = getattr(coordinator, "address", None)
    signature = (
        coordinator.hub_id,
        address,
        state.serial,
        state.mac_address,
        state.software,
        state.kernel,
    )
    cached = getattr(coordinator, "_cca_device_info_cache", None)
    if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == signature:
        return cached[1]
    connections: set[tuple[str, str]] = set()
    if state.mac_address:
        connections.add((CONNECTION_NETWORK_MAC, format_mac(state.mac_address)))
    if address:
        connections.add((CONNECTION_BLUETOOTH, format_mac(address)))
    kwargs = DeviceInfo(
        identifiers={(DOMAIN, coordinator.hub_id)},
        connections=connections,
        name=f"Tigo CCA {state.serial}",
        manufacturer="Tigo Energy",
        model=detect_cca_model(state.serial),
        sw_version=state.software,
        hw_version=state.kernel,
        serial_number=state.serial,
    )
    if getattr(coordinator, "_cca_device_info_cache", False) is None or isinstance(
        getattr(coordinator, "_cca_device_info_cache", None), tuple
    ):
        coordinator._cca_device_info_cache = (signature, kwargs)
    return kwargs


def build_tap_device_kwargs(
    coordinator: Any,
    tap_mac: str,
    tap: TapGatewayData | None,
    *,
    _visiting: set[str] | None = None,
) -> DeviceInfo:
    """Build and cache shared device registry metadata for a TAP gateway."""
    label = tap.label if tap else tap_mac[-6:]
    version = tap.version if tap else None
    via_device_id = _resolve_via_device_id(
        coordinator, coordinator.hub_id, _visiting
    )
    signature = (coordinator.hub_id, label, version, via_device_id)
    cache = getattr(coordinator, "_tap_device_info_cache", None)
    if isinstance(cache, dict):
        cached = cache.get(tap_mac)
        if cached is not None and cached[0] == signature:
            return cached[1]
    extra: dict[str, Any] = (
        {"via_device_id": via_device_id} if via_device_id is not None else {}
    )
    kwargs = DeviceInfo(
        identifiers={(DOMAIN, tap_mac)},
        name=f"Tigo TAP {label}",
        manufacturer="Tigo Energy",
        model=detect_tap_model(version),
        sw_version=version,
        serial_number=tap_mac,
        **extra,
    )
    if isinstance(cache, dict):
        cache[tap_mac] = (signature, kwargs)
    return kwargs


def build_ts4_device_kwargs(
    coordinator: Any,
    module_mac: str,
    mod: Ts4ModuleData | None,
    *,
    _visiting: set[str] | None = None,
) -> DeviceInfo:
    """Build and cache shared device registry metadata and parent link for a TS4 module."""
    label = mod.label if mod else module_mac[-6:]
    state = coordinator.state
    parent = (
        mod.parent_mac
        if mod
        and mod.parent_mac
        and mod.parent_mac in state.modules
        and state.is_module_active(mod.parent_mac)
        else mod.gateway_mac
        if mod and mod.gateway_mac and state.is_tap_active(mod.gateway_mac)
        else coordinator.hub_id
    )
    via_device_id = _resolve_via_device_id(coordinator, parent, _visiting)
    signature = (
        label,
        mod.version if mod else None,
        mod.hw_version if mod else None,
        mod.barcode if mod else None,
        mod.cal_string if mod else None,
        via_device_id,
    )
    cache = getattr(coordinator, "_device_info_cache", None)
    if isinstance(cache, dict):
        cached = cache.get(module_mac)
        if cached is not None and cached[0] == signature:
            return cached[1]
    extra: dict[str, Any] = (
        {"via_device_id": via_device_id} if via_device_id is not None else {}
    )
    kwargs = DeviceInfo(
        identifiers={(DOMAIN, module_mac)},
        name=f"Tigo TS4 {label}",
        manufacturer="Tigo Energy",
        model=mod.model if mod else "TS4",
        sw_version=mod.version if mod else None,
        hw_version=(
            str(mod.hw_version) if mod and mod.hw_version is not None else None
        ),
        serial_number=mod.barcode if mod and mod.barcode else module_mac,
        **extra,
    )
    if isinstance(cache, dict):
        cache[module_mac] = (signature, kwargs)
    return kwargs


def _order_modules_parent_first(
    macs: set[str] | list[str], modules: dict[str, Ts4ModuleData]
) -> list[str]:
    """Order TS4 MACs so relay parents precede their child TS4 modules."""
    pending = set(macs)
    ordered: list[str] = []
    visiting: set[str] = set()

    def _visit(mac: str) -> None:
        if mac not in pending or mac in visiting:
            return
        visiting.add(mac)
        mod = modules.get(mac)
        if mod and mod.parent_mac and mod.parent_mac in pending:
            _visit(mod.parent_mac)
        visiting.discard(mac)
        pending.discard(mac)
        ordered.append(mac)

    for mac in sorted(pending):
        _visit(mac)
    return ordered


class TigoCoordinator(DataUpdateCoordinator[CcaSystemData]):
    def __init__(self, hass: HomeAssistant, entry: TigoConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=timedelta(seconds=TELEMETRY_SCAN_INTERVAL),
        )
        cfg = entry.data
        self.address = cfg.get(CONF_ADDRESS)
        self.serial = cfg.get(CONF_SERIAL) or entry.unique_id
        self.hub_id = entry.unique_id or self.serial
        self.diag_interval = int(cfg.get(CONF_DIAG_INTERVAL, DEFAULT_DIAG_INTERVAL))
        self.installer_access = bool(cfg.get(CONF_INSTALLER_ACCESS))
        self.ssh_management = self.installer_access and bool(
            cfg.get(CONF_SSH_MANAGEMENT)
        )
        self.powersets_password: str | None = cfg.get(
            CONF_POWERSETS_PASSWORD
        )
        self.client = CcaWebClient.from_config(hass, cfg)
        self.client.transport.abort_if_unavailable = lambda: self._http_unavailable
        self.state = CcaSystemData(
            serial=self.serial,
            cloud_upload_enabled=not cfg.get(CONF_DISABLE_CLOUD, False),
        )
        self._last_poll: dict[Report, float] = {}
        self._invalidated_reports: set[Report] = set()
        self._module_energy_samples: dict[
            str, tuple[float, float, float | None, str | None]
        ] = {}
        self._device_meta_sig: dict[str, tuple[object, ...]] = {}
        self._cca_device_info_cache: (
            tuple[tuple[object, ...], DeviceInfo] | None
        ) = None
        self._tap_device_info_cache: dict[
            str, tuple[tuple[object, ...], DeviceInfo]
        ] = {}
        self._device_info_cache: dict[
            str, tuple[tuple[object, ...], DeviceInfo]
        ] = {}
        self._http_unavailable = False
        self._issue_created = False
        self._callbacks: dict[str, list[Callable]] = {"taps": [], "modules": []}
        self._known: dict[str, set[str]] = {"taps": set(), "modules": set()}

    def invalidate_reports(self, *reports: Report) -> None:
        """Mark throttled reports due for the next coordinator refresh."""
        for report in reports:
            self._last_poll.pop(report, None)
            self._invalidated_reports.add(report)

    def forget_device(self, identifier: str) -> None:
        """Prune cached tracking state for a removed TAP or TS4 device."""
        self._known["taps"].discard(identifier)
        self._known["modules"].discard(identifier)
        self.state.taps.pop(identifier, None)
        self.state.modules.pop(identifier, None)
        self._tap_device_info_cache.pop(identifier, None)
        self._device_info_cache.pop(identifier, None)
        self._device_meta_sig.pop(identifier, None)
        self._device_meta_sig.pop(f"tap:{identifier}", None)
        self._module_energy_samples.pop(identifier, None)
        self.state.invalidate_aggregates()

    def _requested_reports(self) -> set[Report]:
        """Collect reports needed by active entity listeners and discovery callbacks."""
        requested = {
            report for context in self.async_contexts() if context for report in context
        }
        # Discovery must also run when no entities exist yet. Its consumer is
        # the sensor platform, which is not registered during the first refresh.
        if self._callbacks["taps"] or self._callbacks["modules"]:
            requested.update({Report.DISCOVERY, Report.INVENTORY})
        if self._callbacks["taps"]:
            requested.add(Report.GATEWAY_VERSIONS)
        if self._callbacks["modules"]:
            requested.add(Report.MODULE_VERSIONS)
        if not self.ssh_management:
            requested.discard(Report.SSH)
        if not self.state.cellular_detected:
            requested.discard(Report.CELLULAR)
        return requested

    def has_unpolled_requested_reports(self) -> bool:
        """Return True if any currently requested report has never been polled."""
        return bool(self._requested_reports() - self._last_poll.keys())

    async def async_set_cloud_upload(self, enabled: bool) -> None:
        await self.client.async_set_cloud_upload(enabled)
        self.state.cloud_upload_enabled = enabled
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data={**self.config_entry.data, CONF_DISABLE_CLOUD: not enabled},
        )
        self.async_update_listeners()

    async def async_start_ssh(self) -> None:
        """Start SSH through the explicitly configured management endpoint."""
        if not self.ssh_management:
            raise TigoError("No authenticated SSH management endpoint is configured")
        try:
            self.state.ssh_enabled = await self.client.transport.start_ssh()
        except PowerReportError:
            self.state.ssh_enabled = None
            raise
        finally:
            self.async_update_listeners()

    async def async_set_pv_off(self, active: bool) -> None:
        """Activate or release Rapid Shutdown (PV-OFF) via /cgi-bin/lmudui."""
        confirmed = await self.client.transport.set_pv_off(active)
        self.state.pv_off_active = confirmed
        if Report.TAP_PV_OFF in self._requested_reports():
            try:
                _, tap_states = await self.client.transport.pv_off_table()
                self._apply_pv_off_taps(tap_states)
            except PowerReportError:
                for tap in self.state.taps.values():
                    if self.state.is_tap_active(tap.mac):
                        tap.pv_off_state = "Active" if confirmed else "Inactive"
        else:
            for tap in self.state.taps.values():
                if self.state.is_tap_active(tap.mac):
                    tap.pv_off_state = "Active" if confirmed else "Inactive"
            self.invalidate_reports(Report.TAP_PV_OFF)
        self.async_update_listeners()

    async def async_set_ac_loss(self, enabled: bool) -> None:
        """Enable or disable AC Loss Rapid Shutdown via /cgi-bin/powersets."""
        res = await self.client.transport.set_ac_loss(
            enabled, password=self.powersets_password
        )
        self.state.ac_loss_enabled = (
            res.ac_loss_enabled if res.ac_loss_enabled is not None else enabled
        )
        if res.hw_vout_limit is not None:
            self.state.hw_vout_limit = res.hw_vout_limit
        self.invalidate_reports(Report.NODE_SETTINGS)
        self.async_update_listeners()

    async def async_set_hw_vout_limit(self, voltage: float) -> None:
        """Configure Hardware Vout Limit via /cgi-bin/powersets."""
        quantized = round(round(voltage / HW_VOUT_LIMIT_STEP) * HW_VOUT_LIMIT_STEP, 2)
        res = await self.client.transport.set_hw_vout_limit(
            quantized, password=self.powersets_password
        )
        self.state.hw_vout_limit = (
            res.hw_vout_limit if res.hw_vout_limit is not None else quantized
        )
        if res.ac_loss_enabled is not None:
            self.state.ac_loss_enabled = res.ac_loss_enabled
        self.invalidate_reports(Report.NODE_SETTINGS)
        self.async_update_listeners()

    @callback
    def _register(self, kind: str, cb: Callable):
        self._callbacks[kind].append(cb)
        if self._known[kind]:
            ordered = (
                _order_modules_parent_first(self._known[kind], self.state.modules)
                if kind == "modules"
                else sorted(self._known[kind])
            )
            cb(ordered)
        return lambda: self._callbacks[kind].remove(cb)

    def register_new_taps_callback(self, cb: Callable):
        return self._register("taps", cb)

    def register_new_modules_callback(self, cb: Callable):
        return self._register("modules", cb)

    @staticmethod
    def _normalize_nwid(value: str | None) -> str | None:
        """Normalize mesh short IDs while retaining their displayed meaning."""
        if not value:
            return None
        normalized = value.strip().upper().removeprefix("0X").lstrip("0")
        return normalized or "0"

    def _apply_mesh_nodes(self, nodes: dict[str, dict[str, Any]]) -> None:
        """Merge the hourly live mesh inventory without replacing existing objects."""
        live_taps: set[str] = set()
        for mac, metadata in nodes.items():
            module = self.state.modules.get(mac)
            if module is None:
                module = Ts4ModuleData(mac=mac, label=mac[-6:])
                self.state.modules[mac] = module

            label = metadata.get("label")
            if label:
                module.label = label
            barcode = metadata.get("barcode")
            if barcode:
                module.barcode = barcode
            gateway_mac = metadata.get("gateway_mac")
            if gateway_mac:
                module.gateway_mac = gateway_mac
                live_taps.add(gateway_mac)
                self.state.taps.setdefault(gateway_mac, TapGatewayData(mac=gateway_mac))
            if metadata.get("channel") is not None:
                module.channel = metadata["channel"]
            if "nwid" in metadata:
                module.nwid = metadata["nwid"]
            if "parent_nwid" in metadata:
                module.parent_nwid = metadata["parent_nwid"]
            if metadata.get("traceroute"):
                module.traceroute = metadata["traceroute"]
                module.hops = parse_traceroute_hops(module.traceroute)

        self.state._live_node_taps = live_taps
        if live_taps:
            self.state._taps_snapshot_received = True
        if self.state._taps_snapshot_received or live_taps:
            self.state.recompute_active_taps()
        self.state._live_node_modules = set(nodes)
        if nodes or self.state._discovery_modules or self.state._sysconfig_modules:
            self.state._inventory_received = True
            self.state.recompute_active_modules()

        # A short ID is only unique within its serving gateway, so never resolve
        # relays against a site-wide NWID map.
        current_macs = nodes.keys()
        by_gateway_and_nwid = {
            (module.gateway_mac, self._normalize_nwid(module.nwid)): mac
            for mac, module in self.state.modules.items()
            if mac in current_macs
            and module.gateway_mac
            and self._normalize_nwid(module.nwid)
        }
        proposed_parents: dict[str, str | None] = {}
        for mac in current_macs:
            module = self.state.modules[mac]
            parent_nwid = self._normalize_nwid(module.parent_nwid)
            if parent_nwid is None:
                if "parent_nwid" in nodes[mac]:
                    proposed_parents[mac] = module.gateway_mac
                continue
            parent_mac = by_gateway_and_nwid.get((module.gateway_mac, parent_nwid))
            proposed_parents[mac] = (
                parent_mac
                if parent_mac and parent_mac != module.mac
                else module.gateway_mac
            )

        for mac, parent_mac in proposed_parents.items():
            module = self.state.modules[mac]
            seen = {mac}
            candidate = parent_mac
            while candidate in proposed_parents:
                if candidate in seen:
                    parent_mac = module.gateway_mac
                    break
                seen.add(candidate)
                candidate = proposed_parents[candidate]
            module.parent_mac = parent_mac
        self.state.invalidate_aggregates()

    def _apply_mesh_sysconfig(self, sysconfig: dict[str, dict[str, Any]]) -> None:
        """Merge configured MPPT, String ID, label, and barcode from /cgi-bin/meshsysconfig."""
        for mac, cfg in sysconfig.items():
            module = self.state.modules.get(mac)
            if module is None:
                module = Ts4ModuleData(mac=mac, label=cfg.get("label") or mac[-6:])
                self.state.modules[mac] = module
            elif cfg.get("label") and module.label == mac[-6:]:
                module.label = cfg["label"]
            if cfg.get("barcode") and not module.barcode:
                module.barcode = cfg["barcode"]
            if cfg.get("channel") is not None and module.channel is None:
                module.channel = cfg["channel"]
            if "mppt" in cfg:
                module.mppt = cfg["mppt"]
            if "string_id" in cfg:
                module.string_id = cfg["string_id"]
        self.state._sysconfig_modules = set(sysconfig)
        if sysconfig or self.state._inventory_received:
            self.state._inventory_received = True
            self.state.recompute_active_modules()
        self.state.invalidate_aggregates()

    def _get_or_create_active_tap(self, mac: str) -> TapGatewayData | None:
        """Return an active TAP gateway, avoiding resurrection of decommissioned TAPs."""
        if not self.state.is_tap_active(mac):
            return None
        return self.state.taps.setdefault(mac, TapGatewayData(mac=mac))

    def _apply_version_cache(
        self, versions: dict[str, dict[str, str | None]]
    ) -> None:
        """Merge TS4 firmware version and !ES... calibration strings."""
        for mac, ver in versions.items():
            module = self.state.modules.get(mac)
            if module is None:
                continue
            if ver.get("version"):
                module.version = ver["version"]
            if ver.get("cal_string"):
                module.cal_string = ver["cal_string"]

    def _apply_gateway_versions(
        self, versions: dict[str, dict[str, str | None]]
    ) -> None:
        """Merge TAP Short IDs and firmware versions from /cgi-bin/meshpermgatewayid."""
        for mac, ver in versions.items():
            tap = self._get_or_create_active_tap(mac)
            if tap is None:
                continue
            if ver.get("short_id"):
                tap.short_id = ver["short_id"]
            if ver.get("version"):
                tap.version = ver["version"]

    def _apply_gateway_cfg(self, cfg_rows: dict[str, dict[str, Any]]) -> None:
        """Merge TAP Short ID, Active status, and wireless channel."""
        for mac, vals in cfg_rows.items():
            tap = self._get_or_create_active_tap(mac)
            if tap is None:
                continue
            if vals.get("short_id"):
                tap.short_id = vals["short_id"]
            if vals.get("active_status"):
                tap.active_status = vals["active_status"]
            if vals.get("channel") is not None:
                tap.channel = vals["channel"]

    def _apply_gateway_disc(self, disc_rows: dict[str, dict[str, str | None]]) -> None:
        """Merge TAP discovery mode."""
        for mac, vals in disc_rows.items():
            tap = self._get_or_create_active_tap(mac)
            if tap is None:
                continue
            if vals.get("discovery_mode"):
                tap.discovery_mode = vals["discovery_mode"]

    def _apply_pv_off_taps(self, tap_states: dict[str, str | None]) -> None:
        """Merge per-TAP PV-OFF broadcast state."""
        for mac, pv_state in tap_states.items():
            tap = self._get_or_create_active_tap(mac)
            if tap is None:
                continue
            if pv_state is not None:
                tap.pv_off_state = pv_state

    def _apply_node_smrt(self, smrt_rows: dict[str, dict[str, Any]]) -> None:
        """Merge per-TS4 confirmed HwVout limit and AcLoss status."""
        for mac, vals in smrt_rows.items():
            module = self.state.modules.get(mac)
            if module is None:
                continue
            if "hw_vout_limit" in vals:
                module.hw_vout_limit = vals["hw_vout_limit"]
            if "ac_loss" in vals:
                module.ac_loss = vals["ac_loss"]

    @staticmethod
    def _has_registered_device(registry: Any, mac: str, entry_id: str) -> bool:
        get_by_id = getattr(registry, "async_get_device_by_identifier", None)
        if callable(get_by_id):
            device = get_by_id((DOMAIN, mac), entry_id)
        else:
            device = registry.async_get_device(identifiers={(DOMAIN, mac)})
        if device is None:
            return False
        config_entry_id = getattr(device, "config_entry_id", None)
        if isinstance(config_entry_id, str):
            return config_entry_id == entry_id
        config_entries = getattr(device, "config_entries", None)
        if isinstance(config_entries, (set, frozenset, list, tuple)):
            return entry_id in config_entries
        return True

    def _async_update_module_devices(self) -> None:
        """Refresh registered TAP and TS4 device metadata and parent links."""
        registry = async_get_device_registry(self.hass)
        entry_id = self.config_entry.entry_id
        for tap in self.state.taps.values():
            if not self.state.is_tap_active(tap.mac):
                continue
            if tap.short_id is None and tap.version is None:
                continue
            if not self._has_registered_device(registry, tap.mac, entry_id):
                continue
            tap_info = build_tap_device_kwargs(self, tap.mac, tap)
            tap_sig = (
                tap_info.name,
                tap_info.model,
                tap_info.sw_version,
                getattr(tap_info, "via_device_id", None),
            )
            if self._device_meta_sig.get(f"tap:{tap.mac}") != tap_sig:
                self._device_meta_sig[f"tap:{tap.mac}"] = tap_sig
                registry.async_get_or_create(
                    config_entry_id=entry_id, **tap_info.as_dict()
                )

        for mac in _order_modules_parent_first(
            self.state.modules.keys(), self.state.modules
        ):
            if not self.state.is_module_active(mac):
                continue
            module = self.state.modules[mac]
            if not self._has_registered_device(registry, module.mac, entry_id):
                continue

            info = build_ts4_device_kwargs(self, module.mac, module)
            sig = (
                info.name,
                info.model,
                info.sw_version,
                info.hw_version,
                info.serial_number,
                getattr(info, "via_device_id", None),
            )
            if self._device_meta_sig.get(module.mac) == sig:
                continue
            self._device_meta_sig[module.mac] = sig
            registry.async_get_or_create(
                config_entry_id=entry_id, **info.as_dict()
            )

    def _apply_report(
        self,
        readings: dict[str, dict],
        now: float,
        *,
        available: bool = True,
        update_derived: bool = True,
    ) -> None:
        if available:
            self.state._live_power_modules = {
                mac
                for mac, data in readings.items()
                if (data.get("pin") is not None or data.get("vin") is not None)
                and (data.get("age") is None or data["age"] < REPORT_STALE_SECONDS)
            }
        else:
            self.state._live_power_modules.clear()
        if self.state._inventory_received:
            self.state.recompute_active_modules()

        for mac in readings.keys() - self.state.modules.keys():
            if not self.state.is_module_active(mac):
                continue
            self.state.modules[mac] = Ts4ModuleData(mac=mac, label=mac[-6:])
        ages = []
        for mac, mod in self.state.modules.items():
            if not self.state.is_module_active(mac):
                mod.vin = mod.vout = mod.pin = mod.iin = None
                mod.temp = mod.pwm = mod.rssi = mod.latency = None
                mod.string_performance_ratio = None
                continue
            data = readings.get(mac, {})
            age = data.get("age")
            if age is not None and age >= REPORT_STALE_SECONDS:
                data = {}
            mod.vin, mod.vout = data.get("vin"), data.get("vout")
            mod.pin, mod.iin = data.get("pin"), data.get("iin")
            mod.temp, mod.pwm, mod.rssi, mod.latency = (
                data.get("temp"),
                data.get("pwm"),
                data.get("rssi"),
                data.get("latency"),
            )
            if mod.effective_pin is not None and age is not None and age < REPORT_STALE_SECONDS:
                ages.append(age)

        self.state.power_available = available
        if ages:
            self.state.last_web_report_update = age_to_utc_timestamp(
                min(ages),
                self.state.last_web_report_update,
            )
        self._integrate_module_energy(readings, now)
        self.state.invalidate_aggregates()
        if update_derived:
            self._update_derived_metrics()

    def _integrate_module_energy(
        self, readings: dict[str, dict], now: float
    ) -> None:
        """Integrate fresh per-module output and reclaimed power samples."""
        for mac, module in self.state.modules.items():
            if not self.state.is_module_active(mac):
                self._module_energy_samples.pop(mac, None)
                continue
            data = readings.get(mac, {})
            age = data.get("age")
            if (
                module.effective_pin is None
                or age is None
                or age >= REPORT_STALE_SECONDS
                or module.pout is None
            ):
                self._module_energy_samples.pop(mac, None)
                continue

            sample_time = now - age
            current_recovered = module.recovered_power
            previous = self._module_energy_samples.get(mac)
            if previous is not None:
                then, previous_pout, previous_recovered, previous_gateway = previous
                elapsed = sample_time - then
                if -2.0 < elapsed < 2.0 and previous_gateway == module.gateway_mac:
                    continue
                if 2.0 <= elapsed < REPORT_STALE_SECONDS:
                    output_delta = (previous_pout + module.pout) * elapsed / 7_200_000
                    module.energy_kwh += output_delta
                    self.state.total_energy_kwh += output_delta
                    recovered_delta = 0.0
                    has_recovered_delta = (
                        previous_recovered is not None and current_recovered is not None
                    )
                    if has_recovered_delta:
                        recovered_delta = (
                            (previous_recovered + current_recovered)
                            * elapsed
                            / 7_200_000
                        )
                        module.recovered_energy_kwh += recovered_delta
                        self.state.recovered_energy_kwh += recovered_delta
                    if (
                        previous_gateway is not None
                        and previous_gateway == module.gateway_mac
                        and previous_gateway in self.state.taps
                    ):
                        tap = self.state.taps[previous_gateway]
                        tap.energy_kwh += output_delta
                        if has_recovered_delta:
                            tap.recovered_energy_kwh += recovered_delta
            self._module_energy_samples[mac] = (
                sample_time,
                module.pout,
                current_recovered,
                module.gateway_mac,
            )

    def _update_derived_metrics(self) -> None:
        groups: dict[tuple[str | None, str | None, str | None], list[Ts4ModuleData]] = {}
        modules_by_gateway: dict[str, list[Ts4ModuleData]] = {}
        for mac, mod in self.state.modules.items():
            if not self.state.is_module_active(mac):
                mod.string_performance_ratio = None
                continue
            groups.setdefault(
                (mod.gateway_mac, mod.mppt, mod.string_id), []
            ).append(mod)
            if mod.gateway_mac:
                modules_by_gateway.setdefault(mod.gateway_mac, []).append(mod)
        for group in groups.values():
            peak = max(m.effective_pin or 0.0 for m in group)
            for mod in group:
                pin = mod.effective_pin
                mod.string_performance_ratio = (
                    round(100 * pin / peak, 1)
                    if pin is not None and peak >= 5
                    else None
                )
        for mac, tap in self.state.taps.items():
            if not self.state.is_tap_active(mac):
                tap.connected_modules = 0
                tap.total_power = None
                tap.recovered_power = None
                tap.avg_rssi = None
                continue
            modules = modules_by_gateway.get(mac, [])
            tap.connected_modules = len(modules)
            powers = [p for m in modules if (p := m.pout) is not None]
            tap.total_power = (
                round(sum(powers), 1) if self.state.power_available else None
            )
            recovered = [
                r for m in modules if (r := m.recovered_power) is not None
            ]
            tap.recovered_power = (
                round(sum(recovered), 1) if self.state.power_available else None
            )
            rssis = [m.rssi for m in modules if m.rssi is not None and m.rssi != 0]
            tap.avg_rssi = round(sum(rssis) / len(rssis), 1) if rssis else None

    @callback
    def _update_http_issue(self, unavailable: bool) -> None:
        entry_id = self.config_entry.entry_id
        issue_id = f"{ISSUE_HTTP_UNAVAILABLE}_{entry_id}"
        if unavailable and find_repair_device(
            self.hass, self.address, self.serial
        ) is not None:
            if not self._issue_created:
                self._issue_created = True
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    issue_id,
                    config_entry_id=entry_id,
                    data={"entry_id": entry_id},
                    is_fixable=True,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key=ISSUE_HTTP_UNAVAILABLE,
                    translation_placeholders={"name": self.config_entry.title},
                )
        elif self._issue_created:
            self._issue_created = False
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    async def _async_refresh_mesh_reports(self, due: set[Report]) -> set[Report]:
        """Refresh discovery tables and requested mesh metadata and diagnostics."""
        transport = self.client.transport

        async def fetch_report(
            report: Report, fetch: Callable, apply: Callable
        ) -> tuple[Callable | None, Any, Report | None] | None:
            if report not in due:
                return None
            if self._http_unavailable:
                return None, None, report
            try:
                result = await fetch()
            except CcaHttpUnavailable as err:
                _LOGGER.debug("CCA became unavailable while updating %s: %s", report, err)
                self._http_unavailable = True
                return None, None, report
            except PowerReportError as err:
                _LOGGER.debug("Could not update %s: %s", report, err)
                if report in self._invalidated_reports:
                    return None, None, report
                return None
            self._http_unavailable = False
            return apply, result, None

        reports = (
            (Report.INVENTORY, transport.mesh_nodes, self._apply_mesh_nodes),
            (Report.INVENTORY, transport.mesh_sysconfig, self._apply_mesh_sysconfig),
            (
                Report.MODULE_VERSIONS,
                transport.version_cache,
                self._apply_version_cache,
            ),
            (
                Report.GATEWAY_VERSIONS,
                transport.gateway_versions,
                self._apply_gateway_versions,
            ),
            (Report.GATEWAY_CONFIG, transport.gateway_cfg, self._apply_gateway_cfg),
            (
                Report.GATEWAY_DISCOVERY,
                transport.gateway_disc,
                self._apply_gateway_disc,
            ),
        )
        results = await asyncio.gather(
            *(fetch_report(report, fetch, apply) for report, fetch, apply in reports)
        )
        failed_reports: set[Report] = set()
        for result in results:
            if result is not None:
                apply, data, failed = result
                if failed is not None:
                    failed_reports.add(failed)
                elif apply is not None:
                    apply(data)
        return failed_reports

    async def _async_refresh_power_report(
        self, due: set[Report]
    ) -> tuple[dict[str, dict], bool, bool] | None:
        """Refresh live TS4 readings when an enabled entity requests them."""
        if Report.POWER not in due:
            return None
        if self._http_unavailable:
            return {}, False, True
        try:
            readings = await self.client.transport.power_report()
        except CcaHttpUnavailable as err:
            _LOGGER.debug("CCA became unavailable while updating TS4 power: %s", err)
            self._http_unavailable = True
            return {}, False, True
        except PowerReportError as err:
            _LOGGER.debug("Could not update TS4 power: %s", err)
            return {}, False, False
        self._http_unavailable = False
        return readings, True, False

    async def _async_refresh_ssh(self, due: set[Report]) -> set[Report]:
        """Refresh configured SSH management state."""
        if Report.SSH not in due:
            return set()
        if self._http_unavailable:
            return {Report.SSH}
        try:
            self.state.ssh_enabled = await self.client.transport.ssh_state()
        except CcaHttpUnavailable:
            self.state.ssh_enabled = None
            return {Report.SSH}
        except PowerReportError:
            self.state.ssh_enabled = None
        return set()

    async def _async_refresh_shutdown_reports(self, due: set[Report]) -> set[Report]:
        """Read settings and request their mesh fallbacks only if needed."""
        shutdown_due = due & {
            Report.PV_OFF,
            Report.TAP_PV_OFF,
            Report.AC_LOSS,
            Report.VOUT_LIMIT,
            Report.NODE_SETTINGS,
        }
        if not shutdown_due:
            return set()
        if self._http_unavailable:
            return shutdown_due

        transport = self.client.transport
        failed: set[Report] = set()

        async def _refresh_pv_off() -> None:
            if not due & {Report.PV_OFF, Report.TAP_PV_OFF}:
                return
            pv = None
            pv_unavailable = False

            async def _fetch_lmudui() -> None:
                nonlocal pv, pv_unavailable
                try:
                    pv = await transport.pv_off_state()
                    self._http_unavailable = False
                except CcaHttpUnavailable as err:
                    _LOGGER.debug(
                        "CCA became unavailable while reading PV-OFF state: %s", err
                    )
                    pv_unavailable = True
                    self._http_unavailable = True
                    failed.update(due & {Report.PV_OFF, Report.TAP_PV_OFF})
                except PowerReportError as err:
                    _LOGGER.debug("Could not read lmudui PV-OFF state: %s", err)

            table_result: tuple[bool | None, dict[str, str | None]] | None = None

            async def _fetch_table() -> None:
                nonlocal table_result
                if self._http_unavailable:
                    failed.update(due & {Report.TAP_PV_OFF})
                    return
                try:
                    table_result = await transport.pv_off_table()
                    self._http_unavailable = False
                except CcaHttpUnavailable as err:
                    _LOGGER.debug(
                        "CCA became unavailable while updating PvOff table: %s", err
                    )
                    self._http_unavailable = True
                    failed.update(due & {Report.TAP_PV_OFF})
                    if pv is None and Report.PV_OFF in due:
                        failed.add(Report.PV_OFF)
                except PowerReportError as err:
                    _LOGGER.debug("Could not update PvOff table: %s", err)
                    if Report.TAP_PV_OFF in self._invalidated_reports:
                        failed.add(Report.TAP_PV_OFF)

            if Report.PV_OFF in due and Report.TAP_PV_OFF in due:
                await asyncio.gather(_fetch_lmudui(), _fetch_table())
            elif Report.PV_OFF in due:
                await _fetch_lmudui()
                if not pv_unavailable and pv is None:
                    await _fetch_table()
            else:
                await _fetch_table()

            if table_result is not None:
                fallback, tap_states = table_result
                self._apply_pv_off_taps(tap_states)
                if pv is None:
                    if self.state._taps_snapshot_received:
                        active_states = [
                            state
                            for mac, state in tap_states.items()
                            if self.state.is_tap_active(mac)
                            and state
                            in {"Active", "Deactivating", "Inactive", "Activating"}
                        ]
                        pv = (
                            any(
                                state in {"Active", "Deactivating"}
                                for state in active_states
                            )
                            if active_states
                            else None
                        )
                    else:
                        pv = fallback
            if pv is not None:
                self.state.pv_off_active = pv

        async def _refresh_powersets() -> None:
            if not due & {
                Report.AC_LOSS,
                Report.VOUT_LIMIT,
                Report.NODE_SETTINGS,
            }:
                return
            ac_loss = None
            vout = None
            powersets_unavailable = False
            node_settings: dict[str, dict[str, Any]] = {}

            async def _fetch_ps() -> None:
                nonlocal ac_loss, vout, powersets_unavailable
                try:
                    ps = await transport.powersets()
                    self._http_unavailable = False
                    ac_loss = ps.ac_loss_enabled
                    vout = ps.hw_vout_limit
                except CcaHttpUnavailable as err:
                    _LOGGER.debug(
                        "CCA became unavailable while reading PowerSets: %s", err
                    )
                    powersets_unavailable = True
                    self._http_unavailable = True
                    failed.update(
                        due
                        & {
                            Report.AC_LOSS,
                            Report.VOUT_LIMIT,
                            Report.NODE_SETTINGS,
                        }
                    )
                except PowerReportError as err:
                    _LOGGER.debug("Could not read PowerSets state: %s", err)

            async def _fetch_smrt(
                *, need_ac: bool = False, need_v: bool = False
            ) -> None:
                nonlocal node_settings
                if self._http_unavailable:
                    if Report.NODE_SETTINGS in due:
                        failed.add(Report.NODE_SETTINGS)
                    if need_ac:
                        failed.add(Report.AC_LOSS)
                    if need_v:
                        failed.add(Report.VOUT_LIMIT)
                    return
                try:
                    node_settings = await transport.node_smrt()
                    self._http_unavailable = False
                    self._apply_node_smrt(node_settings)
                except CcaHttpUnavailable as err:
                    _LOGGER.debug(
                        "CCA became unavailable while reading TS4 settings: %s", err
                    )
                    self._http_unavailable = True
                    if Report.NODE_SETTINGS in due:
                        failed.add(Report.NODE_SETTINGS)
                    if need_ac:
                        failed.add(Report.AC_LOSS)
                    if need_v:
                        failed.add(Report.VOUT_LIMIT)
                except PowerReportError as err:
                    _LOGGER.debug("Could not read node settings: %s", err)
                    if Report.NODE_SETTINGS in self._invalidated_reports:
                        failed.add(Report.NODE_SETTINGS)

            want_ps = bool(due & {Report.AC_LOSS, Report.VOUT_LIMIT})
            if want_ps and Report.NODE_SETTINGS in due:
                await asyncio.gather(_fetch_ps(), _fetch_smrt())
            elif want_ps:
                await _fetch_ps()
            elif Report.NODE_SETTINGS in due:
                await _fetch_smrt()

            need_ac_loss = (
                Report.AC_LOSS in due and ac_loss is None and not powersets_unavailable
            )
            need_vout = (
                Report.VOUT_LIMIT in due and vout is None and not powersets_unavailable
            )
            if (
                not powersets_unavailable
                and Report.NODE_SETTINGS not in due
                and (need_ac_loss or need_vout)
            ):
                await _fetch_smrt(need_ac=need_ac_loss, need_v=need_vout)

            if need_ac_loss:
                ac_states = {
                    status.casefold()
                    for mac, row in node_settings.items()
                    if mac in self.state.modules
                    and self.state.is_module_active(mac)
                    and (status := row.get("ac_loss"))
                    and status.casefold() in {"enabled", "disabled"}
                }
                if ac_states == {"enabled"}:
                    ac_loss = True
                elif ac_states == {"disabled"}:
                    ac_loss = False
            if need_vout:
                vout = next(
                    (
                        limit
                        for mac, row in node_settings.items()
                        if mac in self.state.modules
                        and self.state.is_module_active(mac)
                        and (limit := row.get("hw_vout_limit")) is not None
                    ),
                    None,
                )
            if ac_loss is not None:
                self.state.ac_loss_enabled = ac_loss
            if vout is not None:
                self.state.hw_vout_limit = vout

        await asyncio.gather(_refresh_pv_off(), _refresh_powersets())
        return failed

    def _poll_interval(self, report: Report) -> int:
        if report in {Report.POWER, Report.SSH}:
            return 0
        if report in {
            Report.DISCOVERY,
            Report.INVENTORY,
            Report.MODULE_VERSIONS,
            Report.GATEWAY_VERSIONS,
        }:
            return MESH_NODES_REFRESH_SECONDS
        return self.diag_interval

    async def _async_update_data(self) -> CcaSystemData:
        self._http_unavailable = False
        previous_sw_hw = (self.state.software, self.state.kernel)
        try:
            try:
                await self.client.async_fetch_device_info(self.state)
            except TigoError as err:
                self._module_energy_samples.clear()
                self._update_http_issue(isinstance(err, TigoConnectionError))
                raise UpdateFailed(
                    translation_domain=DOMAIN,
                    translation_key="update_failed",
                    translation_placeholders={"error": str(err)},
                ) from err
            requested = self._requested_reports()

            now = time.monotonic()
            if Report.POWER in self._last_poll and Report.POWER not in requested:
                self._apply_report({}, now, available=False, update_derived=True)
            for report in self._last_poll.keys() - requested:
                del self._last_poll[report]
            unpolled = requested - self._last_poll.keys()
            due = {
                report
                for report in requested
                if report not in self._last_poll
                or now - self._last_poll[report] >= self._poll_interval(report)
            }
            if (
                Report.POWER in due
                and Report.POWER in self._last_poll
                and Report.POWER not in self._invalidated_reports
                and now - self._last_poll[Report.POWER] < MIN_POWER_REFRESH_SECONDS
                and (self._invalidated_reports or (unpolled - {Report.POWER}))
            ):
                due.discard(Report.POWER)
            self._last_poll.update(dict.fromkeys(due, now))

            if due & {Report.DISCOVERY, Report.INVENTORY}:
                if await self.client.async_fetch_discovery(self.state) is True:
                    self._http_unavailable = True
                    self._module_energy_samples.clear()
                    if self.state.power_available:
                        self._apply_report(
                            {}, now, available=False, update_derived=True
                        )
                    self._update_http_issue(True)
                    for report in due:
                        self._last_poll.pop(report, None)
                    return self.state
            previous_mac = self.state.mac_address
            mesh_failures, power_result, diagnostics_unavailable = await asyncio.gather(
                self._async_refresh_mesh_reports(due),
                self._async_refresh_power_report(due),
                self.client.async_fetch_diagnostics(self.state, due),
            )
            failed_reports = set(mesh_failures)
            if diagnostics_unavailable is True:
                self._http_unavailable = True
                failed_reports.update(
                    due & {Report.NETWORK, Report.LED, Report.CELLULAR}
                )
            if power_result is not None:
                readings, available, connection_failed = power_result
                power_now = time.monotonic()
                if connection_failed:
                    self._http_unavailable = True
                    failed_reports.add(Report.POWER)
                else:
                    self._http_unavailable = False
                    if available:
                        self._last_poll[Report.POWER] = power_now
                self._apply_report(
                    readings,
                    power_now,
                    available=available,
                    update_derived=False,
                )
            if (mac := self.state.mac_address) and mac != previous_mac:
                async_get_device_registry(self.hass).async_get_or_create(
                    config_entry_id=self.config_entry.entry_id,
                    **build_cca_device_kwargs(self).as_dict(),
                )
            elif (
                (self.state.software, self.state.kernel) != previous_sw_hw
                and previous_sw_hw != (None, None)
            ):
                registry = async_get_device_registry(self.hass)
                if self._has_registered_device(
                    registry, self.hub_id, self.config_entry.entry_id
                ):
                    registry.async_get_or_create(
                        config_entry_id=self.config_entry.entry_id,
                        **build_cca_device_kwargs(self).as_dict(),
                    )
            shutdown_failures, ssh_failures = await asyncio.gather(
                self._async_refresh_shutdown_reports(due),
                self._async_refresh_ssh(due),
            )
            failed_reports.update(shutdown_failures)
            failed_reports.update(ssh_failures)
            for report in failed_reports:
                self._last_poll.pop(report, None)
            self._invalidated_reports -= due - failed_reports
            self._update_http_issue(self._http_unavailable)
            if power_result is not None or due & {
                Report.INVENTORY,
                Report.DISCOVERY,
                Report.MODULE_VERSIONS,
                Report.GATEWAY_VERSIONS,
                Report.GATEWAY_CONFIG,
            }:
                self.state.invalidate_aggregates()
                self._update_derived_metrics()
            if due & {
                Report.INVENTORY,
                Report.DISCOVERY,
                Report.MODULE_VERSIONS,
                Report.GATEWAY_VERSIONS,
                Report.GATEWAY_CONFIG,
            }:
                self._async_update_module_devices()
            for kind in self._callbacks:
                added = set(getattr(self.state, kind).keys() - self._known[kind])
                if kind == "taps":
                    added = {mac for mac in added if self.state.is_tap_active(mac)}
                elif kind == "modules":
                    added = {
                        mac for mac in added if self.state.is_module_active(mac)
                    }
                if added:
                    self._known[kind].update(added)
                    ordered = (
                        _order_modules_parent_first(added, self.state.modules)
                        if kind == "modules"
                        else sorted(added)
                    )
                    for cb in self._callbacks[kind]:
                        cb(ordered)
            return self.state
        finally:
            self._http_unavailable = False
