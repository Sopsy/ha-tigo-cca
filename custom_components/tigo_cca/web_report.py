"""Read live TS4 power values from the CCA's local Reports page."""

from __future__ import annotations

import asyncio
import base64
import json
import math
import re
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from aiohttp import ClientConnectionError, ClientSSLError, ServerFingerprintMismatch
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import HW_VOUT_LIMIT_MAX, HW_VOUT_LIMIT_MIN, HW_VOUT_LIMIT_STEP
from .models import normalize_mac as _normalize_mac

REPORT_PATH = "/cgi-bin/meshdatapower"
MESH_NODES_PATH = "/cgi-bin/meshnodes"
MESH_GATEWAY_CFG_PATH = "/cgi-bin/meshgatewaycfg"
MESH_GATEWAY_DISC_PATH = "/cgi-bin/meshgatewaydisc"
MESH_PERM_GATEWAY_ID_PATH = "/cgi-bin/meshpermgatewayid"
MESH_PV_OFF_PATH = "/cgi-bin/meshpvoff"
MESH_VERSION_CACHE_PATH = "/cgi-bin/meshversioncache"
MESH_NODE_VER_PATH = "/cgi-bin/meshnodever"
MESH_SYSCONFIG_PATH = "/cgi-bin/meshsysconfig"
MESH_NODE_SMRT_PATH = "/cgi-bin/meshnodesmrt"
LMUDUI_PATH = "/cgi-bin/lmudui"
POWERSETS_PATH = "/cgi-bin/powersets"
MOBILE_API_PATH = "/cgi-bin/mobile_api"
WEB_UI_QUERY = f"?api={MOBILE_API_PATH}"
SSH_MANAGEMENT_PATH = "/management/ssh"
MESH_TABLE_PATHS = frozenset(
    {
        REPORT_PATH,
        MESH_NODES_PATH,
        MESH_GATEWAY_CFG_PATH,
        MESH_GATEWAY_DISC_PATH,
        MESH_PERM_GATEWAY_ID_PATH,
        MESH_PV_OFF_PATH,
        MESH_VERSION_CACHE_PATH,
        MESH_NODE_VER_PATH,
        MESH_SYSCONFIG_PATH,
        MESH_NODE_SMRT_PATH,
    }
)
_MAX_REPORT_BYTES = 2_000_000
_MAX_BANNER_TEXT_CHARS = 8192
_MAX_POWERSETS_TEXT_CHARS = 65536
_THREAD_PARSE_MIN_CHARS = 16384
_MAX_CONCURRENT_REQUESTS = 3
_NUMBER_RE = re.compile(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?")
_HEADER_KEY_RE = re.compile(r"[^a-z0-9]")
_ACCESS_DENIED_RE = re.compile(r"Access\s+Denied", re.IGNORECASE)
_NO_DATA_RE = re.compile(r"No\s+data\s+arrived", re.IGNORECASE)
_OLD_TABLE_RE = re.compile(r"The\s+table\s+below\s+is", re.IGNORECASE)
_DATA_AGE_RE = re.compile(r"Data\s+is\s+at\s+least\s+(.{1,80}?)\s+old\.", re.IGNORECASE)
_DURATION_PART_RE = re.compile(
    r"(\d+(?:\.\d+)?|\.\d+)\s*"
    r"(days?|hrs?|hours?|mins?|minutes?|secs?|seconds?|us|ms)",
    re.IGNORECASE,
)
_SIMPLE_AGE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:s|sec(?:onds?)?)?", re.IGNORECASE)
_CLOCK_AGE_RE = re.compile(r"(\d+):(\d\d):(\d\d(?:\.\d+)?)")
_LMUDUI_STATE_1_RE = re.compile(r"lmudui\?(?:[^\"'>\s]*&)?state=1\b", re.IGNORECASE)
_LMUDUI_STATE_3_RE = re.compile(r"lmudui\?(?:[^\"'>\s]*&)?state=3\b", re.IGNORECASE)
_SAMPLE_AGE_SCALE = {
    "day": 86400,
    "hr": 3600,
    "hour": 3600,
    "min": 60,
    "minute": 60,
    "sec": 1,
    "second": 1,
    "us": 1e-6,
    "ms": 1e-3,
}
_REPORT_TIMEOUT_SECONDS = 20
_COLUMN_ALIASES = {
    "vin": {"vin", "vinv"},
    "vout": {"vout", "voutv"},
    "iin": {"iin", "iina"},
    "pin": {"pin", "pinw"},
    "pwm": {"pwm", "pwmpercent"},
    "temp": {"temp", "tempc", "temperature"},
    "rssi": {"rssi", "rssidbm"},
}


class PowerReportError(ValueError):
    """The CCA response was not a usable TS4 power report."""


