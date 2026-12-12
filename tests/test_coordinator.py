"""Tests for TigoCoordinator polling, report scheduling, energy, and device lifecycle."""

from __future__ import annotations

import asyncio
import json
import types
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from tests.ha_stubs import (
    find_desc,
    html_table,
    install_ha_stubs,
    make_coordinator,
    make_entry,
    stub_coordinator_client,
)

install_ha_stubs()

from custom_components.tigo_cca import (
    _async_initial_refresh,
    async_remove_config_entry_device,
    async_setup_entry,
    async_unload_entry,
    sensor,
    switch,
)
from custom_components.tigo_cca import coordinator as coordinator_mod
from custom_components.tigo_cca.api import CcaWebClient
from custom_components.tigo_cca.const import (
    CONF_INSTALLER_ACCESS,
    CONF_SSH_MANAGEMENT,
    CONF_WEB_PASSWORD,
    CONF_WEB_USERNAME,
    DOMAIN,
    Report,
)
from custom_components.tigo_cca.models import (
    CcaSystemData,
    TapGatewayData,
    Ts4ModuleData,
)
from custom_components.tigo_cca.web_report import CcaHttpUnavailable, PowerReportError

_TAP1, _TAP2 = "04C05B300000C153", "04C05B300000C154"
_MOD1, _MOD2, _MOD3 = "04C05B4000000001", "04C05B4000000002", "04C05B4000000003"


def _node(
    label: str,
    gw: str = _TAP1,
    nwid: str | None = None,
    parn: str | None = None,
    trace: str | None = None,
    barcode: str | None = None,
) -> dict:
    row: dict = {"label": label, "gateway_mac": gw, "nwid": nwid, "parent_nwid": parn}
    if trace is not None:
        row["traceroute"] = trace
    if barcode is not None:
        row["barcode"] = barcode
    return row


