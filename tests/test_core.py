"""Tests for packaging, metadata, data models, repairs, and diagnostics."""

from __future__ import annotations

import ast
import json
import pathlib
import sys
import types
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from tests.ha_stubs import (
    FakeHomeAssistantError,
    find_desc,
    ha_const,
    install_ha_stubs,
    make_coordinator,
    make_entry,
)

install_ha_stubs()

import custom_components.tigo_cca as init_mod
from custom_components.tigo_cca import (
    async_remove_config_entry_device,
    binary_sensor,
    button,
    diagnostics,
    number,
    repairs,
    sensor,
    switch,
)
from custom_components.tigo_cca import coordinator as coordinator_mod
from custom_components.tigo_cca.api import (
    CcaWebClient,
    TigoCcaClient,
    TigoConnectionError,
    TigoError,
)
from custom_components.tigo_cca.const import (
    CONF_POWERSETS_PASSWORD,
    CONF_SERIAL,
    CONF_WEB_ORIGIN,
    CONF_WEB_PASSWORD,
    CONF_WEB_USERNAME,
    DOMAIN,
    UNIT_OHM,
)
from custom_components.tigo_cca.models import (
    CcaSystemData,
    TapGatewayData,
    Ts4ModuleData,
    age_to_utc_timestamp,
    detect_cca_model,
    parse_cal_string,
    parse_traceroute_hops,
)


