"""Tests for Tigo CCA config flow, sensors, buttons, switches, and number entities."""

from __future__ import annotations

import json
import sys
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from tests.ha_stubs import (
    FakeHomeAssistantError,
    find_desc,
    html_table,
    install_ha_stubs,
    make_coordinator,
    make_default_ble_mock,
    make_entry,
    setup_entities,
    vol,
)

install_ha_stubs()

from custom_components.tigo_cca import button, config_flow, number, sensor, switch
from custom_components.tigo_cca import coordinator as coordinator_mod
from custom_components.tigo_cca.api import CcaWebClient, TigoCcaClient, TigoError
from custom_components.tigo_cca.const import (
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
    DEFAULT_CLOUD_HOST,
    DISABLED_CLOUD_HOST,
    Report,
)
from custom_components.tigo_cca.models import (
    CcaSystemData,
    TapGatewayData,
    Ts4ModuleData,
)
from custom_components.tigo_cca.web_report import PowerReportError

_BASE_INPUT = {
    CONF_WEB_ORIGIN: "http://cca.local",
    CONF_DIAG_INTERVAL: "3600",
    CONF_DISABLE_CLOUD: False,
    CONF_INSTALLER_ACCESS: False,
}


def _radio(name: str, val: str, text: str, checked: bool = False) -> str:
    chk = ' checked="checked"' if checked else ""
    return f'<tr><td><input type="radio" name="{name}" value="{val}"{chk} />{text}</td></tr>'


