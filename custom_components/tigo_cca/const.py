"""Constants for the Tigo CCA integration."""

from __future__ import annotations

from enum import Enum, auto

from homeassistant.const import Platform

DOMAIN = "tigo_cca"
ISSUE_HTTP_UNAVAILABLE = "http_unavailable"

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.SWITCH,
    Platform.NUMBER,
]

# BLE GATT constants (btserver)
TIGO_SERIAL_PREFIX = "04C05B"
CHAR_NOTIFY_UUID = "00001a42-0000-1000-8000-00805f9b34fb"
CHAR_WRITE_UUID = "00001a44-0000-1000-8000-00805f9b34fb"
SID_OFFSET = 159260

# Hardware serial boundary between CCA and CCA2 (from Tigo mobile app useUnitType)
CCA2_MIN_SERIAL_INT = 0x04C05B9053F9

# Configuration keys
CONF_ADDRESS = "address"
CONF_SERIAL = "serial"
CONF_DIAG_INTERVAL = "diag_interval"
CONF_DISABLE_CLOUD = "disable_cloud"
CONF_INSTALLER_ACCESS = "installer_access"
CONF_WEB_ORIGIN = "web_origin"
CONF_WEB_USERNAME = "web_username"
CONF_WEB_PASSWORD = "web_password"
CONF_POWERSETS_PASSWORD = "powersets_password"
CONF_CLEAR_POWERSETS_PASSWORD = "clear_powersets_password"
CONF_SSH_MANAGEMENT = "ssh_management"

# Hardware Vout Limit bounds enforced by meshdcd (sub_07F6F0) and Smrt_.. (0.05 V LSB)
HW_VOUT_LIMIT_MIN = 2.0
HW_VOUT_LIMIT_MAX = 200.0
HW_VOUT_LIMIT_STEP = 0.05

# Datacenter host values for /mnt/ffs/mgmtu/conf/dcid.ini ([Default] Server)
DEFAULT_CLOUD_HOST = "datacenter.tigoenergy.com"
DISABLED_CLOUD_HOST = "127.0.0.1"

# Units not provided as StrEnums in homeassistant.const
UNIT_OHM = "Ω"

# Update intervals (seconds)
TELEMETRY_SCAN_INTERVAL = 60
MIN_POWER_REFRESH_SECONDS = TELEMETRY_SCAN_INTERVAL
DIAG_INTERVAL_1_MINUTE = 60
DIAG_INTERVAL_5_MINUTES = 300
DIAG_INTERVAL_15_MINUTES = 900
REPORT_STALE_SECONDS = 300
MESH_NODES_REFRESH_SECONDS = 3600
DIAG_INTERVAL_1_HOUR = 3600
DEFAULT_DIAG_INTERVAL = DIAG_INTERVAL_1_HOUR


class Report(Enum):
    """Data sources shared by enabled entities."""

    INVENTORY = auto()
    DISCOVERY = auto()
    POWER = auto()
    NETWORK = auto()
    LED = auto()
    CELLULAR = auto()
    MODULE_VERSIONS = auto()
    GATEWAY_VERSIONS = auto()
    GATEWAY_CONFIG = auto()
    GATEWAY_DISCOVERY = auto()
    TAP_PV_OFF = auto()
    PV_OFF = auto()
    NODE_SETTINGS = auto()
    AC_LOSS = auto()
    VOUT_LIMIT = auto()
    SSH = auto()
