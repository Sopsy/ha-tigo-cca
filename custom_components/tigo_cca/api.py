"""HTTP commissioning API and optional BLE discovery and recovery for Tigo CCA."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from .const import (
    CHAR_NOTIFY_UUID,
    CHAR_WRITE_UUID,
    CONF_WEB_ORIGIN,
    CONF_WEB_PASSWORD,
    CONF_WEB_USERNAME,
    DEFAULT_CLOUD_HOST,
    DISABLED_CLOUD_HOST,
    SID_OFFSET,
    TIGO_SERIAL_PREFIX,
    Report,
)
from .models import (
    CcaSystemData,
    TapGatewayData,
    Ts4ModuleData,
    age_to_utc_timestamp,
    normalize_mac,
)
from .web_report import CcaHttpTransport, CcaHttpUnavailable, PowerReportError

bluetooth: Any = None
with suppress(ImportError):
    from homeassistant.components import bluetooth

bleak: Any = None
with suppress(ImportError):
    import bleak

bleak_retry_connector: Any = None
with suppress(ImportError):
    import bleak_retry_connector

if TYPE_CHECKING:
    from bleak import BleakClient
    from bleak.backends.device import BLEDevice


class TigoError(Exception):
    """Base exception for Tigo CCA communication errors."""


class TigoConnectionError(TigoError, ConnectionError):
    """The CCA could not be reached over the selected transport."""


DISC_COUNTS_RE = re.compile(r"(\d+)\s*/\s*(\d+)")
HOST_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def normalize_ble_address(raw: str | None) -> str | None:
    """Normalize a Bluetooth MAC address to uppercase colon-separated AA:BB:CC:DD:EE:FF."""
    hex_only = normalize_mac(raw)
    if hex_only is not None and len(hex_only) == 12:
        return ":".join(hex_only[i : i + 2] for i in range(0, 12, 2))
    return None


def serial_matches_ble_address(serial: str | None, address: str | None) -> bool:
    """Return True if BLE MAC matches the CCA serial or its +1 Bluetooth interface MAC."""
    norm_serial = normalize_mac(serial)
    norm_addr = normalize_mac(address)
    if (
        norm_serial is None
        or norm_addr is None
        or len(norm_serial) != 12
        or len(norm_addr) != 12
    ):
        return False
    if norm_serial == norm_addr:
        return True
    if norm_serial.startswith(TIGO_SERIAL_PREFIX) and norm_addr.startswith(
        TIGO_SERIAL_PREFIX
    ):
        return int(norm_serial, 16) + 1 == int(norm_addr, 16)
    return False


def extract_serial_from_service_info(
    info: Any, fallback_address: str | None = None
) -> str:
    """Extract the 12-hex CCA serial (UnitID) from a BLE advertisement or fallback MAC."""
    raw_name = getattr(info, "name", None)
    name = raw_name.strip() if isinstance(raw_name, str) else ""
    cleaned_name = normalize_mac(name)
    if cleaned_name is not None and len(cleaned_name) == 12:
        return cleaned_name
    addr = normalize_ble_address(
        getattr(info, "address", None)
    ) or normalize_ble_address(fallback_address)
    if addr:
        return addr.replace(":", "")
    return "CCA"


def find_repair_device(
    hass: Any, address: str | None, serial: str | None
) -> BLEDevice | None:
    """Find this entry in connectable advertisements, never a nearby-device fallback."""
    if not serial or "bluetooth" not in hass.config.components or bluetooth is None:
        return None

    address = normalize_ble_address(address)
    expected_serial = normalize_mac(serial) or serial.strip().upper()
    for info in bluetooth.async_discovered_service_info(hass, connectable=True):
        info_addr = normalize_ble_address(getattr(info, "address", None))
        if address and info_addr == address:
            return info.device
        raw_name = getattr(info, "name", None)
        cleaned_name = (
            normalize_mac(raw_name) if isinstance(raw_name, str) else None
        )
        if cleaned_name is not None and len(cleaned_name) == 12:
            if cleaned_name == expected_serial:
                return info.device
            continue
        if extract_serial_from_service_info(info).upper() == expected_serial or (
            address is None
            and serial_matches_ble_address(expected_serial, info_addr)
        ):
            return info.device
    return None


def compute_sid(uts: int | str) -> str:
    """Compute the 128-char lowercase SHA-512 session key from DEVICE_INFO uts."""
    val = int(uts) + SID_OFFSET
    return hashlib.sha512(f"{val}".encode("ascii")).hexdigest()


def encode_ble_param(value: Any) -> str:
    """Percent-encode a BLE parameter value matching the Tigo mobile app."""
    return quote(str(value), safe="")


def build_ble_packet(req_id: int, params: dict[str, Any]) -> bytes:
    """Serialize a BLE command dictionary into [req_id] + 'k=v ...' + '\\0'."""
    body = " ".join(f"{k}={encode_ble_param(v)}" for k, v in params.items())
    return bytes([req_id & 0xFF]) + body.encode("ascii") + b"\x00"


def _to_int(val: str | float | None) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(float(val))
    except (ValueError, TypeError):
        return None


class TigoCcaClient:
    """BLE GATT client for optional Tigo CCA address discovery and recovery."""

    def __init__(
        self,
        ble_device_lookup: Callable[[], BLEDevice | None] | None = None,
        address: str | None = None,
    ) -> None:
        """Initialize the CCA BLE client."""
        self._ble_lookup = ble_device_lookup
        self.address = normalize_ble_address(address)
        self._sid: str | None = None
        self._req_id = 1
        self._ble_lock = asyncio.Lock()
        self._ble_owner_task: asyncio.Task[Any] | None = None
        self._active_ble_client: BleakClient | None = None
        self._ble_session_depth = 0
        self._active_notify_cb: Callable[[bytearray], None] | None = None

    def _next_req_id(self) -> int:
        self._req_id = (self._req_id % 254) + 1
        return self._req_id

    def _dispatch_ble_notify(self, _sender: Any, data: bytearray) -> None:
        if self._active_notify_cb is not None:
            self._active_notify_cb(data)

    @asynccontextmanager
    async def async_ble_session(self) -> AsyncIterator[None]:
        """Open and reuse a single task-owned BLE GATT connection across commands."""
        current_task = asyncio.current_task()
        if (
            current_task is not None
            and current_task is self._ble_owner_task
            and self._ble_session_depth > 0
            and self._active_ble_client is not None
        ):
            self._ble_session_depth += 1
            try:
                yield
            finally:
                self._ble_session_depth -= 1
            return

        async with self._ble_lock:
            if bleak is None or bleak_retry_connector is None:
                raise TigoConnectionError("BLE backend is not available")

            ble_device = self._ble_lookup() if self._ble_lookup else None
            if ble_device is None:
                raise TigoConnectionError("Tigo CCA BLE device is not reachable")

            dev_addr = normalize_ble_address(getattr(ble_device, "address", None))
            if dev_addr:
                self.address = dev_addr

            client: BleakClient | None = None
            notify_started = False
            for attempt in range(2):
                client = await bleak_retry_connector.establish_connection(
                    bleak.BleakClient,
                    ble_device,
                    self.address or getattr(ble_device, "address", "Tigo CCA"),
                    max_attempts=3,
                )
                try:
                    await client.start_notify(
                        CHAR_NOTIFY_UUID, self._dispatch_ble_notify
                    )
                    notify_started = True
                    break
                except Exception as err:
                    with suppress(Exception):
                        await client.disconnect()
                    if attempt == 0:
                        await asyncio.sleep(0.5)
                        refreshed = (
                            self._ble_lookup() if self._ble_lookup else ble_device
                        )
                        if refreshed is not None:
                            ble_device = refreshed
                            ref_addr = normalize_ble_address(
                                getattr(ble_device, "address", None)
                            )
                            if ref_addr:
                                self.address = ref_addr
                    else:
                        raise TigoConnectionError(
                            f"Failed to start BLE notifications on Tigo CCA: {err}"
                        ) from err

            if client is None:
                raise TigoConnectionError("Failed to establish a Bluetooth connection")
            self._ble_owner_task = current_task
            self._active_ble_client = client
            self._ble_session_depth = 1
            try:
                yield
            finally:
                self._active_notify_cb = None
                self._ble_session_depth = 0
                self._active_ble_client = None
                self._ble_owner_task = None
                if notify_started:
                    with suppress(Exception):
                        await client.stop_notify(CHAR_NOTIFY_UUID)
                with suppress(Exception):
                    await client.disconnect()

    async def _send_ble_packet(
        self, req_id: int, packet: bytes, timeout: float = 10.0
    ) -> dict[str, Any]:
        """Transmit a serialized 0x1A44 packet and reassemble 0x1A42 notifications in sequence."""
        async with self.async_ble_session():
            client = self._active_ble_client
            if client is None:
                raise TigoConnectionError("BLE client session is not active")

            be_chunks: dict[int, bytes] = {}
            le_chunks: dict[int, bytes] = {}
            be_final: int | None = None
            le_final: int | None = None
            resolved_chunks: dict[int, bytes] | None = None
            done = asyncio.Event()

            def _on_chunk(data: bytearray) -> None:
                nonlocal be_final, le_final, resolved_chunks
                if len(data) < 3 or data[0] != req_id:
                    return
                be_seq = int.from_bytes(data[1:3], "big")
                le_seq = int.from_bytes(data[1:3], "little")
                payload = bytes(data[3:])
                be_chunks[be_seq] = payload
                le_chunks[le_seq] = payload
                if b"\x00" in payload:
                    be_final = be_seq
                    le_final = le_seq
                if (
                    be_final is not None
                    and len(be_chunks) == be_final + 1
                    and all(idx in be_chunks for idx in range(be_final + 1))
                ):
                    resolved_chunks = be_chunks
                    done.set()
                elif (
                    le_final is not None
                    and (le_final >= 256 or 1 not in be_chunks)
                    and len(le_chunks) == le_final + 1
                    and all(idx in le_chunks for idx in range(le_final + 1))
                ):
                    resolved_chunks = le_chunks
                    done.set()

            self._active_notify_cb = _on_chunk
            try:
                await client.write_gatt_char(CHAR_WRITE_UUID, packet, response=True)
                await asyncio.wait_for(done.wait(), timeout=timeout)
            except TimeoutError as err:
                raise TigoConnectionError(
                    "Timed out waiting for complete BLE notification response"
                ) from err
            finally:
                self._active_notify_cb = None

            if resolved_chunks is None:
                raise TigoError("Incomplete BLE response")
            assembled = b"".join(
                resolved_chunks[i] for i in range(len(resolved_chunks))
            )
            raw_json = (
                assembled.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
            )
            try:
                return json.loads(raw_json)
            except json.JSONDecodeError as err:
                raise TigoError(
                    f"Malformed BLE JSON response: {raw_json[:120]}"
                ) from err

    async def _send_raw_ble(
        self, params: dict[str, Any], timeout: float = 10.0
    ) -> dict[str, Any]:
        """Serialize params and send one native mobile_api command over BLE."""
        req_id = self._next_req_id()
        packet = build_ble_packet(req_id, params)
        return await self._send_ble_packet(req_id, packet, timeout=timeout)

    async def async_get_network_info(self) -> dict[str, Any]:
        """Call the fixed NETWORK_INFO command over BLE."""
        async with self.async_ble_session():
            if not self._sid:
                await self.async_get_device_info()
            payload = {"cmd": "NETWORK_INFO", "sid": self._sid}
            resp = await self._send_raw_ble(payload)
            if resp.get("code") == 255:
                await self.async_get_device_info()
                payload["sid"] = self._sid
                resp = await self._send_raw_ble(payload)

            code = resp.get("code")
            if code != 0:
                raise TigoError(resp.get("msg") or f"BLE NETWORK_INFO failed (code {code})")
            return resp

    # -------------------------------------------------------------------------
    # Native mobile_api read commands
    # -------------------------------------------------------------------------

    async def async_get_device_info(self) -> dict[str, Any]:
        """Call cmd=DEVICE_INFO over BLE and update cached sid."""
        resp = await self._send_raw_ble({"cmd": "DEVICE_INFO"})
        code = resp.get("code")
        if code not in (None, 0):
            raise TigoError(resp.get("msg") or f"DEVICE_INFO failed (code {code})")
        if "uts" in resp:
            self._sid = compute_sid(resp["uts"])
        return resp

    async def async_reboot_cca(self, expected_serial: str) -> None:
        """Verify identity and send one reboot in the same BLE session."""
        expected = (
            normalize_mac(expected_serial) or expected_serial.strip().upper()
            if expected_serial
            else ""
        )
        async with self.async_ble_session():
            info = await self.async_get_device_info()
            raw_actual = str(info.get("serial", "")).strip()
            actual = normalize_mac(raw_actual) or raw_actual.upper()
            if not expected or actual != expected or "uts" not in info or not self._sid:
                raise TigoError("Could not verify the CCA for reboot")
            response = await self._send_raw_ble({"cmd": "REBOOT", "sid": self._sid})
            if response.get("code") != 0:
                raise TigoError("CCA did not confirm the BLE reboot command")


class CcaWebClient:
    """Local mobile API and mesh report client; never opens a GATT session."""

    def __init__(
        self,
        hass,
        origin: str,
        username: str | None = None,
        password: str | None = None,
    ):
        self.transport = CcaHttpTransport(hass, origin, username, password)
        self._sid: str | None = None
        self._session_lock = asyncio.Lock()

    @classmethod
    def from_config(cls, hass, cfg) -> CcaWebClient:
        """Use the same web origin and credentials for polling and repair checks."""
        return cls(
            hass,
            cfg[CONF_WEB_ORIGIN],
            cfg.get(CONF_WEB_USERNAME),
            cfg.get(CONF_WEB_PASSWORD),
        )

    async def _request(self, cmd: str, **params: Any) -> dict[str, Any]:
        try:
            result = json.loads(
                await self.transport.get("/cgi-bin/mobile_api", {"cmd": cmd, **params})
            )
        except CcaHttpUnavailable as err:
            raise TigoConnectionError(str(err)) from err
        except PowerReportError as err:
            raise TigoError(str(err)) from err
        except ValueError as err:
            raise TigoError(f"No usable response to {cmd}") from err
        if not isinstance(result, dict) or not isinstance(result.get("code"), int):
            raise TigoError(f"Invalid response to {cmd}")
        return result

    async def _handshake(self) -> dict[str, Any]:
        response = await self._request("DEVICE_INFO")
        if (
            response["code"] != 0
            or not str(response.get("uts", "")).isascii()
            or not str(response.get("uts", "")).isdigit()
        ):
            raise TigoError("CCA did not authorize a local API session")
        self._sid = compute_sid(response["uts"])
        return response

    async def async_get_device_info(self) -> dict[str, Any]:
        async with self._session_lock:
            return await self._handshake()

    async def _command(self, cmd: str, **params: Any) -> dict[str, Any]:
        sid = self._sid
        if sid is None:
            async with self._session_lock:
                if self._sid is None:
                    await self._handshake()
                sid = self._sid
        assert sid is not None
        response = await self._request(cmd, sid=sid, **params)
        if response["code"] == 255:
            async with self._session_lock:
                if self._sid == sid:
                    await self._handshake()
                sid = self._sid
            assert sid is not None
            response = await self._request(cmd, sid=sid, **params)
        if response["code"] not in ((0, 4) if cmd == "SET_DCID_CONFIGS" else (0,)):
            raise TigoError(f"{cmd} failed (code {response['code']})")
        return response

    @staticmethod
    def _apply_device_info(state: CcaSystemData, dev_info: dict[str, Any]) -> None:
        """Apply DEVICE_INFO response fields to CcaSystemData."""
        raw_serial = dev_info.get("serial")
        if isinstance(raw_serial, str) and raw_serial.strip():
            state.serial = raw_serial.strip().upper()
        state.software = dev_info.get("software") or state.software

        for item in dev_info.get("status", []):
            item_id = item.get("id")
            st_val = item.get("status")
            st_ok = st_val == 0
            name = str(item.get("name", ""))
            if item_id == 1:
                state.internet_ok = st_ok
            elif item_id == 2:
                state.inverter_ok = st_ok
            elif item_id == 3:
                state.gateway_comm_ok = st_ok
            elif item_id == 4:
                state.modules_comm_ok = st_ok
            elif item_id == 5:
                m = DISC_COUNTS_RE.search(name)
                if m:
                    state.found_modules = int(m.group(1))
                    state.total_modules = int(m.group(2))
            elif item_id == 8 and ":" in name:
                state.last_cloud_sync = name.split(":", 1)[1].strip()
            elif item_id == 9:
                state.cellular_detected = st_val == 1
            elif item_id == 10:
                state.cellular_up = st_val == 1
            elif item_id == 11 and ":" in name:
                state.kernel = name.split(":", 1)[1].strip()

    @staticmethod
    def _apply_network_info(state: CcaSystemData, net: dict[str, Any]) -> None:
        """Apply NETWORK_INFO response fields to CcaSystemData."""
        if net.get("code") not in (None, 0):
            return
        eth = net.get("eth") if isinstance(net.get("eth"), dict) else {}
        wlan = net.get("wlan") if isinstance(net.get("wlan"), dict) else {}
        eth_ip = str(eth.get("ip") or "").strip()
        wlan_ip = str(wlan.get("ip") or "").strip()
        valid_eth = eth_ip not in {"", "0.0.0.0", "::"}
        valid_wlan = wlan_ip not in {"", "0.0.0.0", "::"}
        active_interface = str(net.get("dev") or net.get("type") or "").casefold()
        if active_interface.startswith(("wlan", "wifi", "wlp")):
            active_net = wlan
        elif active_interface.startswith(("eth", "en")):
            active_net = eth
        else:
            active_net = eth if valid_eth else wlan if valid_wlan else {}
        reported_ip = str(net.get("ip") or net.get("ipa") or "").strip()
        active_ip = str(active_net.get("ip") or "").strip()
        state.ip_address = (
            (reported_ip if reported_ip not in {"0.0.0.0", "::"} else None)
            or (active_ip if active_ip not in {"0.0.0.0", "::"} else None)
            or state.ip_address
        )
        state.network_type = (
            net.get("dev")
            or net.get("type")
            or active_net.get("dev")
            or state.network_type
        )
        state.wifi_ssid = net.get("ssid") or wlan.get("ssid") or state.wifi_ssid
        for candidate_mac in (active_net.get("mac"), net.get("mac")):
            normalized_mac = normalize_ble_address(candidate_mac)
            if normalized_mac and normalized_mac not in {
                "00:00:00:00:00:00",
                "FF:FF:FF:FF:FF:FF",
            }:
                state.mac_address = normalized_mac
                break

    @staticmethod
    def _apply_led_status(state: CcaSystemData, led: dict[str, Any]) -> None:
        """Apply GET_LED_STATUS response fields to CcaSystemData."""
        if led.get("code") not in (None, 0) or not isinstance(
            led.get("led_status"), dict
        ):
            return
        led_obj = led["led_status"]
        colour = led_obj.get("led_colour")
        if colour is not None:
            state.led_colour = str(colour)
        verbose = led_obj.get("verbose")
        if (
            isinstance(verbose, str)
            and verbose.strip().casefold() == "not implemented"
        ):
            verbose = None
        state.led_status = verbose or led_obj.get("status") or state.led_status

    @staticmethod
    def _apply_cellular_info(state: CcaSystemData, cell: dict[str, Any]) -> None:
        """Apply CELLULAR_INFO response fields to CcaSystemData."""
        if cell.get("code") not in (None, 0):
            return
        if (det := _to_int(cell.get("is_detected"))) is not None:
            state.cellular_detected = det == 1
        if (up := _to_int(cell.get("is_up"))) is not None:
            state.cellular_up = up == 1
        carrier = cell.get("carrier") or cell.get("Carrier") or cell.get("iccid")
        if carrier:
            state.cellular_carrier = str(carrier)
        sig = _to_int(
            cell.get("signal") or cell.get("SignalQuality") or cell.get("rssi")
        )
        if sig is not None:
            state.cellular_signal = sig

    @staticmethod
    def _apply_discovery_modules(
        state: CcaSystemData,
        modules: list[dict[str, Any]],
    ) -> None:
        """Update inventory without overwriting newer report measurements."""
        active_taps = state.active_tap_macs()
        default_gw = next(iter(active_taps)) if len(active_taps) == 1 else None
        discovered: set[str] = set()
        for mod_obj in modules:
            if not isinstance(mod_obj, dict):
                continue
            mac = normalize_mac(mod_obj.get("mac"))
            if mac is None:
                continue
            discovered.add(mac)
            mod = state.modules.get(mac)
            if mod is None:
                mod = Ts4ModuleData(mac=mac, label=mac[-6:], gateway_mac=default_gw)
                state.modules[mac] = mod

            mod.hw_version = _to_int(mod_obj.get("hardware_version"))
            if mod.gateway_mac is None and default_gw:
                mod.gateway_mac = default_gw
        state._discovery_modules = discovered
        if discovered or state.total_modules == 0:
            state._inventory_received = True
            state.recompute_active_modules()

    async def async_fetch_device_info(self, state: CcaSystemData) -> None:
        """Refresh the HTTP session, CCA identity and built-in status."""
        self._apply_device_info(state, await self.async_get_device_info())

    async def async_fetch_discovery(self, state: CcaSystemData) -> bool:
        """Refresh the discovery snapshot, not live panel telemetry."""
        prev_discovery_ts = state.last_discovery_update
        try:
            disc = await self._command("DISCOVERY_STATUS", gwt="1")
        except (TigoConnectionError, CcaHttpUnavailable):
            return True
        except TigoError:
            return False
        if disc.get("code") == 0:
            state.discovery_percent = _to_int(disc.get("percent"))
            if (fm := _to_int(disc.get("found_modules"))) is not None:
                state.found_modules = fm
            if (tm := _to_int(disc.get("total_modules"))) is not None:
                state.total_modules = tm
            if (fg := _to_int(disc.get("found_gateways"))) is not None:
                state.found_gateways = fg
            if (tg := _to_int(disc.get("total_gateways"))) is not None:
                state.total_gateways = tg
            if state.discovery_percent is None:
                total_units = (state.total_modules or 0) + (state.total_gateways or 0)
                if total_units > 0:
                    found_units = (state.found_modules or 0) + (
                        state.found_gateways or 0
                    )
                    state.discovery_percent = round((found_units * 100) / total_units)
            state.enemies_count = len(disc.get("enemies") or [])

            if isinstance(disc.get("gateways"), list):
                active_taps = {
                    mac
                    for gw_mac in disc["gateways"]
                    if (mac := normalize_mac(gw_mac)) is not None
                }
                state._discovery_taps = active_taps
                state._taps_snapshot_received = True
                state.recompute_active_taps()
                for mac in active_taps:
                    state.taps.setdefault(mac, TapGatewayData(mac=mac))

            if isinstance(modules := disc.get("modules"), list):
                self._apply_discovery_modules(state, modules)
                state.last_discovery_update = age_to_utc_timestamp(
                    _to_int(disc.get("last_update")),
                    prev_discovery_ts,
                )
        return False

    async def async_fetch_diagnostics(
        self, state: CcaSystemData, reports: set[Report]
    ) -> bool:
        """Refresh only requested mobile API diagnostics."""
        for report, cmd, apply in (
            (Report.NETWORK, "NETWORK_INFO", self._apply_network_info),
            (Report.LED, "GET_LED_STATUS", self._apply_led_status),
            (Report.CELLULAR, "CELLULAR_INFO", self._apply_cellular_info),
        ):
            if report not in reports or (
                report is Report.CELLULAR and not state.cellular_detected
            ):
                continue
            try:
                apply(state, await self._command(cmd))
            except (TigoConnectionError, CcaHttpUnavailable):
                return True
            except TigoError:
                continue
        return False

    # -------------------------------------------------------------------------
    # Native mobile_api Control Actions
    # -------------------------------------------------------------------------

    async def async_reboot_cca(self) -> None:
        """Reboot the CCA via cmd=REBOOT."""
        await self._command("REBOOT")

    async def async_sync_cloud_now(self) -> None:
        """Push buffered data to Tigo cloud immediately via cmd=DEVICE_DATA_EXPORT."""
        await self._command("DEVICE_DATA_EXPORT")

    async def async_start_discovery(self) -> None:
        """Start traditional TS4 discovery from sysconfig.xml via cmd=DISCOVERY_INIT."""
        await self._command("DISCOVERY_INIT")

    async def async_test_gateways(self) -> None:
        """Run RS-485 TAP gateway link verification and restart meshdcd via cmd=DEVICE_FIND_GW."""
        await self._command("DEVICE_FIND_GW", gwt="1")

    async def async_turn_modules_on(self) -> None:
        """Send native cmd=DEVICE_MODULES_ON."""
        await self._command("DEVICE_MODULES_ON")

    async def async_enable_data_logging(self) -> None:
        """Save /mnt/ffs/mgmtu/conf/dcid.ini and send ReloadConfig to DCID via cmd=SET_DCID_CONFIGS."""
        await self._command("SET_DCID_CONFIGS")

    async def async_set_datacenter_host(self, host: str) -> None:
        """Update [Default] Server in /mnt/ffs/mgmtu/conf/dcid.ini and reload DCID via HTTP."""
        cleaned = host.strip()
        if not cleaned or not HOST_RE.match(cleaned):
            raise TigoError(f"Invalid datacenter host: {host!r}")
        await self._command("SET_DCID_CONFIGS", host=cleaned)

    async def async_set_cloud_upload(self, enabled: bool) -> None:
        """Enable cloud uploads (datacenter.tigoenergy.com) or disable them (127.0.0.1) via HTTP."""
        target_host = DEFAULT_CLOUD_HOST if enabled else DISABLED_CLOUD_HOST
        await self.async_set_datacenter_host(target_host)

    async def async_run_network_test(self) -> None:
        """Start a CCA network diagnostic check via cmd=NETWORK_RUN_TEST."""
        await self._command("NETWORK_RUN_TEST", rts="1")