class TestConfigFlow(unittest.IsolatedAsyncioTestCase):
    """Test user setup, reconfigure, cloud upload config, and BLE discovery hints."""

    async def test_manual_http_setup_and_credentials(self) -> None:
        flow = config_flow.TigoCcaConfigFlow()
        saved = {
            CONF_WEB_ORIGIN: "https://cca.local",
            CONF_WEB_USERNAME: "operator",
            CONF_WEB_PASSWORD: "secret",
        }
        flow._get_reconfigure_entry = MagicMock(return_value=MagicMock(data=saved))
        with patch.object(
            CcaWebClient,
            "async_get_device_info",
            AsyncMock(return_value={"serial": "04C05B905400"}),
        ):
            result = await flow.async_step_user(saved)
            self.assertEqual(
                (result["type"], flow.unique_id), ("create_entry", "04C05B905400")
            )

            unchanged = await flow.async_step_reconfigure(
                {**saved, CONF_WEB_PASSWORD: ""}
            )
            self.assertEqual(unchanged["data_updates"][CONF_WEB_PASSWORD], "secret")

            changed = await flow.async_step_reconfigure(
                {
                    **saved,
                    CONF_WEB_ORIGIN: "https://another.local",
                    CONF_WEB_PASSWORD: "",
                }
            )
            self.assertEqual(changed["errors"], {"base": "web_auth_incomplete"})

            invalid = await flow.async_step_user(
                {CONF_WEB_ORIGIN: "http://cca.local/cgi-bin"}
            )
            self.assertIn(CONF_WEB_ORIGIN, invalid["errors"])
            self.assertEqual(
                invalid["data_schema"](_BASE_INPUT)[CONF_DIAG_INTERVAL], "3600"
            )
            for bad in (
                {
                    CONF_WEB_ORIGIN: "http://cca.local",
                    CONF_ADDRESS: "04:C0:5B:80:78:F6",
                },
                {**_BASE_INPUT, CONF_DIAG_INTERVAL: "999"},
            ):
                with self.assertRaises(vol.Invalid):
                    invalid["data_schema"](bad)

            for extra, exp_err in (
                (
                    {CONF_INSTALLER_ACCESS: False, CONF_SSH_MANAGEMENT: True},
                    "ssh_requires_installer",
                ),
                (
                    {
                        CONF_WEB_ORIGIN: "http://cca.local",
                        CONF_INSTALLER_ACCESS: True,
                        CONF_SSH_MANAGEMENT: True,
                    },
                    "ssh_requires_https",
                ),
            ):
                res = await flow.async_step_user({**saved, **extra})
                self.assertEqual(res["errors"], {CONF_SSH_MANAGEMENT: exp_err})

    async def test_reconfigure_can_clear_powersets_password(self) -> None:
        entry = MagicMock(
            data={
                CONF_WEB_ORIGIN: "http://cca.local",
                CONF_POWERSETS_PASSWORD: "old-powersets-password",
                CONF_SERIAL: "04C05B905400",
            }
        )
        flow = config_flow.TigoCcaConfigFlow()
        flow._get_reconfigure_entry = MagicMock(return_value=entry)
        with patch.object(
            CcaWebClient,
            "async_get_device_info",
            AsyncMock(return_value={"serial": "04C05B905400"}),
        ):
            for payload in ({**_BASE_INPUT, CONF_POWERSETS_PASSWORD: ""}, _BASE_INPUT):
                res = await flow.async_step_reconfigure(payload)
                self.assertEqual(
                    res["data_updates"][CONF_POWERSETS_PASSWORD],
                    "old-powersets-password",
                )
            form = await flow.async_step_reconfigure()
            cleared = await flow.async_step_reconfigure(
                form["data_schema"](
                    {**_BASE_INPUT, CONF_CLEAR_POWERSETS_PASSWORD: True}
                )
            )
        self.assertIsNone(cleared["data_updates"][CONF_POWERSETS_PASSWORD])

    async def test_reconfigure_preserves_ble_address_and_serial(self) -> None:
        flow = config_flow.TigoCcaConfigFlow()
        existing = MagicMock(
            data={
                CONF_WEB_ORIGIN: "http://192.168.1.50",
                CONF_ADDRESS: "04:C0:5B:80:78:F6",
                CONF_SERIAL: "04C05B8078F5",
                CONF_DIAG_INTERVAL: 3600,
                CONF_DISABLE_CLOUD: False,
                CONF_INSTALLER_ACCESS: False,
                CONF_SSH_MANAGEMENT: False,
            }
        )
        flow._get_reconfigure_entry = MagicMock(return_value=existing)
        with (
            patch.object(
                CcaWebClient,
                "async_get_device_info",
                AsyncMock(return_value={"serial": "04C05B8078F5"}),
            ),
            patch.object(CcaWebClient, "_command", AsyncMock()) as command,
        ):
            form = await flow.async_step_reconfigure()
            result = await flow.async_step_reconfigure(
                form["data_schema"]({CONF_WEB_ORIGIN: "http://cca.local"})
            )
        self.assertEqual(result["type"], "abort")
        data = result["data_updates"]
        self.assertEqual(
            (data[CONF_WEB_PASSWORD], data[CONF_ADDRESS], data[CONF_SERIAL]),
            (None, "04:C0:5B:80:78:F6", "04C05B8078F5"),
        )
        command.assert_not_awaited()

    async def test_cloud_upload_switch_and_config_flow_over_http(self) -> None:
        raw_calls: list[dict] = []
        next_code = 0

        async def _fake_http(path: str, params: dict) -> str:
            self.assertEqual(path, "/cgi-bin/mobile_api")
            raw_calls.append(dict(params))
            if params["cmd"] == "DEVICE_INFO":
                return json.dumps({"code": 0, "uts": 1000, "serial": "04C05B8078F5"})
            return json.dumps({"code": next_code, "msg": "status"})

        with patch(
            "custom_components.tigo_cca.web_report.CcaHttpTransport.get",
            AsyncMock(side_effect=_fake_http),
        ):
            client = CcaWebClient(MagicMock(), "http://cca.local")

            await client.async_set_cloud_upload(False)
            self.assertEqual(
                (raw_calls[-1]["cmd"], raw_calls[-1]["host"], DISABLED_CLOUD_HOST),
                ("SET_DCID_CONFIGS", "127.0.0.1", "127.0.0.1"),
            )

            next_code = 4  # DCID stopped after dcid.ini saved
            await client.async_set_cloud_upload(True)
            self.assertEqual(
                (raw_calls[-1]["cmd"], raw_calls[-1]["host"], DEFAULT_CLOUD_HOST),
                (
                    "SET_DCID_CONFIGS",
                    "datacenter.tigoenergy.com",
                    "datacenter.tigoenergy.com",
                ),
            )

            next_code = 3
            with self.assertRaises(TigoError):
                await client.async_set_cloud_upload(False)
            with self.assertRaises(TigoError):
                await client.async_set_datacenter_host("bad host; rm")

            next_code, hass = 0, MagicMock()
            entry = make_entry(
                **{
                    CONF_ADDRESS: "04:C0:5B:80:78:F6",
                    CONF_SERIAL: "04C05B8078F5",
                    CONF_DIAG_INTERVAL: 3600,
                    CONF_DISABLE_CLOUD: False,
                    CONF_INSTALLER_ACCESS: True,
                }
            )
            coord = make_coordinator(hass=hass, entry=entry)
            coord.client = client
            coord.async_update_listeners = MagicMock()

            cloud_ent = switch.TigoCcaSwitch(
                coord, find_desc(switch.CCA_SWITCHES, "cloud_upload")
            )
            self.assertTrue(cloud_ent.is_on)
            for action, exp_on, exp_host, exp_disable in (
                (cloud_ent.async_turn_off, False, "127.0.0.1", True),
                (cloud_ent.async_turn_on, True, "datacenter.tigoenergy.com", False),
            ):
                await action()
                self.assertEqual(
                    (cloud_ent.is_on, raw_calls[-1]["host"]), (exp_on, exp_host)
                )
                self.assertIs(
                    hass.config_entries.async_update_entry.call_args.kwargs["data"][
                        CONF_DISABLE_CLOUD
                    ],
                    exp_disable,
                )
                entry.data[CONF_DISABLE_CLOUD] = exp_disable

            flow = config_flow.TigoCcaConfigFlow()
            res_setup = await flow.async_step_user(
                {**_BASE_INPUT, CONF_DISABLE_CLOUD: True}
            )
            self.assertEqual(
                (
                    res_setup["type"],
                    res_setup["data"][CONF_DISABLE_CLOUD],
                    raw_calls[-1]["host"],
                ),
                ("create_entry", True, "127.0.0.1"),
            )

            entry.data[CONF_DISABLE_CLOUD] = True
            entry.runtime_data = coord
            flow._get_reconfigure_entry = MagicMock(return_value=entry)
            reconf_form = await flow.async_step_reconfigure()
            res_reconf = await flow.async_step_reconfigure(
                reconf_form["data_schema"]({**_BASE_INPUT, CONF_INSTALLER_ACCESS: True})
            )
            self.assertEqual(
                (
                    res_reconf["type"],
                    res_reconf["data_updates"][CONF_DISABLE_CLOUD],
                    raw_calls[-1]["host"],
                ),
                ("abort", False, "datacenter.tigoenergy.com"),
            )

    async def test_bluetooth_discovery_address_hint(self) -> None:
        addr = "04:C0:5B:80:78:F6"
        dummy_adv = types.SimpleNamespace(
            name="CCA", address=addr, device=MagicMock(address=addr)
        )

        dup_flow = config_flow.TigoCcaConfigFlow()
        dup_flow._async_current_entries = MagicMock(
            return_value=[
                MagicMock(unique_id="04C05B8078F5", data={CONF_ADDRESS: addr})
            ]
        )
        self.assertEqual(
            await dup_flow.async_step_bluetooth(dummy_adv),
            {"type": "abort", "reason": "already_configured"},
        )

        with patch.object(
            sys.modules["bleak_retry_connector"], "establish_connection", AsyncMock()
        ) as establish:
            flow = config_flow.TigoCcaConfigFlow()
            flow._abort_if_unique_id_configured = MagicMock()
            confirm_form = await flow.async_step_bluetooth(dummy_adv)
            self.assertEqual(
                (confirm_form["step_id"], flow.unique_id),
                ("bluetooth_confirm", "04C05B8078F6"),
            )
            flow._abort_if_unique_id_configured.assert_called_once_with(
                updates={CONF_ADDRESS: addr}
            )
            establish.assert_not_awaited()

            with (
                patch.object(
                    TigoCcaClient,
                    "async_get_device_info",
                    AsyncMock(return_value={"serial": "04C05B8078F5", "uts": 42}),
                ) as ble_dev,
                patch.object(
                    TigoCcaClient,
                    "async_get_network_info",
                    AsyncMock(
                        return_value={
                            "code": 0,
                            "ip": "192.168.1.50",
                            "dev": "eth0",
                            "mac": "04:C0:5B:80:78:F5",
                        }
                    ),
                ) as ble_net,
            ):
                establish.return_value = make_default_ble_mock()
                user_form = await flow.async_step_bluetooth_confirm({})
                ble_dev.assert_awaited_once()
                ble_net.assert_awaited_once()

            self.assertEqual(
                (user_form["step_id"], flow.unique_id), ("user", "04C05B8078F5")
            )
            validated = user_form["data_schema"](
                {k: v for k, v in _BASE_INPUT.items() if k != CONF_WEB_ORIGIN}
            )
            self.assertEqual(validated[CONF_WEB_ORIGIN], "http://192.168.1.50")

            with patch.object(
                CcaWebClient,
                "async_get_device_info",
                AsyncMock(return_value={"serial": "04C05B8078F5"}),
            ):
                result = await flow.async_step_user(validated)
            self.assertEqual(
                (result["type"], flow.unique_id), ("create_entry", "04C05B8078F5")
            )
            self.assertEqual(flow._abort_if_unique_id_configured.call_count, 3)

    async def test_bluetooth_discovery_matches_http_only_entry_plus_one_mac(
        self,
    ) -> None:
        adv = types.SimpleNamespace(
            name="SolarCCA", address="04:C0:5B:80:78:F6", device=object()
        )
        http_entry = MagicMock(
            unique_id="04C05B8078F5",
            data={CONF_SERIAL: "04C05B8078F5", CONF_ADDRESS: None},
        )
        bt_flow = config_flow.TigoCcaConfigFlow()
        bt_flow._async_current_entries = MagicMock(return_value=[http_entry])
        bt_flow._abort_if_unique_id_configured = MagicMock()
        await bt_flow.async_step_bluetooth(adv)
        self.assertEqual(bt_flow.unique_id, "04C05B8078F5")