class TestCoordinator(unittest.IsolatedAsyncioTestCase):
    """Test polling schedules, report isolation, energy integration, and device tracking."""

    async def test_keepalive_does_not_depend_on_entity_listeners(self) -> None:
        hass, entry = MagicMock(), make_entry()
        coord = coordinator_mod.TigoCoordinator(hass, entry)
        client = coord.client
        client.transport.get = AsyncMock(return_value='{"code": 0, "uts": 1}')
        client.transport._request = AsyncMock(return_value="")
        client.transport.power_report = AsyncMock(return_value={})
        await coord._async_update_data()
        client.transport.get.assert_awaited_once_with(
            "/cgi-bin/mobile_api", {"cmd": "DEVICE_INFO"}
        )
        client.transport._request.assert_not_awaited()
        client.transport.power_report.assert_not_awaited()
        self.assertLessEqual(coord.update_interval.total_seconds(), 3600)
        self.assertEqual(coord._poll_interval(Report.DISCOVERY), 3600)

        hass.config_entries.async_forward_entry_setups = AsyncMock()
        entry.async_create_background_task.side_effect = lambda _h, task, _n: (
            task.close()
        )
        with patch("custom_components.tigo_cca.TigoCoordinator") as cls:
            cls.return_value.async_config_entry_first_refresh = AsyncMock()
            cls.return_value.async_request_refresh = AsyncMock()
            await async_setup_entry(hass, entry)
            cls.return_value.async_add_listener.assert_called_once()
            entry.async_on_unload.assert_called_with(
                cls.return_value.async_add_listener.return_value
            )
            entry.async_create_background_task.assert_called_once()
            self.assertEqual(
                entry.async_create_background_task.call_args.args[2],
                "tigo_cca_initial_refresh",
            )

    async def test_unload_entry_clears_repair_issue(self) -> None:
        hass = MagicMock()
        hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
        entry = make_entry(entry_id="entry_order")
        with patch("custom_components.tigo_cca.ir") as unload_ir:
            self.assertTrue(await async_unload_entry(hass, entry))
            unload_ir.async_delete_issue.assert_called_once_with(
                hass, DOMAIN, "http_unavailable_entry_order"
            )

    async def test_initial_refresh_catches_immediate_and_delayed_child_reports(
        self,
    ) -> None:
        coord = make_coordinator(entry_id="entry_init")
        for report, delayed in (
            (Report.NODE_SETTINGS, False),
            (Report.GATEWAY_CONFIG, True),
        ):
            calls, pending = 0, []

            async def _refresh(
                rep: Report = report,
                is_delayed: bool = delayed,
                tasks: list[asyncio.Task[None]] = pending,
            ) -> None:
                nonlocal calls
                calls += 1
                if calls > 1:
                    coord._last_poll[rep] = 2000.0
                elif is_delayed:

                    async def _add_later() -> None:
                        await asyncio.sleep(0)
                        coord.async_add_listener(lambda: None, (rep,))

                    tasks.append(asyncio.create_task(_add_later()))
                else:
                    coord.async_add_listener(lambda: None, (rep,))

            coord.async_request_refresh = AsyncMock(side_effect=_refresh)
            await _async_initial_refresh(coord)
            if pending:
                await asyncio.gather(*pending)
            self.assertEqual(calls, 2)

    async def test_mesh_reports_fetch_concurrently(self) -> None:
        coord = make_coordinator()
        coord.register_new_modules_callback(lambda _: None)
        coord.async_add_listener(
            lambda: None,
            (
                Report.MODULE_VERSIONS,
                Report.GATEWAY_VERSIONS,
                Report.GATEWAY_CONFIG,
                Report.GATEWAY_DISCOVERY,
            ),
        )
        active = max_active = 0
        module_mac = "04C05B4000000001"

        async def fetch_report(name: str) -> dict:
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.02 if name == "mesh_nodes" else 0)
            active -= 1
            if name == "mesh_nodes":
                return {module_mac: _node("Panel", _TAP1, "00A1", "1201")}
            if name == "version_cache":
                return {module_mac: {"version": "1.2.3", "cal_string": "!ES123"}}
            return {}

        stub_coordinator_client(
            coord,
            **{
                name: (lambda n=name: fetch_report(n))
                for name in (
                    "mesh_nodes",
                    "mesh_sysconfig",
                    "version_cache",
                    "gateway_versions",
                    "gateway_cfg",
                    "gateway_disc",
                )
            },
        )
        await coord._async_update_data()
        self.assertEqual(max_active, 6)
        self.assertEqual(
            (
                coord.state.modules[module_mac].version,
                coord.state.modules[module_mac].cal_string,
            ),
            ("1.2.3", "!ES123"),
        )

    async def test_unavailable_inventory_retries_on_next_coordinator_poll(self) -> None:
        coord = make_coordinator()
        coord.register_new_modules_callback(lambda _: None)
        stub_coordinator_client(
            coord, mesh_nodes=AsyncMock(side_effect=CcaHttpUnavailable("offline"))
        )
        await coord._async_update_data()
        self.assertNotIn(Report.INVENTORY, coord._last_poll)
        await coord._async_update_data()
        self.assertEqual(coord.client.transport.mesh_nodes.await_count, 2)

    def test_empty_power_table_is_available_zero_output(self) -> None:
        coord = make_coordinator()
        coord._apply_report({}, 100)
        entity = sensor.TigoCcaSensor(
            coord, find_desc(sensor.CCA_SENSORS, "total_pout")
        )
        self.assertTrue(coord.state.power_available)
        self.assertEqual(entity.native_value, 0.0)
        coord._apply_report({}, 110, available=False)
        self.assertIsNone(entity.native_value)

    async def test_only_loaded_entities_request_shared_power_report(self) -> None:
        coord = make_coordinator()
        transport = coord.client.transport
        transport.get = AsyncMock(return_value='{"code": 0, "uts": 1}')
        transport.power_report = AsyncMock(
            return_value={"04C05B4000000001": {"pin": 200, "age": 1}}
        )
        sensors = {
            d.key: (
                sensor.TigoCcaEnergySensor if d.energy_attr else sensor.TigoCcaSensor
            )(coord, d)
            for d in sensor.CCA_SENSORS
        }
        power, energy = sensors["total_pin"], sensors["total_energy_kwh"]
        await power.async_added_to_hass()
        await energy.async_added_to_hass()
        clock = types.SimpleNamespace(monotonic=lambda: now)
        with patch.object(coordinator_mod, "time", clock):
            now = 1000
            await coord._async_update_data()
            transport.power_report.assert_awaited_once()
            self.assertEqual(power.native_value, 200)

            power.remove_listener()
            now += 60
            await coord._async_update_data()
            self.assertEqual(transport.power_report.await_count, 2)
            last_energy = energy.native_value
            self.assertGreater(last_energy, 0)

            energy.remove_listener()
            now += 60
            await coord._async_update_data()
            self.assertEqual(transport.power_report.await_count, 2)
            self.assertIsNone(power.native_value)
            self.assertFalse(coord._module_energy_samples)

            await energy.async_added_to_hass()
            now += 60
            await coord._async_update_data()
            self.assertEqual(transport.power_report.await_count, 3)
            self.assertEqual(energy.native_value, last_energy)

    async def test_inventory_discovers_devices_without_enabled_entities(self) -> None:
        coord = make_coordinator()
        t = coord.client.transport
        tap, module = "04C05B300000C153", "04C05B4000000001"
        t.get = AsyncMock(return_value='{"code": 0, "uts": 1}')
        t.mesh_nodes = AsyncMock(return_value={module: {"gateway_mac": tap}})
        t.mesh_sysconfig = AsyncMock(return_value={})
        t.version_cache = AsyncMock(return_value={})
        t.gateway_cfg, t.gateway_disc, t.gateway_versions, t._request = (
            AsyncMock(),
            AsyncMock(),
            AsyncMock(),
            AsyncMock(),
        )
        discovered = MagicMock()
        coord.register_new_modules_callback(discovered)

        await coord._async_update_data()
        discovered.assert_called_once_with([module])
        self.assertEqual(coord.state.taps[tap].connected_modules, 1)
        t.version_cache.assert_awaited_once()
        for unused in (t.gateway_cfg, t.gateway_disc, t.gateway_versions, t._request):
            unused.assert_not_awaited()

        t.get.reset_mock()
        await coord._async_update_data()
        t.get.assert_awaited_once_with("/cgi-bin/mobile_api", {"cmd": "DEVICE_INFO"})
        t.mesh_nodes.assert_awaited_once()

    async def test_diagnostics_start_on_demand_at_independent_intervals(self) -> None:
        coord = make_coordinator()
        coord.client.async_get_device_info = AsyncMock(
            return_value={
                "status": [{"id": 9, "status": 1, "name": "Cellular detected"}]
            }
        )
        coord.client._command = AsyncMock(return_value={"code": 0})
        sensors = {d.key: sensor.TigoCcaSensor(coord, d) for d in sensor.CCA_SENSORS}

        await sensors["led_status"].async_added_to_hass()
        await coord._async_update_data()
        coord.client._command.assert_awaited_once_with("GET_LED_STATUS")

        coord.client._command.reset_mock()
        ip_sensor = sensors["ip_address"]
        await ip_sensor.async_added_to_hass()
        await coord._async_update_data()
        coord.client._command.assert_awaited_once_with("NETWORK_INFO")

        coord.client._command.reset_mock()
        ip_sensor.remove_listener()
        await coord._async_update_data()
        coord.client._command.assert_not_awaited()

        await ip_sensor.async_added_to_hass()
        await coord._async_update_data()
        coord.client._command.assert_awaited_once_with("NETWORK_INFO")

    async def test_shutdown_fallbacks_are_read_only_for_requested_states(self) -> None:
        coord = make_coordinator()
        mac = "04C05B4000000001"
        coord.state.modules[mac] = Ts4ModuleData(mac=mac, label="A1")
        t = coord.client.transport
        t.powersets = AsyncMock(
            return_value=types.SimpleNamespace(
                ac_loss_enabled=False, hw_vout_limit=None
            )
        )
        t.node_smrt = AsyncMock(return_value={mac: {"hw_vout_limit": 52.5}})
        t.pv_off_state = AsyncMock(side_effect=PowerReportError("unavailable"))
        t.pv_off_table = AsyncMock(return_value=(False, {}))

        await coord._async_refresh_shutdown_reports({Report.AC_LOSS})
        self.assertIs(coord.state.ac_loss_enabled, False)
        for skipped in (t.node_smrt, t.pv_off_state, t.pv_off_table):
            skipped.assert_not_awaited()

        await coord._async_refresh_shutdown_reports({Report.PV_OFF, Report.VOUT_LIMIT})
        self.assertIs(coord.state.pv_off_active, False)
        self.assertEqual(coord.state.hw_vout_limit, 52.5)
        t.node_smrt.assert_awaited_once()
        t.pv_off_table.assert_awaited_once()

    def test_web_report_failure_resets_energy_baseline(self) -> None:
        coord = make_coordinator(unique_id="04C05B905400", origin="http://192.168.1.50")
        module = Ts4ModuleData(mac="04C05B4000000001", label="A1", pin=200.0)
        coord.state.modules[module.mac] = module
        coord.state.last_discovery_update = 0

        coord._apply_report({module.mac: {"pin": 200, "age": 1}}, 100)
        coord._apply_report({}, 160)
        self.assertEqual(coord.state.total_energy_kwh, 0.0)
        self.assertNotIn(module.mac, coord._module_energy_samples)
        self.assertIsNone(module.pin)

    async def test_live_report_updates_ts4_without_ble_or_new_discovery(self) -> None:
        mac = "04C05B4000000001"
        coord = make_coordinator(unique_id="04C05B905400", origin="http://192.168.1.50")
        disc_ts = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
        coord.state.last_discovery_update = disc_ts
        coord.client.async_fetch_device_info = AsyncMock()
        coord.async_add_listener(lambda: None, (Report.POWER,))
        samples = [
            {mac: {"vin": 41.0, "vout": 34.0, "iin": 8.0, "pin": 328.0}},
            {mac: {"vin": 42.5, "vout": 35.0, "iin": 8.5, "pin": 361.25}},
        ]
        with patch.object(
            coord.client.transport, "power_report", AsyncMock(side_effect=samples)
        ) as fetch_report:
            await coord._async_update_data()
            self.assertEqual(coord.state.modules[mac].vin, 41.0)
            self.assertEqual(coord.state.last_discovery_update, disc_ts)
            await coord._async_update_data()

        mod = coord.state.modules[mac]
        self.assertEqual(
            (mod.vin, mod.vout, mod.iin, mod.pin), (42.5, 35.0, 8.5, 361.25)
        )
        self.assertEqual(coord.state.last_discovery_update, disc_ts)
        self.assertIsInstance(coord.client, CcaWebClient)
        self.assertEqual(fetch_report.await_count, 2)
        coord.client.async_fetch_device_info.assert_awaited_with(coord.state)

    async def test_discovery_snapshot_age_and_telemetry_refresh(self) -> None:
        mac = "04C05B4000000001"
        module = {"mac": mac, "V": "38.5", "I": "8.0", "P": "308.0"}
        responses = [
            {"code": 0, "last_update": 10, "modules": [module]},
            {"code": 0, "last_update": 70, "modules": [module]},
            {"code": 0, "state": 1, "last_update": 0},
            {"code": 2},
            {
                "code": 0,
                "last_update": 0,
                "modules": [{**module, "V": 30.0, "P": 240.0}],
            },
            {"code": 0, "last_update": 0, "modules": []},
        ]
        state = CcaSystemData(serial="04C05B905400")
        panel = Ts4ModuleData(mac=mac, label="A1", vin=41.0, pin=320.0)
        state.modules[mac] = panel
        client = CcaWebClient(MagicMock(), "http://cca.local")
        client.async_get_device_info = AsyncMock(return_value={})
        client._command = AsyncMock(side_effect=responses)
        base_now = datetime(2026, 12, 13, 12, 1, 0, tzinfo=UTC)
        expected = [base_now - timedelta(seconds=10)] * 4 + [
            base_now + timedelta(seconds=240),
            base_now + timedelta(seconds=300),
        ]
        for idx, expected_ts in enumerate(expected):
            with patch(
                "custom_components.tigo_cca.models.datetime", wraps=datetime
            ) as mock_dt:
                mock_dt.now.return_value = base_now + timedelta(seconds=60 * idx)
                await client.async_fetch_discovery(state)
            self.assertEqual(state.last_discovery_update, expected_ts)
            self.assertIs(state.modules[mac], panel)
            self.assertEqual((panel.vin, panel.pin), (41.0, 320.0))

    def test_energy_does_not_integrate_stale_snapshots(self) -> None:
        coord = make_coordinator(unique_id="04C05B905400")
        panel = Ts4ModuleData(mac="04C05B4000000001", label="A1", pin=200.0)
        coord.state.modules[panel.mac] = panel

        def apply(now: float, age: float | None) -> None:
            coord._apply_report({panel.mac: {"pin": 200, "age": age}}, now)

        apply(0, 0)
        apply(60, 0)
        energy = panel.pout / 60000
        self.assertAlmostEqual(coord.state.total_energy_kwh, energy)
        apply(300, 300)
        self.assertIsNone(panel.pin)
        apply(360, None)
        apply(420, 0)
        self.assertAlmostEqual(coord.state.total_energy_kwh, energy)
        apply(480, 0)
        self.assertAlmostEqual(coord.state.total_energy_kwh, 2 * energy)

    def test_module_and_tap_energy_preserve_attribution_across_gateway_move(
        self,
    ) -> None:
        coord = make_coordinator(entry_id="entry-energy")
        tap_a = TapGatewayData(mac="04C05B300000C153")
        tap_b = TapGatewayData(mac="04C05B300000C154")
        coord.state.taps = {tap_a.mac: tap_a, tap_b.mac: tap_b}
        panel_a = Ts4ModuleData(
            mac="04C05B4000000001", label="A1", gateway_mac=tap_a.mac
        )
        panel_b = Ts4ModuleData(
            mac="04C05B4000000002", label="A2", gateway_mac=tap_b.mac
        )
        coord.state.modules = {panel_a.mac: panel_a, panel_b.mac: panel_b}
        reading = {"vin": 40, "vout": 35, "iin": 10, "pin": 400, "age": 0}
        sample = {panel_a.mac: reading, panel_b.mac: reading}

        coord._apply_report(sample, 0)
        coord._apply_report(sample, 60)
        one = panel_a.pout * 60 / 3_600_000
        for val in (panel_a.energy_kwh, tap_a.energy_kwh, tap_b.energy_kwh):
            self.assertAlmostEqual(val, one, places=9)
        self.assertAlmostEqual(tap_a.recovered_power, panel_a.recovered_power, places=0)
        self.assertAlmostEqual(tap_a.recovered_energy_kwh, panel_a.recovered_energy_kwh)

        coord._apply_mesh_nodes(
            {
                panel_a.mac: _node(
                    "B1", tap_b.mac, "00A1", "1201", "1201>00A1", "SERIAL-A1"
                ),
                panel_b.mac: _node("A2", tap_b.mac, "00A2", "1201", "1201>00A2"),
            }
        )
        self.assertIs(coord.state.modules[panel_a.mac], panel_a)
        self.assertEqual(
            (panel_a.gateway_mac, panel_a.label, panel_a.barcode, panel_a.parent_mac),
            (tap_b.mac, "B1", "SERIAL-A1", tap_b.mac),
        )
        coord._apply_report(sample, 120)
        self.assertAlmostEqual(panel_a.energy_kwh, 2 * one, places=9)
        self.assertAlmostEqual(tap_a.energy_kwh, one, places=9)
        self.assertAlmostEqual(tap_b.energy_kwh, 2 * one, places=9)

        coord._apply_report(sample, 180)
        self.assertAlmostEqual(tap_a.energy_kwh, one, places=9)
        self.assertAlmostEqual(tap_b.energy_kwh, 4 * one, places=9)
        coord._apply_report(
            {panel_a.mac: {"pin": 400, "age": 300}, panel_b.mac: reading}, 240
        )
        coord._apply_report(sample, 300)
        self.assertAlmostEqual(panel_a.energy_kwh, 3 * one, places=9)
        self.assertAlmostEqual(tap_a.energy_kwh, one, places=9)

    def test_nodes_metadata_updates_identity_and_scoped_parent(self) -> None:
        coord = make_coordinator(entry_id="entry-mesh")
        registry = MagicMock()
        node_1 = _node("A1", _TAP1, "00A1", "1201", "1201>00A1", "SERIAL-A1")
        node_2 = _node("A2", _TAP1, "00A2", "00A1", "1201>00A1>00A2", "SERIAL-A2")
        node_3 = _node("B1", _TAP2, "00A1", "1202", "1202>00A1", "SERIAL-B1")
        with patch(
            "custom_components.tigo_cca.coordinator.async_get_device_registry",
            return_value=registry,
        ):
            coord._apply_mesh_nodes({_MOD1: node_1, _MOD2: node_2, _MOD3: node_3})
            coord._async_update_module_devices()

            parent, child, other = (
                coord.state.modules[m] for m in (_MOD1, _MOD2, _MOD3)
            )
            self.assertEqual(
                (parent.parent_mac, child.parent_mac, other.parent_mac),
                (_TAP1, parent.mac, _TAP2),
            )

            entity = sensor.TigoTs4Sensor(
                coord, child.mac, find_desc(sensor.TS4_SENSORS, "vin")
            )
            info = entity.device_info
            self.assertEqual(entity._attr_unique_id, f"ts4_{child.mac}_vin")
            self.assertEqual(
                (info.identifiers, info.via_device_id, info.serial_number),
                ({(DOMAIN, child.mac)}, f"dev_id_entry-mesh_{parent.mac}", "SERIAL-A2"),
            )
            self.assertEqual(registry.async_get_or_create.call_count, 3)
            self.assertNotIn(
                "name_by_user", registry.async_get_or_create.call_args.kwargs
            )

            # Unchanged hourly Nodes poll skips redundant registry writes
            coord._apply_mesh_nodes({_MOD2: node_2, _MOD1: node_1})
            coord._async_update_module_devices()
            self.assertEqual(registry.async_get_or_create.call_count, 3)

            # Unreported ParN on sleeping nodes falls back to the serving TAP gateway
            coord._apply_mesh_nodes(
                {
                    _MOD2: {
                        **node_2,
                        "nwid": None,
                        "parent_nwid": None,
                        "traceroute": "A2 [Parent-Unreported]",
                    }
                }
            )
            coord._async_update_module_devices()
            self.assertEqual(child.parent_mac, _TAP1)
            self.assertEqual(registry.async_get_or_create.call_count, 4)

    async def test_nodes_refresh_is_hourly_and_does_not_block_power(self) -> None:
        coord = make_coordinator()
        stub_coordinator_client(
            coord,
            diagnostics=False,
            mesh_nodes=AsyncMock(
                side_effect=[PowerReportError("nodes offline"), {}, {}]
            ),
            power_report={},
        )
        coord.client._command = AsyncMock(return_value={})
        t = coord.client.transport
        coord.register_new_modules_callback(lambda _: None)
        coord.async_add_listener(lambda: None, (Report.POWER, Report.MODULE_VERSIONS))
        coord.async_add_listener(lambda: None, (Report.LED,))

        clock = types.SimpleNamespace(
            monotonic=MagicMock(side_effect=[1000, 1000, 1060, 1060, 4600, 4600])
        )
        with patch.object(coordinator_mod, "time", clock):
            for _ in range(3):
                await coord._async_update_data()

        self.assertEqual(
            (
                t.mesh_nodes.await_count,
                t.version_cache.await_count,
                coord.client.async_fetch_discovery.await_count,
                coord.client._command.await_count,
                t.power_report.await_count,
            ),
            (2, 2, 2, 2, 3),
        )
        coord.client._command.assert_awaited_with("GET_LED_STATUS")

    def test_dawn_wakeup_and_decommissioned_entity_availability(self) -> None:
        coord = make_coordinator()
        tap_live, tap_dead = _TAP1, "04C05B300000DEAD"
        m_east, m_west, m_waking, m_removed = _MOD1, _MOD2, _MOD3, "04C05B4000000099"
        coord.state.taps[tap_dead] = TapGatewayData(
            mac=tap_dead, connected_modules=4, total_power=500.0
        )
        coord.state.modules[m_removed] = Ts4ModuleData(
            mac=m_removed, label="OLD", gateway_mac=tap_dead, vin=39.0, pin=300.0
        )

        coord.state._discovery_taps = set()
        coord.state._taps_snapshot_received = True
        coord.state.recompute_active_taps()
        coord._apply_mesh_sysconfig(
            {
                m_east: {"label": "E1", "mppt": "1", "string_id": "1"},
                m_west: {"label": "W1", "mppt": "1", "string_id": "1"},
            }
        )
        coord._apply_mesh_nodes({m_east: {"label": "E1", "gateway_mac": tap_live}})
        coord.state.modules[m_west].gateway_mac = tap_live

        coord._apply_gateway_versions(
            {
                tap_live: {"short_id": "1201", "version": "Mgate Version G8.65"},
                tap_dead: {"short_id": "9999", "version": "Mgate Version G8.51"},
            }
        )
        self.assertTrue(coord.state.is_tap_active(tap_live))
        self.assertFalse(coord.state.is_tap_active(tap_dead))
        self.assertIsNone(coord.state.taps[tap_dead].short_id)

        def _pwr(vin: float, iin: float, pin: float, age: int) -> dict:
            return {"vin": vin, "vout": 35.0, "iin": iin, "pin": pin, "age": age}

        coord._apply_report(
            {
                m_east: _pwr(40.0, 5.0, 200.0, 5),
                m_west: _pwr(39.0, 4.0, 156.0, 4),
                m_waking: _pwr(38.0, 3.0, 114.0, 3),
                m_removed: dict.fromkeys(("vin", "vout", "iin", "pin", "age")),
            },
            now=100.0,
        )
        self.assertTrue(
            all(coord.state.is_module_active(m) for m in (m_east, m_west, m_waking))
        )
        self.assertFalse(coord.state.is_module_active(m_removed))
        self.assertEqual(
            (coord.state.modules[m_west].pin, coord.state.modules[m_waking].pin),
            (156.0, 114.0),
        )
        self.assertEqual(
            (coord.state.modules[m_removed].pin, coord.state.modules[m_removed].vin),
            (None, None),
        )

        pout_desc = find_desc(sensor.TS4_SENSORS, "pout")
        tap_power_desc = find_desc(sensor.TAP_SENSORS, "total_power")
        self.assertTrue(sensor.TigoTs4Sensor(coord, m_west, pout_desc).available)
        self.assertFalse(sensor.TigoTs4Sensor(coord, m_removed, pout_desc).available)
        self.assertTrue(sensor.TigoTapSensor(coord, tap_live, tap_power_desc).available)
        self.assertFalse(
            sensor.TigoTapSensor(coord, tap_dead, tap_power_desc).available
        )

        coord._apply_report({}, now=200.0, available=True)
        self.assertEqual(
            (
                coord.state.taps[tap_live].total_power,
                coord.state.taps[tap_live].recovered_power,
            ),
            (0.0, 0.0),
        )
        coord._apply_report({}, now=260.0, available=False)
        self.assertEqual(
            (
                coord.state.taps[tap_live].total_power,
                coord.state.taps[tap_live].recovered_power,
                coord.state.modules[m_east].string_performance_ratio,
            ),
            (None, None, None),
        )

    async def test_energy_restore_interleaved_with_poll_and_jitter_deadband(
        self,
    ) -> None:
        coord = make_coordinator()
        coord.client.async_fetch_device_info = AsyncMock()
        mac = "04C05B4000000001"
        coord.state.modules[mac] = Ts4ModuleData(mac=mac, label="A1")

        sample = {
            mac: {"vin": 40.0, "vout": 35.0, "iin": 10.0, "pin": None, "age": 10.0}
        }
        coord._apply_report(sample, now=110.0)
        self.assertEqual(coord.state.total_pin, 400.0)
        self.assertLessEqual(coord.state.total_pout, coord.state.total_pin)

        # <2s integer-rounding drift adds 0 energy and keeps original baseline
        coord._apply_report({mac: {**sample[mac], "age": 69.2}}, now=170.0)
        self.assertEqual(coord.state.modules[mac].energy_kwh, 0.0)

        coord._apply_report(sample, now=170.0)
        expected_kwh = coord.state.modules[mac].pout * 60.0 / 3_600_000
        self.assertAlmostEqual(
            coord.state.modules[mac].energy_kwh, expected_kwh, places=9
        )

        ent = sensor.TigoTs4EnergySensor(
            coord, mac, find_desc(sensor.TS4_SENSORS, "energy_kwh")
        )

        async def _slow_last_data():
            await coord._async_update_data()
            return MagicMock(native_value=10.0)

        ent.async_get_last_sensor_data = _slow_last_data
        await ent.async_added_to_hass()
        self.assertAlmostEqual(
            coord.state.modules[mac].energy_kwh, 10.0 + expected_kwh, places=9
        )

    async def test_parent_first_ordering_and_partial_failure_isolation(self) -> None:
        child_mac, parent_mac = _MOD1, "04C05B4000000009"
        coord = make_coordinator(
            entry=make_entry(
                entry_id="entry_order",
                origin="https://cca.local",
                **{
                    CONF_WEB_USERNAME: "op",
                    CONF_WEB_PASSWORD: "pw",
                    CONF_INSTALLER_ACCESS: True,
                    CONF_SSH_MANAGEMENT: True,
                },
            )
        )
        stub_coordinator_client(
            coord,
            mesh_nodes={
                child_mac: _node("Child", _TAP1, "0002", "0009"),
                parent_mac: _node("Parent", _TAP1, "0009", "1201"),
            },
            ssh_state=AsyncMock(side_effect=CcaHttpUnavailable("ssh endpoint down")),
        )
        await switch.TigoCcaSwitch(
            coord, find_desc(switch.CCA_SWITCHES, "ssh_access")
        ).async_added_to_hass()

        added_order: list[list[str]] = []
        coord.register_new_taps_callback(lambda _: None)
        coord.register_new_modules_callback(added_order.append)
        await coord._async_update_data()

        self.assertEqual(added_order, [[parent_mac, child_mac]])
        for succeeded in (
            Report.INVENTORY,
            Report.MODULE_VERSIONS,
            Report.GATEWAY_VERSIONS,
        ):
            self.assertIn(succeeded, coord._last_poll)
        self.assertNotIn(Report.SSH, coord._last_poll)

    async def test_forget_device_reregisters_on_wakeup(self) -> None:
        entry = make_entry(entry_id="entry_forget")
        coord = make_coordinator(entry=entry)
        entry.runtime_data = coord
        mod_mac = "04C05B4000000001"
        coord._apply_mesh_nodes({mod_mac: {"label": "A1"}})
        added_batches: list[list[str]] = []
        coord.register_new_modules_callback(added_batches.append)
        self.assertEqual(added_batches, [])
        coord._known["modules"].add(mod_mac)
        coord.state._live_node_modules = set()
        coord.state.recompute_active_modules()
        self.assertTrue(
            await async_remove_config_entry_device(
                MagicMock(), entry, MagicMock(identifiers={(DOMAIN, mod_mac)})
            )
        )
        self.assertNotIn(mod_mac, coord._known["modules"])
        self.assertNotIn(mod_mac, coord.state.modules)

        stub_coordinator_client(coord, mesh_nodes={mod_mac: {"label": "A1"}})
        await coord._async_update_data()
        self.assertEqual(added_batches, [[mod_mac]])

    async def test_invalidated_report_retries_and_skips_redundant_power_fetch(
        self,
    ) -> None:
        coord = make_coordinator(entry_id="entry_inval")
        coord.state.modules[_MOD1] = Ts4ModuleData(mac=_MOD1, label="A1")
        stub_coordinator_client(
            coord,
            power_report={
                _MOD1: {"vin": 40.0, "vout": 35.0, "iin": 5.0, "pin": 200.0, "age": 1.0}
            },
            node_smrt=AsyncMock(
                side_effect=[
                    PowerReportError("meshdcd restarting"),
                    {_MOD1: {"ac_loss": "Enabled"}},
                ]
            ),
        )
        coord.async_add_listener(lambda: None, (Report.POWER,))
        clock = types.SimpleNamespace(monotonic=lambda: now)
        with patch.object(coordinator_mod, "time", clock):
            now = 1000.0
            await coord._async_update_data()
            self.assertEqual(coord.client.transport.power_report.await_count, 1)

            now = 1000.1
            coord.invalidate_reports(Report.NODE_SETTINGS)
            coord.async_add_listener(lambda: None, (Report.NODE_SETTINGS,))
            await coord._async_update_data()
            self.assertEqual(coord.client.transport.power_report.await_count, 1)
            self.assertNotIn(Report.NODE_SETTINGS, coord._last_poll)

            now = 1060.0
            await coord._async_update_data()
            self.assertIn(Report.NODE_SETTINGS, coord._last_poll)
            self.assertEqual(coord.state.modules[_MOD1].ac_loss, "Enabled")

    async def test_mid_poll_discovery_connection_failure_clears_power_available(
        self,
    ) -> None:
        coord = make_coordinator()
        coord.state.power_available = True
        coord.client.async_fetch_device_info = AsyncMock()
        coord.client.async_fetch_discovery = AsyncMock(return_value=True)
        coord.async_add_listener(lambda: None, (Report.DISCOVERY,))
        coord.invalidate_reports(Report.DISCOVERY)
        await coord._async_update_data()
        self.assertFalse(coord.state.power_available)

    async def test_gateway_discovery_timeout_does_not_block_next_poll(self) -> None:
        coord = make_coordinator(entry_id="entry_recover")
        mod_mac = "04C05B4000000001"
        coord.async_add_listener(lambda: None, (Report.POWER, Report.GATEWAY_DISCOVERY))
        gw_disc_calls = 0

        async def _fake_get(path: str, _params: dict | None = None) -> str:
            nonlocal gw_disc_calls
            self.assertFalse(coord.client.transport.abort_if_unavailable())
            if path == "/cgi-bin/mobile_api":
                return json.dumps({"code": 0, "uts": 1000, "serial": "04C05B8078F5"})
            if path == "/cgi-bin/meshdatapower":
                return html_table("Node MAC|Vin|Vout|Iin|Pin", f"{mod_mac}|40|35|5|200")
            if path == "/cgi-bin/meshgatewaydisc":
                gw_disc_calls += 1
                if gw_disc_calls == 1:
                    raise CcaHttpUnavailable("CCA web server did not respond")
                return html_table(
                    "Gateway MAC|Discovery|Disc Type", f"{_TAP1}|Enabled|Traditional"
                )
            return "<table></table>"

        coord.client.transport.get = AsyncMock(side_effect=_fake_get)
        await coord._async_update_data()
        self.assertFalse(coord._http_unavailable)
        self.assertNotIn(Report.GATEWAY_DISCOVERY, coord._last_poll)

        await coord._async_update_data()
        self.assertEqual(gw_disc_calls, 2)
        self.assertIn(Report.GATEWAY_DISCOVERY, coord._last_poll)

    def test_resolve_via_device_id_creates_missing_parent_device(self) -> None:
        coord = make_coordinator(entry_id="entry_parent")
        reg_mock = MagicMock()
        reg_mock.async_get_or_create.side_effect = lambda **kw: types.SimpleNamespace(
            id=f"created_{next(iter(kw['identifiers']))[1]}"
        )
        with (
            patch.object(
                coordinator_mod,
                "async_get_device_id_by_identifier",
                side_effect=ValueError("parent not yet registered"),
            ),
            patch.object(
                coordinator_mod, "async_get_device_registry", return_value=reg_mock
            ),
        ):
            coord._tap_device_info_cache.clear()
            tap_obj = TapGatewayData(mac="04C05B300000C153", short_id="1201")
            coord.state.taps[tap_obj.mac] = tap_obj
            tap_dev_info = coordinator_mod.build_tap_device_kwargs(
                coord, tap_obj.mac, tap_obj
            )
            self.assertEqual(tap_dev_info.via_device_id, "created_04C05B8078F5")
            self.assertNotIn("via_device", tap_dev_info.as_dict())
