"""HTTP setup with an optional Bluetooth address hint."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    CcaWebClient,
    TigoCcaClient,
    TigoError,
    extract_serial_from_service_info,
    normalize_ble_address,
    serial_matches_ble_address,
)
from .const import (
    CONF_ADDRESS,
    CONF_CLEAR_POWERSETS_PASSWORD,
    CONF_DIAG_INTERVAL,
    CONF_DISABLE_CLOUD,
    CONF_INSTALLER_ACCESS,
    CONF_POWERSETS_PASSWORD,
    CONF_SERIAL,
    CONF_SSH_MANAGEMENT,
    CONF_WEB_ORIGIN,
    CONF_WEB_PASSWORD,
    CONF_WEB_USERNAME,
    DEFAULT_DIAG_INTERVAL,
    DIAG_INTERVAL_1_HOUR,
    DIAG_INTERVAL_1_MINUTE,
    DIAG_INTERVAL_5_MINUTES,
    DIAG_INTERVAL_15_MINUTES,
    DOMAIN,
)
from .models import CcaSystemData, normalize_mac
from .web_report import normalize_web_origin

if TYPE_CHECKING:
    from bleak.backends.device import BLEDevice
    from homeassistant.components.bluetooth import BluetoothServiceInfoBleak

_LOGGER = logging.getLogger(__name__)


class TigoCcaConfigFlow(ConfigFlow, domain=DOMAIN):
    """Validate both manual and discovered entries against the HTTP device identity."""

    VERSION = 1

    def __init__(self) -> None:
        super().__init__()
        self._address: str | None = None
        self._ble_device: BLEDevice | None = None
        self._discovered_serial: str | None = None
        self._hint = ""
        self._title_name = "Tigo CCA"

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        self._address = normalize_ble_address(discovery_info.address)
        if not self._address:
            return self.async_abort(reason="invalid_address")
        serial = extract_serial_from_service_info(discovery_info, self._address)
        raw_name = getattr(discovery_info, "name", None)
        advertised_serial = (
            normalize_mac(raw_name) if isinstance(raw_name, str) else None
        )
        for entry in self._async_current_entries():
            entry_addr = normalize_ble_address(entry.data.get(CONF_ADDRESS))
            if entry_addr == self._address:
                return self.async_abort(reason="already_configured")
            if entry_addr is None and (
                advertised_serial is None or len(advertised_serial) != 12
            ):
                entry_serial = entry.data.get(CONF_SERIAL) or getattr(
                    entry, "unique_id", None
                )
                if serial_matches_ble_address(entry_serial, self._address):
                    serial = normalize_mac(entry_serial) or serial
                    break
        await self.async_set_unique_id(serial)
        self._abort_if_unique_id_configured(updates={CONF_ADDRESS: self._address})
        self._ble_device = discovery_info.device
        self._title_name = f"Tigo CCA {serial}"
        self.context["title_placeholders"] = {"name": self._title_name}
        return self.async_show_form(
            step_id="bluetooth_confirm",
            data_schema=vol.Schema({}),
            description_placeholders={"name": self._title_name},
        )

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is None:
            return self.async_show_form(
                step_id="bluetooth_confirm",
                data_schema=vol.Schema({}),
                description_placeholders={"name": self._title_name},
            )
        await self._async_fetch_ble_hint()
        if self._discovered_serial:
            await self.async_set_unique_id(
                self._discovered_serial, raise_on_progress=False
            )
            self._abort_if_unique_id_configured(
                updates={CONF_ADDRESS: self._address} if self._address else None
            )
            self._title_name = f"Tigo CCA {self._discovered_serial}"
            self.context["title_placeholders"] = {"name": self._title_name}
        return await self.async_step_user()

    async def _async_fetch_ble_hint(self) -> None:
        """Query identity and IP address over BLE only after user confirmation."""
        if not self._address or self._ble_device is None:
            return
        client = TigoCcaClient(lambda: self._ble_device, self._address)
        try:
            async with asyncio.timeout(10), client.async_ble_session():
                raw_serial = (await client.async_get_device_info()).get("serial")
                if isinstance(raw_serial, str) and raw_serial.strip():
                    self._discovered_serial = raw_serial.strip().upper()
                info = await client.async_get_network_info()
            state = CcaSystemData(serial=self._discovered_serial or "CCA")
            CcaWebClient._apply_network_info(state, info)
            ip = ipaddress.ip_address(state.ip_address or "")
            if not ip.is_unspecified and not ip.is_loopback:
                self._hint = f"http://[{ip}]" if ip.version == 6 else f"http://{ip}"
        except Exception as err:  # noqa: BLE001 -- BLE adapters use backend-specific errors
            _LOGGER.debug("CCA address hint unavailable: %s", type(err).__name__)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._configure("user", user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._configure(
            "reconfigure", user_input, self._get_reconfigure_entry()
        )

    async def _configure(self, step, user_input, entry=None) -> ConfigFlowResult:
        current = entry.data if entry else {}
        errors = {}
        if user_input is not None:
            try:
                origin = normalize_web_origin(user_input.get(CONF_WEB_ORIGIN))
                if not origin:
                    raise ValueError
            except ValueError:
                errors[CONF_WEB_ORIGIN] = "invalid_web_origin"
            if not errors:
                username = user_input.get(CONF_WEB_USERNAME, "").strip()
                password = user_input.get(CONF_WEB_PASSWORD, "")
                raw_powersets_password = user_input.get(CONF_POWERSETS_PASSWORD, "")
                if user_input.get(CONF_CLEAR_POWERSETS_PASSWORD):
                    powersets_password = None
                elif raw_powersets_password:
                    powersets_password = raw_powersets_password
                elif origin == current.get(CONF_WEB_ORIGIN):
                    powersets_password = current.get(CONF_POWERSETS_PASSWORD)
                else:
                    powersets_password = None
                if (
                    origin == current.get(CONF_WEB_ORIGIN)
                    and username
                    and username == current.get(CONF_WEB_USERNAME)
                ):
                    password = password or current.get(CONF_WEB_PASSWORD)
                if bool(username) != bool(password) or ":" in username:
                    errors["base"] = "web_auth_incomplete"
                elif user_input.get(CONF_SSH_MANAGEMENT):
                    if not user_input.get(CONF_INSTALLER_ACCESS):
                        errors[CONF_SSH_MANAGEMENT] = "ssh_requires_installer"
                    elif not (username and origin.startswith("https://")):
                        errors[CONF_SSH_MANAGEMENT] = "ssh_requires_https"
            if not errors:
                client = CcaWebClient(self.hass, origin, username, password)
                try:
                    info = await client.async_get_device_info()
                    serial = info.get("serial")
                    if not isinstance(serial, str) or not serial.strip():
                        raise TigoError("Missing CCA serial")
                    serial = serial.strip().upper()
                except TigoError:
                    errors["base"] = "cannot_connect"
            if not errors:
                expected = current.get(CONF_SERIAL) or self._discovered_serial
                if expected and expected.upper() != serial:
                    return self.async_abort(reason="wrong_device")
                if not entry:
                    await self.async_set_unique_id(serial, raise_on_progress=False)
                    self._abort_if_unique_id_configured(
                        updates={CONF_ADDRESS: self._address}
                        if self._address
                        else None
                    )
                disable_cloud = bool(user_input.get(CONF_DISABLE_CLOUD, False))
                if disable_cloud != bool(current.get(CONF_DISABLE_CLOUD)):
                    try:
                        await client.async_set_cloud_upload(not disable_cloud)
                    except TigoError:
                        errors["base"] = "cloud_config_failed"
            if not errors:
                data = {
                    CONF_WEB_ORIGIN: origin,
                    CONF_WEB_USERNAME: username or None,
                    CONF_WEB_PASSWORD: password or None,
                    CONF_POWERSETS_PASSWORD: powersets_password or None,
                    CONF_SERIAL: serial,
                    CONF_ADDRESS: self._address or current.get(CONF_ADDRESS),
                    CONF_DIAG_INTERVAL: int(
                        user_input.get(CONF_DIAG_INTERVAL, DEFAULT_DIAG_INTERVAL)
                    ),
                    CONF_DISABLE_CLOUD: disable_cloud,
                    CONF_INSTALLER_ACCESS: bool(user_input.get(CONF_INSTALLER_ACCESS)),
                    CONF_SSH_MANAGEMENT: bool(user_input.get(CONF_SSH_MANAGEMENT)),
                }
                if entry:
                    return self.async_update_reload_and_abort(entry, data_updates=data)
                return self.async_create_entry(title=f"Tigo CCA {serial}", data=data)

        values = {**current, **(user_input or {})}
        fields: dict[Any, Any] = {
            vol.Required(
                CONF_WEB_ORIGIN, default=values.get(CONF_WEB_ORIGIN) or self._hint
            ): str,
            vol.Optional(
                CONF_WEB_USERNAME, default=values.get(CONF_WEB_USERNAME) or ""
            ): str,
            vol.Optional(CONF_WEB_PASSWORD): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            ),
            vol.Optional(CONF_POWERSETS_PASSWORD): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            ),
        }
        if step == "reconfigure":
            fields[
                vol.Optional(
                    CONF_CLEAR_POWERSETS_PASSWORD,
                    default=bool(values.get(CONF_CLEAR_POWERSETS_PASSWORD)),
                )
            ] = bool
        fields.update(
            {
                vol.Required(
                    CONF_DIAG_INTERVAL,
                    default=str(values.get(CONF_DIAG_INTERVAL, DEFAULT_DIAG_INTERVAL)),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            str(DIAG_INTERVAL_1_MINUTE),
                            str(DIAG_INTERVAL_5_MINUTES),
                            str(DIAG_INTERVAL_15_MINUTES),
                            str(DIAG_INTERVAL_1_HOUR),
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                        translation_key=CONF_DIAG_INTERVAL,
                    )
                ),
                vol.Required(
                    CONF_DISABLE_CLOUD, default=bool(values.get(CONF_DISABLE_CLOUD))
                ): bool,
                vol.Required(
                    CONF_INSTALLER_ACCESS,
                    default=bool(values.get(CONF_INSTALLER_ACCESS)),
                ): bool,
                vol.Optional(
                    CONF_SSH_MANAGEMENT, default=bool(values.get(CONF_SSH_MANAGEMENT))
                ): bool,
            }
        )
        schema = vol.Schema(fields)
        return self.async_show_form(step_id=step, data_schema=schema, errors=errors)