class TestMetadataAndPackaging(unittest.TestCase):
    """Verify integration files, icons, translations, and static import rules."""

    def test_all_files_parse_cleanly(self) -> None:
        base = pathlib.Path("custom_components/tigo_cca")
        self.assertTrue(base.exists())
        self.assertFalse(pathlib.Path("custom_components/tigo_ts4").exists())
        self.assertFalse((base / "strings.json").exists())
        self.assertTrue(pathlib.Path("LICENSE").is_file())
        self.assertTrue(pathlib.Path(".github/workflows/validate.yaml").is_file())

        py_files, json_files = list(base.rglob("*.py")), list(base.rglob("*.json"))
        self.assertGreaterEqual(len(py_files), 10)
        self.assertEqual(len(json_files), 3)
        self.assertTrue((base / "py.typed").exists())
        for fname, dim in (("icon.png", (256, 256)), ("icon@2x.png", (512, 512))):
            raw = (base / "brand" / fname).read_bytes()
            self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertEqual(
                (int.from_bytes(raw[16:20], "big"), int.from_bytes(raw[20:24], "big")),
                dim,
            )
        for py_file in py_files:
            ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for jf in json_files:
            json.loads(jf.read_text(encoding="utf-8"))

        hacs = json.loads(pathlib.Path("hacs.json").read_text(encoding="utf-8"))
        self.assertEqual(
            (hacs["name"], hacs.get("content_in_root", False)), ("Tigo CCA", False)
        )

        manifest = json.loads((base / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(
            (
                manifest["domain"],
                manifest["name"],
                manifest["categories"],
                manifest["connectivity"],
                manifest["codeowners"],
                manifest["requirements"],
            ),
            (
                "tigo_cca",
                "Tigo CCA",
                ["energy.solar_batteries"],
                ["network", "bluetooth"],
                ["@Sopsy"],
                [],
            ),
        )
        self.assertNotIn("quality_scale", manifest)
        self.assertIn("issue_tracker", manifest)
        self.assertIn("bluetooth", manifest["after_dependencies"])
        self.assertNotIn("bluetooth", manifest.get("dependencies", []))
        bt = manifest["bluetooth"]
        self.assertEqual(len(bt), 3)
        self.assertTrue(all(m.get("connectable") is True for m in bt))
        self.assertTrue(
            any(
                m.get("manufacturer_id") == 17001
                and m.get("manufacturer_data_start") == [84, 105, 103, 111]
                for m in bt
            )
        )
        self.assertTrue(any(m.get("local_name") == "04C05B*" for m in bt))
        self.assertTrue(
            any(
                m.get("service_uuid") == "d3dadcba-e4fa-4016-ba33-8bcc671999a7"
                for m in bt
            )
        )

    def test_icons_translations_categories_and_enabled_defaults(self) -> None:
        base = pathlib.Path("custom_components/tigo_cca")
        icons = json.loads((base / "icons.json").read_text(encoding="utf-8"))["entity"]
        full_en = json.loads(
            (base / "translations/en.json").read_text(encoding="utf-8")
        )
        en_data = full_en["entity"]
        self.assertIn("http_unavailable", full_en["issues"])
        self.assertIn("diag_interval", full_en["selector"])

        self.assertEqual(
            (
                sensor.PARALLEL_UPDATES,
                binary_sensor.PARALLEL_UPDATES,
                button.PARALLEL_UPDATES,
                switch.PARALLEL_UPDATES,
                number.PARALLEL_UPDATES,
            ),
            (0, 0, 1, 1, 1),
        )
        for plat, descs in (
            ("sensor", sensor.CCA_SENSORS + sensor.TAP_SENSORS + sensor.TS4_SENSORS),
            ("binary_sensor", binary_sensor.CCA_BINARY_SENSORS),
            ("button", button.CCA_BUTTONS),
            ("switch", switch.CCA_SWITCHES),
            ("number", number.CCA_NUMBERS),
        ):
            keys = {d.translation_key for d in descs}
            self.assertEqual(set(icons[plat]), keys)
            self.assertEqual(set(en_data[plat]), keys)
            for d in descs:
                self.assertEqual(d.translation_key, d.key)
                self.assertIsNone(d.icon)
                entry = icons[plat][d.translation_key]
                self.assertTrue(entry["default"].startswith("mdi:"))
                if plat in {"binary_sensor", "switch"}:
                    self.assertTrue(entry["state"]["on"].startswith("mdi:"))
                    self.assertTrue(entry["state"]["off"].startswith("mdi:"))

        cca = {d.key: d for d in sensor.CCA_SENSORS}
        self.assertNotIn("ble_rssi", cca)
        for ts_key in ("last_discovery_update", "last_web_report_update"):
            d = cca[ts_key]
            self.assertEqual(
                (
                    d.device_class,
                    d.state_class,
                    d.native_unit_of_measurement,
                    d.entity_registry_enabled_default,
                ),
                (sensor.SensorDeviceClass.TIMESTAMP, None, None, False),
            )

        ts4 = {d.key: d for d in sensor.TS4_SENSORS}
        self.assertTrue(
            {"energy_kwh", "ts4_recovered_energy_kwh", "traceroute"} <= ts4.keys()
        )
        for diag_key in ("traceroute", "serial_number", "pin", "rssi", "impedance"):
            self.assertEqual(ts4[diag_key].entity_category, "diagnostic")
            self.assertFalse(ts4[diag_key].entity_registry_enabled_default)

        for descs, exp in (
            (sensor.CCA_SENSORS, {"total_pout", "total_energy_kwh"}),
            (sensor.TAP_SENSORS, {"connected_modules", "total_power"}),
            (sensor.TS4_SENSORS, {"energy_kwh", "pout"}),
        ):
            self.assertEqual(
                {d.key for d in descs if d.entity_registry_enabled_default}, exp
            )
        btn = {d.key: d for d in button.CCA_BUTTONS}
        self.assertEqual(
            (
                btn["reboot_cca"].entity_category,
                btn["test_gateways"].entity_category,
                btn["enable_data_logging"].entity_registry_enabled_default,
            ),
            ("config", "diagnostic", False),
        )

    def test_impedance_uses_unit_ohm_without_resistance_enum(self) -> None:
        self.assertFalse(hasattr(ha_const, "UnitOfElectricResistance"))
        imp = find_desc(sensor.TS4_SENSORS, "impedance")
        self.assertEqual((imp.native_unit_of_measurement, UNIT_OHM), ("Ω", "Ω"))

    def test_platforms_preloaded_and_no_function_level_imports(self) -> None:
        self.assertEqual(
            set(init_mod._PRELOADED_PLATFORMS),
            {binary_sensor, button, number, sensor, switch},
        )
        for py_file in pathlib.Path("custom_components/tigo_cca").rglob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for child in ast.walk(node):
                        self.assertNotIsInstance(child, (ast.Import, ast.ImportFrom))


class TestModels(unittest.TestCase):
    """Test hardware detection, timestamp stabilization, and derived sensor math."""

    def test_cca_vs_cca2_hardware_detection_and_timestamp_stabilization(self) -> None:
        for serial, exp in (
            ("04C05B8078F5", "Cloud Connect Advanced (CCA)"),
            ("04C05B9053F8", "Cloud Connect Advanced (CCA)"),
            ("04C05B9053F9", "Cloud Connect Advanced (CCA2)"),
        ):
            self.assertEqual(detect_cca_model(serial), exp)

        ref = datetime(2026, 12, 13, 12, 1, 0, 500_000, tzinfo=UTC)
        ts1 = age_to_utc_timestamp(10, now=ref)
        self.assertEqual(ts1, datetime(2026, 12, 13, 12, 0, 50, tzinfo=UTC))
        self.assertEqual(
            age_to_utc_timestamp(70, ts1, now=ref + timedelta(seconds=60.8)), ts1
        )
        self.assertEqual(
            age_to_utc_timestamp(10, ts1, now=ref + timedelta(seconds=60)),
            datetime(2026, 12, 13, 12, 1, 50, tzinfo=UTC),
        )
        self.assertIsNone(age_to_utc_timestamp(None, ts1, now=ref))
        self.assertIsNone(age_to_utc_timestamp(-1, ts1, now=ref))

    def test_derived_sensors_math_and_bypass_noise(self) -> None:
        self.assertIsNone(TapGatewayData(mac="04C05B300000C153").total_power)

        mod_partial = Ts4ModuleData(
            mac="04C05B4000000001",
            label="000001",
            vin=38.0,
            iin=8.0,
            pin=304.0,
            rssi=195,
        )
        self.assertEqual(
            (
                mod_partial.ts4_power_consumption,
                mod_partial.pout,
                mod_partial.iout,
                mod_partial.efficiency,
                mod_partial.impedance,
                mod_partial.recovered_power,
            ),
            (3.8, 300.2, None, 98.75, 4.75, None),
        )

        mod_est = Ts4ModuleData(
            mac="04C05B4000000007", label="A3", vin=40.0, vout=35.0, iin=10.0, pin=None
        )
        self.assertEqual(mod_est.efficiency, round((mod_est.pout / 400.0) * 100.0, 2))

        mod_buck = Ts4ModuleData(
            mac="04C05B4000000002",
            label="A1",
            vin=40.0,
            vout=32.0,
            iin=10.0,
            pin=400.0,
            pwm=200,
            temp=45.0,
            rssi=190,
        )
        self.assertEqual(
            (
                mod_buck.buck_ratio,
                mod_buck.ts4_power_consumption,
                mod_buck.pout,
                mod_buck.iout,
                mod_buck.recovered_power,
            ),
            (20.0, 6.55, 393.45, 12.3, 73.45),
        )

        mod_bypass = Ts4ModuleData(
            mac="04C05B4000000003",
            label="A2",
            gateway_mac="04C05B300000C153",
            vin=40.3,
            vout=40.0,
            iin=10.0,
            pin=403.0,
            pwm=255,
        )
        self.assertEqual(
            (mod_bypass.buck_ratio, mod_bypass.recovered_power), (0.0, 0.0)
        )

        mods = [
            Ts4ModuleData(
                mac=f"04C05B400000000{i}",
                label=lbl,
                gateway_mac=f"04C05B300000C15{gw}",
                mppt="1",
                string_id="shared",
                pin=pin,
            )
            for i, lbl, gw, pin in (
                (4, "E2", 3, 403.0),
                (5, "W1", 4, 150.0),
                (6, "W2", 4, 150.0),
                (8, "W3", 5, 100.0),
            )
        ]
        cca = CcaSystemData(serial="04C05B9053F9", modules={m.mac: m for m in mods})
        self.assertEqual((cca.array_mismatch_pct, cca.avg_rssi), (0.0, None))
        mods[0].rssi, mods[1].rssi = -60, -80
        cca.invalidate_aggregates()
        self.assertEqual((cca.avg_rssi, cca.min_rssi), (-70.0, -80))

    def test_cal_string_model_and_traceroute_hops_decoding(self) -> None:
        self.assertEqual(
            parse_cal_string("!ESO080V700W-H462.20.21"),
            ("TS4-O (Optimization)", 80, 700),
        )
        self.assertEqual(
            parse_cal_string("!ESF-080V15A700W"), ("TS4-F (Fire Safety)", 80, 700)
        )
        self.assertEqual(parse_cal_string(None), ("TS4", None, None))
        mod = Ts4ModuleData(
            mac="04C05B40009F248C", label="A1", cal_string="!ESO080V700W-H462.20.21"
        )
        self.assertEqual(mod.model, "TS4-O (Optimization) 80V 700W")

        for route, expected in (
            ("A1 <--(195)-- 1201", 1),
            ("A2 <--(180)-- A1 <--(195)-- 1201", 2),
            ("1201>00A1>00A2", 2),
            ("C1 [Parent-Unreported]", None),
            ("A3 <--(180)-- 0005 [NWID-Unknown]", None),
            (None, None),
        ):
            self.assertEqual(parse_traceroute_hops(route), expected)

    def test_tap_device_model_from_firmware(self) -> None:
        tap_mac = "04C05B300000C153"
        coord = MagicMock(
            hub_id="04C05B8078F5", config_entry=MagicMock(entry_id="entry_tap")
        )
        for version, model in (
            (None, "TAP (Mgate)"),
            ("Mgate Version G8.51", "TAP (Mgate) - NXP JN5148"),
            ("Mgate Version G8.53", "TAP (Mgate) - NXP JN5148"),
            ("Mgate Version G8.65 - GW-H158.4.3S0.12", "TAP (Mgate) - NXP JN5148"),
            (
                "Mgate Version H1.0007 - GW-H158.7.10",
                "TAP (Mgate) - Silicon Labs EFR32MG21",
            ),
            ("Mgate Version H1.00070", "TAP (Mgate)"),
            ("Mgate Version G8.66", "TAP (Mgate)"),
            ("Mgate Version H1.05", "TAP (Mgate)"),
            ("Mgate Version G8.66 - Silicon Air 2", "TAP (Mgate) - NXP JN5148"),
            ("Mgate Version H1.0008 - nxp jn5189", "TAP (Mgate) - NXP JN5189"),
            ("Mgate Version H1.0008 - JN51890", "TAP (Mgate)"),
        ):
            with self.subTest(version=version):
                info = coordinator_mod.build_tap_device_kwargs(
                    coord, tap_mac, TapGatewayData(mac=tap_mac, version=version)
                )
                self.assertEqual(info.model, model)


class TestRepairsAndDiagnostics(unittest.IsolatedAsyncioTestCase):
    """Test repair issue lifecycle, BLE recovery flow, and diagnostics redaction."""

    async def test_http_outage_repair_lifecycle(self) -> None:
        hass = MagicMock()
        hass.config.components = {"bluetooth"}
        coord = make_coordinator(hass=hass, entry_id="entry1", unique_id="04C05B8078F5")
        nearby = types.SimpleNamespace(
            name="04C05B8078F5", device=object(), address="04:C0:5B:80:78:F6"
        )
        bluetooth = sys.modules["homeassistant.components.bluetooth"]
        with (
            patch.object(
                bluetooth, "async_discovered_service_info", return_value=[nearby]
            ) as lookup,
            patch.object(coordinator_mod, "ir") as registry,
            patch.object(
                coord.client, "async_fetch_device_info", AsyncMock()
            ) as status,
            patch.object(TigoCcaClient, "async_ble_session") as session,
        ):
            status.side_effect = TigoConnectionError("connection refused")
            with self.assertRaises(FakeHomeAssistantError) as err_ctx:
                await coord._async_update_data()
            self.assertEqual(
                (
                    err_ctx.exception.kwargs["translation_domain"],
                    err_ctx.exception.kwargs["translation_key"],
                ),
                (DOMAIN, "update_failed"),
            )
            lookup.assert_called_once_with(hass, connectable=True)
            issue = registry.async_create_issue.call_args
            self.assertEqual(issue.args, (hass, DOMAIN, "http_unavailable_entry1"))
            self.assertTrue(issue.kwargs["is_fixable"])
            self.assertEqual(issue.kwargs["config_entry_id"], "entry1")

            nearby.name, nearby.address = "04C05B999999", "04:C0:5B:99:99:9A"
            with self.assertRaises(FakeHomeAssistantError):
                await coord._async_update_data()
            registry.async_delete_issue.assert_called_with(*issue.args)

            hass.config.components = set()
            lookup.reset_mock()
            with self.assertRaises(FakeHomeAssistantError):
                await coord._async_update_data()
            lookup.assert_not_called()

            status.side_effect = TigoError("unauthorized or malformed")
            with self.assertRaises(FakeHomeAssistantError):
                await coord._async_update_data()
            status.side_effect = None
            await coord._async_update_data()
            registry.async_create_issue.assert_called_once()
            session.assert_not_called()

    async def test_http_repair_requires_confirmation_and_rechecks_transports(
        self,
    ) -> None:
        serial, issue_id = "04C05B8078F5", "http_unavailable_entry1"
        hass = MagicMock()
        entry = hass.config_entries.async_get_entry.return_value
        entry.data = {CONF_WEB_ORIGIN: "http://cca.local", CONF_SERIAL: serial}
        entry.disabled_by = None
        flow = await repairs.async_create_fix_flow(
            hass, issue_id, {"entry_id": "entry1"}
        )
        flow.hass, flow.issue_id = hass, issue_id
        with (
            patch.object(
                CcaWebClient, "async_get_device_info", new_callable=AsyncMock
            ) as probe,
            patch.object(repairs, "find_repair_device") as lookup,
            patch.object(
                TigoCcaClient, "async_reboot_cca", new_callable=AsyncMock
            ) as reboot,
        ):
            self.assertEqual(
                (await flow.async_step_init({"issue_id": issue_id}))["step_id"],
                "confirm",
            )
            probe.assert_not_awaited()
            lookup.assert_not_called()

            self.assertEqual(
                (await flow.async_step_confirm({}))["description"], "http_recovered"
            )
            probe.side_effect = TigoError("authentication failed")
            self.assertEqual(
                (await flow.async_step_confirm({}))["description"],
                "check_configuration",
            )
            lookup.assert_not_called()

            probe.side_effect = TigoConnectionError("connection refused")
            lookup.return_value = None
            self.assertEqual(
                (await flow.async_step_confirm({}))["errors"],
                {"base": "ble_unavailable"},
            )
            reboot.assert_not_awaited()

            lookup.return_value = MagicMock()
            reboot.side_effect = TigoError("timeout")
            self.assertEqual(
                (await flow.async_step_confirm({}))["errors"], {"base": "reboot_failed"}
            )
            reboot.side_effect = None
            self.assertEqual(
                (await flow.async_step_confirm({}))["type"], "create_entry"
            )
            reboot.assert_awaited_with(serial)

    async def test_http_repair_recovery_deletes_issue_and_refreshes_coordinator(
        self,
    ) -> None:
        hass, entry = MagicMock(), make_entry(entry_id="entry_order")
        coord = make_coordinator(hass=hass, entry=entry)
        coord.async_request_refresh = AsyncMock()
        entry.runtime_data, entry.disabled_by = coord, None
        hass.config_entries.async_get_entry.return_value = entry
        issue_id = "http_unavailable_entry_order"
        flow = await repairs.async_create_fix_flow(
            hass, issue_id, {"entry_id": "entry_order"}
        )
        flow.hass, flow.issue_id = hass, issue_id
        with (
            patch.object(CcaWebClient, "async_get_device_info", AsyncMock()),
            patch.object(repairs, "ir") as repair_ir,
        ):
            res = await flow.async_step_confirm({})
        self.assertEqual(res["description"], "http_recovered")
        repair_ir.async_delete_issue.assert_called_once_with(hass, DOMAIN, issue_id)
        coord.async_request_refresh.assert_awaited_once()

    async def test_diagnostics_redaction_and_stale_device_removal(self) -> None:
        mod = Ts4ModuleData(
            mac="04C05B4000000001",
            label="A1",
            barcode="SERIAL-TS4-1",
            vin=40.0,
            vout=35.0,
            iin=10.0,
            pin=400.0,
        )
        unlabelled = Ts4ModuleData(
            mac="04C05B4000ABCDEF", label="ABCDEF", traceroute="ABCDEF <--(200)-- 1201"
        )
        state = CcaSystemData(
            serial="04C05B8078F5",
            last_web_report_update=datetime(2026, 12, 13, 12, 0, tzinfo=UTC),
            taps={"04C05B300000C153": TapGatewayData(mac="04C05B300000C153")},
            modules={mod.mac: mod, unlabelled.mac: unlabelled},
        )
        fake_entry = MagicMock(runtime_data=MagicMock(state=state))
        fake_entry.as_dict.return_value = {
            "entry_id": "123",
            "data": {
                CONF_WEB_ORIGIN: "http://192.168.1.50",
                CONF_WEB_USERNAME: "operator",
                CONF_WEB_PASSWORD: "WebSecretPassword",
                CONF_POWERSETS_PASSWORD: "PowerSetsSecretPassword",
            },
            "unique_id": "04C05B8078F5",
            "title": "Tigo CCA 04C05B8078F5",
        }

        entry_diag = await diagnostics.async_get_config_entry_diagnostics(
            MagicMock(), fake_entry
        )
        json.dumps(entry_diag)
        for key in (
            CONF_WEB_ORIGIN,
            CONF_WEB_USERNAME,
            CONF_WEB_PASSWORD,
            CONF_POWERSETS_PASSWORD,
        ):
            self.assertEqual(entry_diag["entry"]["data"][key], "**REDACTED**")
        self.assertEqual(
            (entry_diag["entry"]["unique_id"], entry_diag["entry"]["title"]),
            ("**REDACTED**", "**REDACTED**"),
        )
        self.assertEqual(
            entry_diag["state"]["last_web_report_update"], "2026-12-13T12:00:00+00:00"
        )
        self.assertIn("tap_1", entry_diag["state"]["taps"])
        self.assertNotIn(mod.mac, entry_diag["state"]["modules"])
        mod1 = entry_diag["state"]["modules"]["module_1"]
        self.assertNotIn("_cache_sig", mod1)
        self.assertEqual(
            (mod1["mac"], mod1["barcode"]), ("**REDACTED**", "**REDACTED**")
        )

        async def _dev_diag(mac: str) -> dict:
            return await diagnostics.async_get_device_diagnostics(
                MagicMock(), fake_entry, MagicMock(identifiers={(DOMAIN, mac)})
            )

        async def _can_remove(mac: str) -> bool:
            return await async_remove_config_entry_device(
                MagicMock(), fake_entry, MagicMock(identifiers={(DOMAIN, mac)})
            )

        dev_diag = await _dev_diag(mod.mac)
        self.assertEqual(dev_diag["device_type"], "ts4")
        self.assertNotIn("serial_number", dev_diag)
        self.assertEqual(
            (
                dev_diag["module"]["barcode"],
                dev_diag["module"]["parent_mac"],
                dev_diag["derived"]["recovered_power"],
            ),
            ("**REDACTED**", None, 44.05),
        )

        unlabelled_diag = await _dev_diag(unlabelled.mac)
        self.assertEqual(
            (
                unlabelled_diag["module"]["label"],
                unlabelled_diag["module"]["traceroute"],
            ),
            ("**REDACTED**", "**REDACTED** <--(200)-- 1201"),
        )

        self.assertFalse(await _can_remove(mod.mac))
        state._inventory_received = True
        state._active_modules = {"04C05B4000000002"}
        self.assertEqual(
            (
                await diagnostics.async_get_config_entry_diagnostics(
                    MagicMock(), fake_entry
                )
            )["state"]["modules"],
            {},
        )
        self.assertTrue(await _can_remove(mod.mac))
        self.assertTrue(await _can_remove("04C05B4000DEAD99"))