class CcaHttpUnavailable(PowerReportError):
    """No response from the configured web server (not an HTTP or API error)."""


def normalize_web_origin(origin: str | None) -> str | None:
    """Validate and normalize an origin URL without a path, query, or credentials."""
    value = (origin or "").strip()
    if not value:
        return None
    if "\\" in value or any(
        char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value
    ):
        raise ValueError("control characters are not allowed")

    parsed = urlsplit(value)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("an http or https origin is required")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("credentials must be entered separately")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError("enter only the CCA web origin, without a path")
    try:
        port = parsed.port
    except ValueError as err:
        raise ValueError("invalid port") from err
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("invalid port")

    hostname = parsed.hostname.lower()
    if ":" in hostname:
        hostname = f"[{hostname}]"
    netloc = f"{hostname}:{port}" if port is not None else hostname
    return urlunsplit((parsed.scheme.lower(), netloc, "", "", ""))


class _TableParser(HTMLParser):
    """Collect cells even when the firmware embeds the report in a layout table."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        self._head_text: list[str] = []
        self._tail_text: deque[str] = deque()
        self._parents: list[
            tuple[
                list[list[str]] | None,
                list[str] | None,
                list[str] | None,
                int,
                bool,
            ]
        ] = []
        self._table: list[list[str]] | None = None
        self._row: list[str] | None = None
        self._cell: list[str] | None = None
        self._max_cols = 0
        self._cell_has_table = False
        self._head_chars = 0
        self._tail_chars = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        if tag == "table":
            if self._cell is not None:
                self._cell_has_table = True
            self._parents.append(
                (
                    self._table,
                    self._row,
                    self._cell,
                    self._max_cols,
                    self._cell_has_table,
                )
            )
            self._table, self._row, self._cell = [], None, None
            self._max_cols = 0
            self._cell_has_table = False
            self.tables.append(self._table)
        elif self._table is not None and tag == "tr":
            self._finish_cell()
            self._finish_row()
            self._row = []
        elif tag in {"td", "th"} and self._row is not None:
            self._finish_cell()
            self._cell = []
            self._cell_has_table = False
        elif self._cell is not None and tag in {"br", "p", "div"}:
            self._cell.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"td", "th"} and self._cell is not None:
            self._finish_cell()
        elif tag == "tr" and self._row is not None:
            self._finish_cell()
            self._finish_row()
        elif tag == "table" and self._parents:
            self._finish_cell()
            self._finish_row()
            (
                self._table,
                self._row,
                self._cell,
                self._max_cols,
                self._cell_has_table,
            ) = self._parents.pop()

    def close(self) -> None:
        super().close()
        self._finish_cell()
        self._finish_row()

    def _finish_cell(self) -> None:
        if self._cell is None:
            return
        if self._row is not None:
            self._row.append("".join(self._cell).strip())
        self._cell = None
        self._cell_has_table = False

    def _finish_row(self) -> None:
        if self._row is None:
            return
        if self._table is not None:
            self._max_cols = max(self._max_cols, len(self._row))
            self._table.append(self._row)
        self._row = None

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)
            if (
                self._table is not None
                and not self._cell_has_table
                and self._max_cols >= 3
                and len(self._table) >= 3
            ):
                return
        chunk = data
        if len(chunk) > _MAX_BANNER_TEXT_CHARS:
            half = _MAX_BANNER_TEXT_CHARS // 2
            chunk = f"{chunk[:half]} {chunk[-half:]}"
        if self._head_chars < _MAX_BANNER_TEXT_CHARS:
            self._head_text.append(chunk)
            self._head_chars += len(chunk)
        else:
            self._tail_text.append(chunk)
            self._tail_chars += len(chunk)
            while (
                len(self._tail_text) > 1
                and self._tail_chars - len(self._tail_text[0]) >= _MAX_BANNER_TEXT_CHARS
            ):
                self._tail_chars -= len(self._tail_text.popleft())

    def banner_text(self) -> str:
        return " ".join((*self._head_text, *self._tail_text))


def _header_key(value: str) -> str:
    return _HEADER_KEY_RE.sub("", value.casefold())


def _parse_number(value: str | None) -> float | None:
    if not value:
        return None
    match = _NUMBER_RE.match(value.strip())
    if match is None:
        return None
    try:
        number = float(match.group())
        return number if math.isfinite(number) else None
    except ValueError:
        return None


def _parse_int(value: str | None) -> int | None:
    number = _parse_number(value)
    return round(number) if number is not None else None


def _parse_html_tables(html: str, label: str) -> tuple[list[list[list[str]]], str]:
    """Parse HTML tables and banner text, rejecting malformed HTML and denied access."""
    parser = _TableParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception as err:
        raise PowerReportError(f"invalid {label} HTML response") from err

    text = parser.banner_text()
    if _ACCESS_DENIED_RE.search(text):
        raise PowerReportError(f"CCA denied access to {label} report")
    return parser.tables, text


def _parse_latency(value: str) -> float | None:
    lat = _sample_age(value)
    if lat is None:
        lat = _parse_number(value)
    return round(lat, 3) if lat is not None else None


def parse_power_report(html: str) -> dict[str, dict[str, float | None]]:
    """Parse scaled per-module values from the detailed columns of the power table."""
    tables, text = _parse_html_tables(html, "web")
    if _OLD_TABLE_RE.search(text) or _NO_DATA_RE.search(text):
        raise PowerReportError("CCA returned an old power table")
    table_age = 0.0
    if match := _DATA_AGE_RE.search(text):
        table_age = _sample_age(match[1])
        if table_age is None:
            raise PowerReportError("Unknown power table age")
    # The firmware's DataPower layout repeats summary columns before the more
    # precise, scaled values; prefer_last selects the detailed columns.
    return _parse_keyed_table(
        html,
        "TS4 power",
        {
            "mac": {"mac", "macaddress", "nodemac", "modulemac"},
            **_COLUMN_ALIASES,
            "age": {"sincemeasured"},
            "latency": {"latency"},
        },
        required_columns={"vin", "vout", "iin", "pin"},
        transforms={
            **dict.fromkeys(("vin", "vout", "iin", "pin", "temp"), _parse_number),
            "pwm": _parse_int,
            "rssi": _parse_int,
            "age": lambda v: None if (a := _sample_age(v)) is None else table_age + a,
            "latency": _parse_latency,
        },
        prefer_last=True,
        _parsed=(tables, text),
    )


def _sample_age(value: str) -> float | None:
    """Decode meshstatus's colored duration cells, including nonbreaking spaces."""
    cleaned = value.strip()
    if not cleaned:
        return None
    if match := _SIMPLE_AGE_RE.fullmatch(cleaned):
        return float(match[1])
    if match := _CLOCK_AGE_RE.fullmatch(cleaned):
        return int(match[1]) * 3600 + int(match[2]) * 60 + float(match[3])
    total = 0.0
    pos = 0
    found = False
    for part in _DURATION_PART_RE.finditer(cleaned):
        if cleaned[pos : part.start()].strip():
            return None
        unit = part[2].casefold()
        scale = _SAMPLE_AGE_SCALE.get(unit) or _SAMPLE_AGE_SCALE[unit.rstrip("s")]
        total += float(part[1]) * scale
        pos = part.end()
        found = True
    return total if found and not cleaned[pos:].strip() else None