class TestEntities(unittest.IsolatedAsyncioTestCase):
    """Test sensor, button, switch, and number platforms."""

    async def test_entity_setup_and_device_hierarchy(self) -> None:
        tap_mac, mod_mac = "04C05B300000C153", "04C05B4000000001"
        fake_coord = MagicMock(
            hub_id="04C05B8078F5",
            config_entry=MagicMock(entry_id="entry_abc"),
            state=CcaSystemData(
                serial="04C05B8078F5",
                taps={tap_mac: TapGatewayData(mac=tap_mac)},
                modules={
                    mod_mac: Ts4ModuleData(
                        mac=mod_mac,
                        label="A1",
                        gateway_mac=tap_mac,
                        vin=38.5,
                        traceroute="1201>00A1",
                    )
                },
            ),
        )
        fake_coord.register_new_taps_callback = lambda cb: (
            cb([tap_mac]) or (lambda: None)
        )
        fake_coord.register_new_modules_callback = lambda cb: (
            cb([mod_mac]) or (lambda: None)
        )
        added = await setup_entities(sensor, MagicMock(runtime_data=fake_coord))
        by_key = {e.entity_description.key: e for e in added}
        self.assertTrue(
            {
                "vin",
                "vout",
                "iin",
                "iout",
                "pin",
                "pout",
                "temp",
                "energy_kwh",
                "ts4_recovered_energy_kwh",
                "serial_number",
                "traceroute",
                "last_discovery_update",
                "last_web_report_update",
                "cellular_carrier",
                "cellular_signal",
            }
            <= by_key.keys()
        )
        self.assertNotIn("base_memory", by_key)
        self.assertEqual(
            (by_key["vin"].native_value, by_key["traceroute"].native_value),
            (38.5, "1201>00A1"),
        )
        for key in ("vin", "last_discovery_update"):
            self.assertFalse(
                by_key[key].entity_description.entity_registry_enabled_default
            )
        tap_ent = next(e for e in added if isinstance(e, sensor.TigoTapSensor))
        ts4_ent = next(e for e in added if isinstance(e, sensor.TigoTs4Sensor))
        self.assertEqual(
            (tap_ent.device_info.via_device_id, ts4_ent.device_info.via_device_id),
            ("dev_id_entry_abc_04C05B8078F5", f"dev_id_entry_abc_{tap_mac}"),
        )

    async def test_tap_and_ts4_cgi_parsers_and_device_version_metadata(self) -> None:
        tap_mac, ts4_mac, q = (
            "04C05B300000C153",
            "04C05B40009F248C",
            "?api=/cgi-bin/mobile_api",
        )
        tap_fw = " \rMgate Version G8.65\rMay  9 2025\r13:52:34\rGW-H158.4.3S0.12\r "
        pages = {
            f"/cgi-bin/meshnodes{q}": html_table(
                "Node MAC|Barcode|Label|Gateway MAC|Chan|NWID|ParN|Traceroute",
                f"{ts4_mac}|4-9F248CM|A1|{tap_mac}|18|0002|1201|A1 &lt;--(204)-- B1 &lt;--(210)-- 1201",
            ),
            f"/cgi-bin/meshsysconfig{q}": html_table(
                "Node MAC|Barcode|Label|Chan|MPPT|String",
                f"{ts4_mac}|4-9F248CM|A1|18|1|2",
            ),
            f"/cgi-bin/meshversioncache{q}": "<p>The table below is 3 days old!</p>"
            + html_table(
                "Node MAC|Version String|CAL String",
                f"{ts4_mac}|Mnode Version H9.0012 (41)|!ESO080V700W-H462.20.21",
            ),
            f"/cgi-bin/meshpermgatewayid{q}": html_table(
                "Gateway MAC|ID|Gateway Version String", f"{tap_mac}|1201|{tap_fw}"
            ),
            f"/cgi-bin/meshgatewaycfg{q}": html_table(
                "Gateway MAC|ShID|Active|Chan", f"{tap_mac}|1201|Verified|18"
            ),
            f"/cgi-bin/meshgatewaydisc{q}": html_table(
                "Gateway MAC|Discovery|Disc Type", f"{tap_mac}|Enabled|Traditional"
            ),
            f"/cgi-bin/meshpvoff{q}": html_table(
                "Gateway MAC|Chan|Desired|Actual", f"{tap_mac}|18|On|On"
            ),
            f"/cgi-bin/meshnodesmrt{q}": html_table(
                "Node MAC|Label|HwVout|AcLoss", f"{ts4_mac}|A1|52.50|Enabled"
            ),
            f"/cgi-bin/lmudui{q}": (
                '<html><body><INPUT TYPE="button" onClick="parent.location=\'/cgi-bin/lmudui?State=3\'">'
                '<img src="/images/green-on.gif" /></body></html>'
            ),
            f"/cgi-bin/powersets{q}": (
                "<html><body>Power Production Settings<form method='post'><table>"
                "<tr><td><strong>System set to enforce AcLoss ON</strong></td></tr>"
                + _radio("VOL", "0", "Leave this setting unchanged", True)
                + _radio(
                    "VOL",
                    "1",
                    'Set the Vout Limit at <input type="text" name="HWVOUT" value="52.50" />',
                )
                + _radio(
                    "ACL", "1", "AC Loss rapid shutdown feature will be enabled", True
                )
                + "</table></form></body></html>"
            ),
            f"/cgi-bin/meshdatapower{q}": html_table(
                "Node MAC|Since Measured|Latency|Vin|Vout|Iin|Pin|Pwm|Temp|RSSI",
                f"{ts4_mac}|5 sec|1 sec 250000 us|41.5|36.0|8.0|332.0|210|40.0|198",
            ),
        }

        entry, hass = (
            make_entry(entry_id="entry_meta", origin="http://192.168.1.50"),
            MagicMock(),
        )
        with patch.object(
            coordinator_mod, "async_get_device_registry", return_value=MagicMock()
        ):
            coord = coordinator_mod.TigoCoordinator(hass, entry)
            coord.client.async_fetch_device_info = AsyncMock()
            coord.client.async_fetch_discovery = AsyncMock()
            coord.state._active_taps = {tap_mac}
            coord.register_new_modules_callback(lambda _: None)
            coord.async_add_listener(
                lambda: None,
                tuple(
                    r
                    for r in Report
                    if r
                    not in {Report.NETWORK, Report.LED, Report.CELLULAR, Report.SSH}
                ),
            )
            coord.client.transport._request = AsyncMock(
                side_effect=lambda _m, path, **_kw: pages[path]
            )
            await coord._async_update_data()

        self.assertEqual(
            (
                coord.state.pv_off_active,
                coord.state.ac_loss_enabled,
                coord.state.hw_vout_limit,
            ),
            (False, True, 52.5),
        )

        entry.runtime_data = coord
        added = await setup_entities(sensor, entry, hass)
        tap_s = {
            e.entity_description.key: e
            for e in added
            if isinstance(e, sensor.TigoTapSensor)
        }
        ts4_s = {
            e.entity_description.key: e
            for e in added
            if isinstance(e, sensor.TigoTs4Sensor)
        }

        tap_info = tap_s["channel"].device_info
        self.assertEqual(
            (tap_info.name, tap_info.model, tap_info.sw_version),
            (
                "Tigo TAP 1201 (00C153)",
                "TAP (Mgate) - NXP JN5148",
                "Mgate Version G8.65 - May 9 2025 - 13:52:34 - GW-H158.4.3S0.12",
            ),
        )
        self.assertEqual(
            (
                tap_s["discovery_mode"].native_value,
                tap_s["channel"].native_value,
                tap_s["active_status"].native_value,
                tap_s["pv_off_state"].native_value,
            ),
            ("Traditional", 18, "Verified", "Inactive"),
        )
        ts4_info = ts4_s["vin"].device_info
        self.assertEqual(
            (ts4_info.name, ts4_info.sw_version, ts4_info.model),
            (
                "Tigo TS4 A1",
                "Mnode Version H9.0012 (41)",
                "TS4-O (Optimization) 80V 700W",
            ),
        )
        self.assertEqual(
            (
                ts4_s["ac_loss"].native_value,
                ts4_s["cal_string"].native_value,
                ts4_s["latency"].native_value,
                ts4_s["channel"].native_value,
                ts4_s["hops"].native_value,
                ts4_s["mppt"].native_value,
                ts4_s["string_id"].native_value,
                ts4_s["hw_vout_limit"].native_value,
            ),
            ("Enabled", "!ESO080V700W-H462.20.21", 1.25, 18, 2, "1", "2", 52.5),
        )

    async def test_restore_sensor_energy_persistence_and_rounding(self) -> None:
        tap = TapGatewayData(mac="04C05B300000C153", energy_kwh=0.25)
        module = Ts4ModuleData(mac="04C05B4000000001", label="A1", energy_kwh=0.5)
        rounded_mod = Ts4ModuleData(
            mac="04C05B4000ABCDEF", label="ABCDEF", energy_kwh=1.23456789
        )
        fake_coord = MagicMock(
            hub_id="04C05B8078F5",
            state=CcaSystemData(
                serial="04C05B8078F5",
                total_energy_kwh=200.0,
                taps={tap.mac: tap},
                modules={module.mac: module, rounded_mod.mac: rounded_mod},
            ),
        )
        ts4_desc = find_desc(sensor.TS4_SENSORS, "energy_kwh")
        for ent, restored, target, attr, expected in (
            (
                sensor.TigoCcaEnergySensor(
                    fake_coord, find_desc(sensor.CCA_SENSORS, "total_energy_kwh")
                ),
                145.6789,
                fake_coord.state,
                "total_energy_kwh",
                345.6789,
            ),
            (
                sensor.TigoTapEnergySensor(
                    fake_coord, tap.mac, find_desc(sensor.TAP_SENSORS, "energy_kwh")
                ),
                12.0,
                tap,
                "energy_kwh",
                12.25,
            ),
            (
                sensor.TigoTs4EnergySensor(fake_coord, module.mac, ts4_desc),
                40.0,
                module,
                "energy_kwh",
                40.5,
            ),
        ):
            ent.async_get_last_sensor_data = AsyncMock(
                return_value=MagicMock(native_value=restored)
            )
            await ent.async_added_to_hass()
            self.assertEqual(
                (getattr(target, attr), ent.native_value), (expected, expected)
            )
            await ent.async_added_to_hass()
            self.assertEqual(getattr(target, attr), expected)

        rounded_ent = sensor.TigoTs4EnergySensor(fake_coord, rounded_mod.mac, ts4_desc)
        self.assertEqual(rounded_ent.native_value, 1.2346)
        self.assertAlmostEqual(rounded_mod.energy_kwh, 1.23456789, places=8)

    async def test_http_installer_buttons(self) -> None:
        sent: list[tuple[str, dict]] = []
        client = CcaWebClient(MagicMock(), "http://cca.local")
        client._command = AsyncMock(
            side_effect=lambda cmd, **p: sent.append((cmd, p)) or {"code": 0}
        )
        for desc in button.CCA_BUTTONS:
            await desc.press_fn(client)
        self.assertEqual(
            sent,
            [
                ("REBOOT", {}),
                ("DEVICE_DATA_EXPORT", {}),
                ("DISCOVERY_INIT", {}),
                ("DEVICE_FIND_GW", {"gwt": "1"}),
                ("DEVICE_MODULES_ON", {}),
                ("SET_DCID_CONFIGS", {}),
                ("NETWORK_RUN_TEST", {"rts": "1"}),
            ],
        )

    async def test_button_press_invalidates_throttled_reports_and_refreshes(
        self,
    ) -> None:
        coord = make_coordinator()
        coord.async_request_refresh = AsyncMock()
        coord._last_poll[Report.DISCOVERY] = coord._last_poll[
            Report.GATEWAY_DISCOVERY
        ] = 1000.0
        coord.client.async_start_discovery = AsyncMock()
        await button.TigoCcaButton(
            coord, find_desc(button.CCA_BUTTONS, "start_discovery")
        ).async_press()
        self.assertNotIn(Report.DISCOVERY, coord._last_poll)
        self.assertNotIn(Report.GATEWAY_DISCOVERY, coord._last_poll)
        coord.async_request_refresh.assert_awaited_once()

        coord.async_request_refresh.reset_mock()
        coord.client.async_sync_cloud_now = AsyncMock()
        await button.TigoCcaButton(
            coord, find_desc(button.CCA_BUTTONS, "sync_cloud_now")
        ).async_press()
        coord.async_request_refresh.assert_awaited_once()

    async def test_pv_off_ac_loss_switches_and_hw_vout_limit_number(self) -> None:
        q = "?api=/cgi-bin/mobile_api"
        powersets_form = (
            "<html><body>Power Production Settings<form method='post'><table>"
            + _radio("PIV", "0", "Default", True)
            + "".join(
                _radio(
                    g,
                    "3" if g == "PIV" else "0",
                    "Leave this setting unchanged",
                    g != "PIV",
                )
                for g in ("PIV", "DIS", "BOV", "VOL")
            )
            + _radio(
                "VOL",
                "1",
                'Set the Vout Limit at <input type="text" name="HWVOUT" value="50.00" /> V DC',
            )
            + "<tr><td><strong>System set to enforce AcLoss OFF</strong></td></tr>"
            + "".join(
                _radio(
                    "ACL", v, f"AC Loss rapid shutdown feature will be {lbl}", v == "2"
                )
                for v, lbl in (
                    ("0", "system determined"),
                    ("1", "enabled"),
                    ("2", "disabled"),
                )
            )
            + '<tr><td><input type="password" name="PSWD" /><input type="submit" name="SUBMIT" value="Save Changes" /></td></tr>'
            + "</table></form></body></html>"
        )
        calls: list[tuple[str, str, dict]] = []
        reject_password = lmudui_readonly = False

        async def _fake_request(method: str, path: str, **kwargs):
            calls.append((method, path, kwargs))
            if path == f"/cgi-bin/lmudui{q}" and method == "GET":
                if lmudui_readonly:
                    return "<strong>Error: /mnt/ffs is read-only.</strong>"
                return (
                    '<img src="/images/red-blink-0.gif" />'
                    if (kwargs.get("params") or {}).get("State") == "3"
                    else '<img src="/images/green-on.gif" />'
                )
            if path == f"/cgi-bin/powersets{q}":
                if method == "GET":
                    return powersets_form
                if reject_password:
                    return (
                        '<p style="color: red;">Incorrect password! Not applying changes.</p>'
                        + powersets_form
                    )
                data = kwargs["data"]
                banner = (
                    "System set to enforce AcLoss ON"
                    if data.get("ACL") == "1"
                    else "System set to enforce AcLoss OFF"
                )
                return (
                    '<p style="color: green;">Your changes have been saved.</p>'
                    f'<strong>{banner}</strong><input type="text" name="HWVOUT" value="{data.get("HWVOUT", "50.00")}" />'
                )
            raise PowerReportError("not mocked")

        non_inst = make_entry(**{CONF_INSTALLER_ACCESS: False})
        non_inst.runtime_data = make_coordinator(entry=non_inst)
        for plat in (switch, number):
            self.assertEqual(await setup_entities(plat, non_inst), [])

        entry = make_entry(
            **{CONF_INSTALLER_ACCESS: True, CONF_POWERSETS_PASSWORD: "eng-password"}
        )
        coord = make_coordinator(entry=entry)
        coord.state.taps["04C05B300000C153"] = TapGatewayData(mac="04C05B300000C153")
        coord.client.transport._request = AsyncMock(side_effect=_fake_request)
        coord.async_update_listeners = MagicMock()
        entry.runtime_data = coord

        sw = {e.entity_description.key: e for e in await setup_entities(switch, entry)}
        nums = {
            e.entity_description.key: e for e in await setup_entities(number, entry)
        }
        self.assertEqual(
            (set(sw), set(nums)),
            ({"cloud_upload", "pv_off", "ac_loss", "ssh_access"}, {"hw_vout_limit"}),
        )

        coord.client.async_fetch_device_info = AsyncMock()
        for ent in (sw["pv_off"], sw["ac_loss"], nums["hw_vout_limit"]):
            await ent.async_added_to_hass()
        await coord._async_update_data()
        self.assertEqual(
            [(m, p) for m, p, _ in calls],
            [("GET", f"/cgi-bin/lmudui{q}"), ("GET", f"/cgi-bin/powersets{q}")],
        )
        self.assertEqual(
            (
                sw["pv_off"].is_on,
                sw["ac_loss"].is_on,
                nums["hw_vout_limit"].native_value,
            ),
            (False, False, 50.0),
        )

        for action, exp_on, exp_state in (
            (sw["pv_off"].async_turn_on, True, "Active"),
            (sw["pv_off"].async_turn_off, False, "Inactive"),
        ):
            await action()
            self.assertEqual(
                (sw["pv_off"].is_on, coord.state.taps["04C05B300000C153"].pv_off_state),
                (exp_on, exp_state),
            )

        lmudui_readonly = True
        with self.assertRaises(FakeHomeAssistantError):
            await sw["pv_off"].async_turn_on()
        lmudui_readonly = False

        await sw["ac_loss"].async_turn_on()
        self.assertIs(sw["ac_loss"].is_on, True)
        p = calls[-1][2]["data"]
        self.assertEqual(
            (p["PIV"], p["VOL"], p["ACL"], p["PSWD"], p["SUBMIT"]),
            ("3", "0", "1", "eng-password", "Save Changes"),
        )

        vout_num = nums["hw_vout_limit"]
        d = vout_num.entity_description
        self.assertEqual(
            (d.native_min_value, d.native_max_value, d.native_step), (2.0, 200.0, 0.05)
        )
        await vout_num.async_set_native_value(48.56)
        self.assertEqual(vout_num.native_value, 48.55)
        vp = calls[-1][2]["data"]
        self.assertEqual(
            (vp["VOL"], vp["HWVOUT"], vp["ACL"], vp["PSWD"]),
            ("1", "48.55", "2", "eng-password"),
        )

        reject_password = True
        with self.assertRaises(FakeHomeAssistantError) as ctx:
            await sw["ac_loss"].async_turn_off()
        self.assertIn(
            "Incorrect password",
            ctx.exception.kwargs["translation_placeholders"]["error"],
        )
        with self.assertRaises(FakeHomeAssistantError):
            await vout_num.async_set_native_value(250.0)

    async def test_ssh_switch_confirms_service_state(self) -> None:
        coord = make_coordinator(
            origin="https://cca.local",
            **{
                CONF_WEB_USERNAME: "operator",
                CONF_WEB_PASSWORD: "secret",
                CONF_INSTALLER_ACCESS: True,
            },
        )
        coord.async_update_listeners = MagicMock()
        entity = switch.TigoCcaSwitch(
            coord, find_desc(switch.CCA_SWITCHES, "ssh_access")
        )
        self.assertEqual(entity._attr_unique_id, "04C05B8078F5_ssh_access")
        t = coord.client.transport
        t._request = AsyncMock(return_value='{"enabled": true}')
        with self.assertRaises(FakeHomeAssistantError):
            await entity.async_turn_on()
        t._request.assert_not_awaited()

        coord.ssh_management = True
        await entity.async_turn_on()
        self.assertTrue(entity.is_on)
        t._request.assert_awaited_once_with(
            "PUT", "/management/ssh", json={"enabled": True}
        )
        with self.assertRaises(FakeHomeAssistantError) as err:
            await entity.async_turn_off()
        self.assertEqual(
            (err.exception.kwargs["translation_key"], entity.is_on),
            ("ssh_cannot_disable", True),
        )
        t._request.assert_awaited_once()

        coord.client.async_fetch_device_info = AsyncMock()
        await entity.async_added_to_hass()
        t._request = AsyncMock(return_value='{"enabled": false}')
        await coord._async_update_data()
        self.assertFalse(entity.is_on)
        t._request.assert_awaited_once_with("GET", "/management/ssh")

        t._request = AsyncMock(side_effect=PowerReportError("offline"))
        await coord._async_update_data()
        self.assertIsNone(entity.is_on)