def _clean_cell(value: str) -> str | None:
    return " ".join(value.split()) or None


def _nonzero_cell(value: str) -> str | None:
    cleaned = _clean_cell(value)
    return None if cleaned == "0" else cleaned


def _join_cr_cell(value: str) -> str | None:
    return (
        " - ".join(
            " ".join(part.split())
            for part in value.replace(r"\r", "\r").split("\r")
            if part.strip()
        )
        or None
    )


def parse_mesh_nodes(html: str) -> dict[str, dict[str, Any]]:
    """Parse the firmware's live Nodes table, keyed by normalized TS4 MAC."""
    return _parse_keyed_table(
        html,
        "Nodes",
        {
            "mac": {"mac", "macaddress", "nodemac"},
            "barcode": {"barcode", "serial", "serialnumber"},
            "label": {"label", "name"},
            "gateway_mac": {"gatewaymac", "gateway"},
            "channel": {"chan", "channel"},
            "nwid": {"nwid", "nodeid"},
            "parent_nwid": {"parn", "parentnwid", "parent"},
            "traceroute": {"traceroute", "trace"},
            "since_report": {"sincereport"},
        },
        max_age_seconds=3600,
        age_column="since_report",
        transforms={"channel": _parse_int, "gateway_mac": _normalize_mac},
    )


def _parse_keyed_table(
    html: str,
    label: str,
    aliases: dict[str, set[str]],
    *,
    required_columns: set[str] | None = None,
    max_age_seconds: float | None = None,
    age_column: str | None = None,
    transforms: dict[str, Callable[[str], Any]] | None = None,
    prefer_last: bool = False,
    _parsed: tuple[list[list[list[str]]], str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Parse a MAC-keyed meshstatus HTML table."""
    tables, text = _parsed if _parsed is not None else _parse_html_tables(html, label)
    if _NO_DATA_RE.search(text):
        raise PowerReportError(f"CCA returned an empty {label} report")
    if max_age_seconds is not None:
        if _OLD_TABLE_RE.search(text):
            raise PowerReportError(f"CCA returned an old {label} table")
        if match := _DATA_AGE_RE.search(text):
            page_age = _sample_age(match[1])
            if page_age is None or page_age >= max_age_seconds:
                raise PowerReportError(f"CCA returned a stale {label} table")

    needed = required_columns or set()
    skip_cols = {"mac"} | ({age_column} if age_column else set())
    transform = transforms or {}
    for table in tables:
        for header_row, headers in enumerate(table):
            normalized = [_header_key(cell) for cell in headers]
            indices = (
                range(len(normalized) - 1, -1, -1)
                if prefer_last
                else range(len(normalized))
            )
            columns = {
                name: next((i for i in indices if normalized[i] in names), None)
                for name, names in aliases.items()
            }
            mac_col = columns.get("mac")
            if mac_col is None or any(columns.get(col) is None for col in needed):
                continue

            rows: dict[str, dict[str, Any]] = {}
            stale_rows = 0
            age_col = columns.get(age_column) if age_column else None
            last_column = max(i for i in columns.values() if i is not None)
            for row in table[header_row + 1 :]:
                if len(row) <= last_column:
                    continue
                mac = _normalize_mac(row[mac_col])
                if mac is None:
                    continue
                if age_col is not None and max_age_seconds is not None:
                    report_age = _sample_age(row[age_col])
                    if report_age is not None and report_age >= max_age_seconds:
                        stale_rows += 1
                        continue
                rows[mac] = {
                    name: transform.get(name, _clean_cell)(row[index])
                    for name, index in columns.items()
                    if name not in skip_cols and index is not None and index < len(row)
                }
            if stale_rows and not rows:
                raise PowerReportError(f"CCA returned only stale {label} rows")
            return rows

    raise PowerReportError(f"no {label} table found")


def parse_gateway_cfg(html: str) -> dict[str, dict[str, Any]]:
    """Parse /cgi-bin/meshgatewaycfg (ShID, Active status, 802.15.4 channel)."""
    return _parse_keyed_table(
        html,
        "GatewayCfg",
        {
            "mac": {"gatewaymac", "mac"},
            "short_id": {"shid", "id"},
            "active_status": {"active"},
            "channel": {"chan", "channel"},
        },
        required_columns={"active_status", "channel"},
        transforms={"channel": _parse_int},
    )


def parse_gateway_disc(html: str) -> dict[str, dict[str, str | None]]:
    """Parse /cgi-bin/meshgatewaydisc (TAP discovery mode)."""
    raw = _parse_keyed_table(
        html,
        "GatewayDisc",
        {
            "mac": {"gatewaymac", "mac"},
            "discovery": {"discovery"},
            "disc_type": {"disctype", "discoverytype"},
        },
        required_columns={"disc_type"},
    )
    return {
        mac: {"discovery_mode": vals.get("disc_type") or vals.get("discovery")}
        for mac, vals in raw.items()
    }


def parse_gateway_versions(html: str) -> dict[str, dict[str, str | None]]:
    """Parse /cgi-bin/meshpermgatewayid (TAP Short ID and firmware version)."""
    return _parse_keyed_table(
        html,
        "PermGatewayId",
        {
            "mac": {"gatewaymac", "mac"},
            "short_id": {"id", "shid"},
            "version": {"gatewayversionstring", "versionstring", "version"},
        },
        required_columns={"version"},
        transforms={"version": _join_cr_cell},
    )


def _normalize_pv_off_cell(
    desired: str | None, actual: str | None
) -> tuple[bool | None, str | None]:
    """Translate meshpvoff power states ('On' = power on, 'Off' = PV-OFF active)."""
    token = (actual or desired or "").strip().casefold()
    want = (desired or "").strip().casefold()
    if token in {"off", "power off", "active"}:
        if want in {"on", "power on"} and actual:
            return True, "Deactivating"
        return True, "Active"
    if token in {"on", "power on", "inactive"}:
        if want in {"off", "power off"} and actual:
            return False, "Activating"
        return False, "Inactive"
    return None, (actual or desired)


def parse_pv_off_table(html: str) -> tuple[bool | None, dict[str, str | None]]:
    """Parse /cgi-bin/meshpvoff into (cca_pv_off_active, per_tap_pv_off_state)."""
    raw = _parse_keyed_table(
        html,
        "PvOff",
        {
            "mac": {"gatewaymac", "mac"},
            "desired": {"desired"},
            "actual": {"actual"},
        },
        required_columns={"actual"},
    )
    tap_states: dict[str, str | None] = {}
    flags: list[bool] = []
    for mac, vals in raw.items():
        is_active, label = _normalize_pv_off_cell(
            vals.get("desired"), vals.get("actual")
        )
        tap_states[mac] = label
        if is_active is not None:
            flags.append(is_active)
    cca_active = any(flags) if flags else None
    return cca_active, tap_states


def parse_version_cache(html: str) -> dict[str, dict[str, str | None]]:
    """Parse /cgi-bin/meshversioncache or /cgi-bin/meshnodever (TS4 version & CAL string)."""
    return _parse_keyed_table(
        html,
        "VersionCache",
        {
            "mac": {"nodemac", "mac"},
            "version": {"versionstring", "version"},
            "cal_string": {"calstring", "cal"},
        },
        required_columns={"version", "cal_string"},
    )


def parse_mesh_sysconfig(html: str) -> dict[str, dict[str, Any]]:
    """Parse /cgi-bin/meshsysconfig (configured TS4 label, barcode, MPPT, and String ID)."""
    return _parse_keyed_table(
        html,
        "SysConfig",
        {
            "mac": {"nodemac", "mac"},
            "barcode": {"barcode", "serial"},
            "label": {"label", "name"},
            "channel": {"chan", "channel"},
            "mppt": {"mppt"},
            "string_id": {"string", "stringid"},
        },
        required_columns={"mppt", "string_id"},
        transforms={
            "channel": _parse_int,
            "mppt": _nonzero_cell,
            "string_id": _nonzero_cell,
        },
    )


def parse_node_smrt(html: str) -> dict[str, dict[str, Any]]:
    """Parse /cgi-bin/meshnodesmrt (per-TS4 HwVout limit in Volts and AcLoss state)."""
    return _parse_keyed_table(
        html,
        "NodeSmrt",
        {
            "mac": {"nodemac", "mac"},
            "hw_vout_limit": {"hwvout", "hwvoutlimit"},
            "ac_loss": {"acloss"},
        },
        required_columns={"hw_vout_limit", "ac_loss"},
        transforms={"hw_vout_limit": _parse_number},
    )


def parse_lmudui_pv_off(html: str, *, require_determined: bool = False) -> bool | None:
    """Parse PV-OFF Rapid Shutdown state from /cgi-bin/lmudui."""
    if _ACCESS_DENIED_RE.search(html):
        raise PowerReportError("CCA denied access to lmudui")
    for err_marker in (
        "Error: /mnt/ffs is read-only",
        "Error: unsuccessfull attempt",
        "The On/Off state of this system could not be determined",
    ):
        if err_marker in html:
            if require_determined:
                raise PowerReportError(err_marker)
            return None
    lower = html.casefold()
    for on_flag, off_flag in (
        ("/images/red-blink-0.gif" in lower, "/images/green-on.gif" in lower),
        (bool(_LMUDUI_STATE_1_RE.search(html)), bool(_LMUDUI_STATE_3_RE.search(html))),
    ):
        if on_flag != off_flag:
            return on_flag
    if require_determined:
        raise PowerReportError("Could not confirm PV-OFF state from lmudui")
    return None


@dataclass(slots=True)
class PowersetsState:
    """Parsed state and form structure of /cgi-bin/powersets."""

    ac_loss_enabled: bool | None = None
    hw_vout_limit: float | None = None
    saved: bool = False
    errors: list[str] = field(default_factory=list)
    checked_radios: dict[str, str] = field(default_factory=dict)
    radio_options: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    checked_boxes: set[str] = field(default_factory=set)
    text_inputs: dict[str, str] = field(default_factory=dict)


class _PowersetsParser(HTMLParser):
    """Extract status banners, validation errors, and form controls from powersets."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.text_chunks: list[str] = []
        self.red_paragraphs: list[str] = []
        self.checked_radios: dict[str, str] = {}
        self.radio_options: dict[str, list[tuple[str, str]]] = {}
        self.checked_boxes: set[str] = set()
        self.text_inputs: dict[str, str] = {}
        self._in_red_p = False
        self._red_buf: list[str] = []
        self._cell_text: list[str] | None = None
        self._cell_radios: list[tuple[str, str]] = []
        self._cell_stack: list[tuple[list[str], list[tuple[str, str]]]] = []
        self._text_chars = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.casefold(): (v or "") for k, v in attrs}
        if tag == "p" and "red" in attr_map.get("style", "").casefold():
            self._in_red_p = True
            self._red_buf = []
        elif tag == "td":
            if self._cell_text is not None:
                self._cell_stack.append((self._cell_text, self._cell_radios))
            self._cell_text = []
            self._cell_radios = []
        elif tag == "input":
            itype = attr_map.get("type", "text").casefold()
            name = attr_map.get("name", "")
            value = attr_map.get("value", "")
            checked = "checked" in attr_map
            if not name:
                return
            if itype == "radio":
                if checked:
                    self.checked_radios[name] = value
                if self._cell_text is not None:
                    self._cell_radios.append((name, value))
                else:
                    self.radio_options.setdefault(name, []).append((value, ""))
            elif itype == "checkbox":
                if checked:
                    self.checked_boxes.add(name)
            elif itype == "text":
                self.text_inputs[name] = value

    def handle_endtag(self, tag: str) -> None:
        if tag == "p" and self._in_red_p:
            msg = " ".join("".join(self._red_buf).split())
            if msg:
                self.red_paragraphs.append(msg)
            self._in_red_p = False
        elif tag == "td" and self._cell_text is not None:
            label = " ".join("".join(self._cell_text).split()).casefold()
            for name, value in self._cell_radios:
                self.radio_options.setdefault(name, []).append((value, label))
            if self._cell_stack:
                self._cell_text, self._cell_radios = self._cell_stack.pop()
            else:
                self._cell_text = None
                self._cell_radios = []

    def handle_data(self, data: str) -> None:
        if self._text_chars < _MAX_POWERSETS_TEXT_CHARS:
            self.text_chunks.append(data)
            self._text_chars += len(data)
        if self._in_red_p:
            self._red_buf.append(data)
        if self._cell_text is not None:
            self._cell_text.append(data)


def parse_powersets(html: str) -> PowersetsState:
    """Parse /cgi-bin/powersets HTML for AC Loss, HwVoutLimit, and form defaults."""
    parser = _PowersetsParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception as err:
        raise PowerReportError("invalid PowerSets HTML response") from err

    text = " ".join(parser.text_chunks)
    if _ACCESS_DENIED_RE.search(text):
        raise PowerReportError("CCA denied access to PowerSets")
    if (
        not parser.radio_options
        and not parser.text_inputs
        and "Power Production Settings" not in text
        and "System set to enforce AcLoss" not in text
    ):
        raise PowerReportError("unrecognized PowerSets response")

    ac_loss: bool | None = None
    if "System set to enforce AcLoss ON" in text:
        ac_loss = True
    elif "System set to enforce AcLoss OFF" in text:
        ac_loss = False
    elif (checked_val := parser.checked_radios.get("ACL")) is not None:
        label = next(
            (
                lbl
                for val, lbl in parser.radio_options.get("ACL", [])
                if val == checked_val
            ),
            "",
        )
        if "enabled" in label:
            ac_loss = True
        elif "disabled" in label:
            ac_loss = False

    parsed_vout = _parse_number(parser.text_inputs.get("HWVOUT"))
    hw_vout = (
        round(parsed_vout, 2) if parsed_vout is not None and parsed_vout > 0 else None
    )

    return PowersetsState(
        ac_loss_enabled=ac_loss,
        hw_vout_limit=hw_vout,
        saved="Your changes have been saved." in text,
        errors=parser.red_paragraphs,
        checked_radios=parser.checked_radios,
        radio_options=parser.radio_options,
        checked_boxes=parser.checked_boxes,
        text_inputs=parser.text_inputs,
    )


class CcaHttpTransport:
    """Authenticated, bounded HTTP requests to allowed CCA endpoints only."""

    def __init__(
        self, hass: Any, origin: str, username: str | None, password: str | None
    ) -> None:
        """Initialize the CCA HTTP transport."""
        self.hass = hass
        normalized = normalize_web_origin(origin)
        if normalized is None or bool(username) != bool(password):
            raise ValueError("A web origin and paired credentials are required")
        self.origin: str = normalized
        self.headers: dict[str, str] = {}
        self._version_cache_path: str | None = None
        self._request_semaphore = asyncio.Semaphore(_MAX_CONCURRENT_REQUESTS)
        self.abort_if_unavailable: Callable[[], bool] | None = None
        if username:
            token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
            self.headers["Authorization"] = f"Basic {token}"

    async def get(self, path: str, params: dict[str, Any] | None = None) -> str:
        if path in MESH_TABLE_PATHS:
            if params is not None:
                raise ValueError("Unexpected CCA report parameters")
            return await self._request("GET", f"{path}{WEB_UI_QUERY}")
        if path in {LMUDUI_PATH, POWERSETS_PATH}:
            if params is not None and (
                path != LMUDUI_PATH
                or set(params) != {"State"}
                or params["State"] not in {"1", "3"}
            ):
                raise ValueError("Unexpected CCA control parameters")
            return await self._request("GET", f"{path}{WEB_UI_QUERY}", params=params)
        if path != MOBILE_API_PATH:
            raise ValueError("Unexpected CCA endpoint")
        return await self._request("GET", path, params=params)

    def _require_ssh_management(self) -> None:
        if not self.origin.startswith("https://") or not self.headers:
            raise PowerReportError("SSH management requires authenticated HTTPS")

    @staticmethod
    def _parse_ssh_state(body: str, expected: bool | None = None) -> bool:
        try:
            actual = json.loads(body)["enabled"]
        except (ValueError, TypeError, KeyError) as err:
            raise PowerReportError("Invalid SSH management response") from err
        if not isinstance(actual, bool) or (
            expected is not None and actual is not expected
        ):
            raise PowerReportError("SSH state not confirmed")
        return actual

    async def ssh_state(self) -> bool:
        """Read service state through the operator-provided management API."""
        self._require_ssh_management()
        return self._parse_ssh_state(await self._request("GET", SSH_MANAGEMENT_PATH))

    async def start_ssh(self) -> bool:
        """Start SSH; this transport intentionally has no stop operation."""
        self._require_ssh_management()
        body = await self._request("PUT", SSH_MANAGEMENT_PATH, json={"enabled": True})
        return self._parse_ssh_state(body, expected=True)

    async def _request(self, method: str, path: str, **kwargs: Any) -> str:
        session = async_get_clientsession(self.hass)
        async with self._request_semaphore:
            if self.abort_if_unavailable is not None and self.abort_if_unavailable():
                raise CcaHttpUnavailable("CCA web server did not respond")
            try:
                async with (
                    asyncio.timeout(_REPORT_TIMEOUT_SECONDS),
                    session.request(
                        method,
                        self.origin + path,
                        headers=self.headers,
                        allow_redirects=False,
                        **kwargs,
                    ) as response,
                ):
                    if response.status != 200:
                        raise PowerReportError(f"CCA returned HTTP {response.status}")
                    body = bytearray()
                    async for chunk in response.content.iter_chunked(65536):
                        if len(body) + len(chunk) > _MAX_REPORT_BYTES:
                            raise PowerReportError("CCA response too large")
                        body.extend(chunk)
                    return body.decode("utf-8", errors="replace")
            except PowerReportError:
                raise
            except (ClientSSLError, ServerFingerprintMismatch) as err:
                raise PowerReportError(
                    "Could not verify the CCA HTTPS connection"
                ) from err
            except (ClientConnectionError, ConnectionError, TimeoutError) as err:
                raise CcaHttpUnavailable("CCA web server did not respond") from err
            except Exception as err:
                raise PowerReportError(
                    "Unable to reach the configured CCA web interface"
                ) from err

    async def _parse_response(
        self, parser: Callable[..., Any], path: str, *args: Any
    ) -> Any:
        """Keep large report parsing off the Home Assistant event loop."""
        html = await self.get(path)
        if len(html) < _THREAD_PARSE_MIN_CHARS:
            return parser(html, *args)
        return await asyncio.to_thread(parser, html, *args)

    async def power_report(self) -> dict[str, dict[str, float | None]]:
        return await self._parse_response(parse_power_report, REPORT_PATH)

    async def mesh_nodes(self) -> dict[str, dict[str, Any]]:
        """Read the fixed, read-only firmware Nodes page."""
        return await self._parse_response(parse_mesh_nodes, MESH_NODES_PATH)

    async def gateway_cfg(self) -> dict[str, dict[str, Any]]:
        """Read TAP gateway configuration (ShID, Active status, Channel)."""
        return await self._parse_response(parse_gateway_cfg, MESH_GATEWAY_CFG_PATH)

    async def gateway_disc(self) -> dict[str, dict[str, str | None]]:
        """Read TAP gateway discovery mode."""
        return await self._parse_response(parse_gateway_disc, MESH_GATEWAY_DISC_PATH)

    async def gateway_versions(self) -> dict[str, dict[str, str | None]]:
        """Read TAP gateway permanent IDs and firmware versions."""
        return await self._parse_response(
            parse_gateway_versions, MESH_PERM_GATEWAY_ID_PATH
        )

    async def pv_off_table(self) -> tuple[bool | None, dict[str, str | None]]:
        """Read per-TAP and system PV-OFF broadcast status."""
        return await self._parse_response(parse_pv_off_table, MESH_PV_OFF_PATH)

    async def version_cache(self) -> dict[str, dict[str, str | None]]:
        """Read cached TS4 firmware versions and !ES... calibration strings."""
        paths = (
            (MESH_NODE_VER_PATH, MESH_VERSION_CACHE_PATH)
            if self._version_cache_path == MESH_NODE_VER_PATH
            else (MESH_VERSION_CACHE_PATH, MESH_NODE_VER_PATH)
        )
        last_error: PowerReportError | None = None
        for path in paths:
            try:
                versions = await self._parse_response(parse_version_cache, path)
            except CcaHttpUnavailable:
                raise
            except PowerReportError as err:
                last_error = err
                continue
            self._version_cache_path = path
            return versions
        raise last_error or PowerReportError("no VersionCache table found")

    async def mesh_sysconfig(self) -> dict[str, dict[str, Any]]:
        """Read configured TS4 MPPT and String assignments."""
        return await self._parse_response(parse_mesh_sysconfig, MESH_SYSCONFIG_PATH)

    async def node_smrt(self) -> dict[str, dict[str, Any]]:
        """Read per-TS4 confirmed HwVout limit and AcLoss state."""
        return await self._parse_response(parse_node_smrt, MESH_NODE_SMRT_PATH)

    async def pv_off_state(self) -> bool | None:
        """Read CCA PV-OFF state from /cgi-bin/lmudui."""
        return await self._parse_response(parse_lmudui_pv_off, LMUDUI_PATH)

    async def set_pv_off(self, active: bool) -> bool:
        """Activate (State=3) or deactivate (State=1) Rapid Shutdown PV-OFF."""
        target = "3" if active else "1"
        body = await self.get(LMUDUI_PATH, params={"State": target})
        confirmed = parse_lmudui_pv_off(body, require_determined=True)
        if confirmed is not active:
            raise PowerReportError("CCA did not confirm PV-OFF state transition")
        return confirmed

    async def powersets(self) -> PowersetsState:
        """Read AC Loss and Hardware Vout Limit settings from /cgi-bin/powersets."""
        return await self._parse_response(parse_powersets, POWERSETS_PATH)

    @staticmethod
    def _pick_radio(
        state: PowersetsState,
        group: str,
        keywords: tuple[str, ...],
        fallback: str | None = None,
    ) -> str | None:
        for val, label in state.radio_options.get(group, []):
            if any(k in label for k in keywords):
                return val
        return fallback

    def _build_powersets_form(
        self, current: PowersetsState, *, skip_group: str, password: str | None
    ) -> dict[str, str]:
        form: dict[str, str] = {}
        for grp in ("PIV", "DIS", "BOV", "VOL", "ACL"):
            if (
                grp != skip_group
                and (
                    chosen := self._pick_radio(
                        current, grp, ("unchanged",), current.checked_radios.get(grp)
                    )
                )
                is not None
            ):
                form[grp] = chosen
        if skip_group != "VOL" and "HWVOUT" in current.text_inputs:
            vol_set = self._pick_radio(
                current, "VOL", ("set the vout limit", "vout limit at")
            )
            if vol_set is not None and form.get("VOL") == vol_set:
                form["HWVOUT"] = current.text_inputs["HWVOUT"]
        for box in current.checked_boxes:
            form[box] = "on"
            field_name = box.removesuffix("_CHECK")
            if field_name in current.text_inputs:
                form[field_name] = current.text_inputs[field_name]
        form["PSWD"] = password or ""
        form["SUBMIT"] = "Save Changes"
        return form

    async def _post_powersets(
        self, form: dict[str, str], setting_name: str
    ) -> PowersetsState:
        response_html = await self._request(
            "POST", f"{POWERSETS_PATH}{WEB_UI_QUERY}", data=form
        )
        result = parse_powersets(response_html)
        if result.errors:
            raise PowerReportError(result.errors[0])
        if not result.saved:
            raise PowerReportError(f"CCA did not confirm {setting_name} setting")
        return result

    async def set_ac_loss(
        self, enabled: bool, *, password: str | None = None
    ) -> PowersetsState:
        """Enable or disable AC Loss Rapid Shutdown via POST /cgi-bin/powersets."""
        current = await self.powersets()
        form = self._build_powersets_form(current, skip_group="ACL", password=password)
        keywords = (
            ("will be enabled", "enabled")
            if enabled
            else ("will be disabled", "disabled")
        )
        form["ACL"] = self._pick_radio(current, "ACL", keywords) or (
            "1" if enabled else "2"
        )
        return await self._post_powersets(form, "AC Loss")

    async def set_hw_vout_limit(
        self, voltage: float, *, password: str | None = None
    ) -> PowersetsState:
        """Configure Hardware Vout Limit (2.0..200.0 V) via POST /cgi-bin/powersets."""
        if not math.isfinite(voltage) or not (
            HW_VOUT_LIMIT_MIN <= voltage <= HW_VOUT_LIMIT_MAX
        ):
            raise PowerReportError(
                f"Hardware Vout Limit must be between {HW_VOUT_LIMIT_MIN:.1f} and {HW_VOUT_LIMIT_MAX:.1f} V"
            )
        current = await self.powersets()
        form = self._build_powersets_form(current, skip_group="VOL", password=password)
        form["VOL"] = (
            self._pick_radio(
                current, "VOL", ("set the vout limit", "vout limit at", "set ")
            )
            or "1"
        )
        form["HWVOUT"] = (
            f"{round(voltage / HW_VOUT_LIMIT_STEP) * HW_VOUT_LIMIT_STEP:.2f}"
        )
        return await self._post_powersets(form, "Hardware Vout Limit")
