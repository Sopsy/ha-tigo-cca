"""Tests for HTML report parsers, HTTP transport, and BLE/HTTP commissioning API."""

from __future__ import annotations

import asyncio
import json
import sys
import types
import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

from tests.ha_stubs import (
    FakeHttpResponse,
    aiohttp,
    html_table,
    install_ha_stubs,
    make_default_ble_mock,
)

install_ha_stubs()

from custom_components.tigo_cca import api as api_mod
from custom_components.tigo_cca import web_report
from custom_components.tigo_cca.api import (
    CcaWebClient,
    TigoCcaClient,
    TigoConnectionError,
    TigoError,
    build_ble_packet,
    compute_sid,
    extract_serial_from_service_info,
    find_repair_device,
    normalize_ble_address,
    serial_matches_ble_address,
)
from custom_components.tigo_cca.const import Report
from custom_components.tigo_cca.models import CcaSystemData
from custom_components.tigo_cca.web_report import (
    MESH_NODE_VER_PATH,
    MESH_VERSION_CACHE_PATH,
    CcaHttpTransport,
    CcaHttpUnavailable,
    PowerReportError,
    _sample_age,
    parse_gateway_versions,
    parse_lmudui_pv_off,
    parse_mesh_nodes,
    parse_power_report,
    parse_powersets,
)

_POWER_HDR = (
    "<th>Node MAC</th><th>Label</th><th>Since Measured</th><th>Measurd</th>"
    "<th>Since Received</th><th>Receivd</th><th>Latency</th>"
    "<th>Vin</th><th>Vout</th><th>Iin</th><th>Temp</th>"
    "<th>Vin</th><th>Vout</th><th>Iin</th><th>Pin</th><th>Pwm</th><th>Temp</th>"
    "<th>Dets</th><th>Js</th><th>Stat</th><th>RSSI</th><th>PLC RSSI</th>"
)
_NODES_HDR = (
    "<tr><th>Node MAC</th><th>Barcode</th><th>Label</th><th>Gateway MAC</th>"
    "<th>NWID</th><th>ParN</th><th>Traceroute</th></tr>"
)


class TestWebReport(unittest.IsolatedAsyncioTestCase):
    """Test HTML report parsing, age decoding, and bounded HTTP transport behavior."""

    def test_power_report_uses_detailed_columns_for_each_module(self) -> None:
        html = (
            f"<table><tr>{_POWER_HDR}</tr>"
            "<tr><td>04:C0:5B:40:00:00:00:01</td><td>Panel 1</td>"
            "<td><div>1&nbsp;min&nbsp;12&nbsp;sec</div></td><td>2</td><td>3</td><td>4</td><td>5</td>"
            "<td>99</td><td>98</td><td>97</td><td>96</td>"
            "<td>42.12 V</td><td>34.56 V</td><td>7.89 A</td><td>333.33 W</td>"
            "<td>128</td><td>45 C</td><td>0</td><td>0</td><td>00</td><td>72</td><td>0</td></tr></table>"
        )
        row = parse_power_report(html)["04C05B4000000001"]
        self.assertEqual(
            row,
            {
                "vin": 42.12,
                "age": 72,
                "latency": 5.0,
                "vout": 34.56,
                "iin": 7.89,
                "pin": 333.33,
                "pwm": 128,
                "temp": 45.0,
                "rssi": 72,
            },
        )
        self.assertIsInstance(row["pwm"], int)
        self.assertIsInstance(row["rssi"], int)

    def test_power_report_rejects_empty_or_unrecognized_pages(self) -> None:
        for html in (
            "",
            "<html><body>Login</body></html>",
            "<H1>Access Denied.</H1>",
            html_table("Node MAC|Label"),
        ):
            with self.subTest(html=html), self.assertRaises(PowerReportError):
                parse_power_report(html)

    def test_power_report_keeps_blank_sleeping_module_fields_as_unknown(self) -> None:
        html = (
            '<table id="MainTable"><tr><td><table id="MainWindow"><tr><td>'
            '<table id="tabmenu"><tr><td>Power</td><td>NetDiag</td><td>?</td></tr></table>'
            '</td></tr><tr><td><table id="groupmenu"><tr><td>Panels</td></tr>'
            "<tr><td>Reports</td></tr></table></td><td><table>"
            '<tr><th colspan="23">Power reports from Mesh nodes</th></tr>'
            f"<tr><th></th>{_POWER_HDR}</tr>"
            f"<tr><td>1</td><td>04C05B4000000001</td><td>C1</td>{'<td></td>' * 20}</tr>"
            "<tr><td>2</td><td>04C05B4000000002</td><td>C2</td><td>12 sec</td><td>12:00:00</td>"
            "<td>11 sec</td><td>12:00:01</td><td>1 sec</td><td>40</td><td>34</td><td>8</td><td>42</td>"
            "<td>40.25</td><td>34.50</td><td>8.10</td><td>326.03</td><td>200</td><td>42.4</td>"
            "<td>0</td><td>0</td><td>0</td><td>185</td><td>99</td></tr>"
            "</table></td></tr></table></td></tr></table>"
        )
        exp_row2 = {
            "vin": 40.25,
            "vout": 34.50,
            "iin": 8.10,
            "pin": 326.03,
            "pwm": 200,
            "temp": 42.4,
            "rssi": 185,
            "age": 12.0,
            "latency": 1.0,
        }
        self.assertEqual(
            parse_power_report(html),
            {
                "04C05B4000000001": dict.fromkeys(exp_row2),
                "04C05B4000000002": exp_row2,
            },
        )

    def test_power_report_rejects_firmware_old_table_warning(self) -> None:
        table = html_table(
            "|# Node MAC|Since Measured|Vin|Vout|Iin|Pin",
            "1|04C05B4000000001|<div>1&nbsp;min</div>|40|39|2|80",
        )
        page = f"<table><tr><td>{table}</td></tr></table>"
        self.assertEqual(
            parse_power_report(page + "Data is at least <div>2&nbsp;min</div> old.")[
                "04C05B4000000001"
            ]["age"],
            180,
        )
        with self.assertRaises(PowerReportError):
            parse_power_report("The table below is <div>2&nbsp;hrs</div> old!" + page)

    def test_sample_age_supports_multi_unit_and_millisecond_values(self) -> None:
        self.assertEqual(
            (_sample_age("1 hr 2 min 5 sec"), _sample_age("1 ms")), (3725, 0.001)
        )

    def test_mesh_nodes_parser_closes_optional_html_tags(self) -> None:
        nodes = parse_mesh_nodes(
            "<table><tr><th>Node MAC<th>Label<th>Gateway MAC<th>NWID"
            "<tr><td>04:C0:5B:40:00:00:00:01<td>Panel 1<td>04:C0:5B:30:00:00:C1:53<td>1201"
        )
        self.assertEqual(
            (
                nodes["04C05B4000000001"]["label"],
                nodes["04C05B4000000001"]["gateway_mac"],
            ),
            ("Panel 1", "04C05B300000C153"),
        )

    async def test_version_cache_remembers_successful_fallback_path(self) -> None:
        html = (
            "<table><tr><th>Node MAC<th>Version String<th>CAL String"
            "<tr><td>04C05B4000000001<td>1.2.3<td>!ESO080V700W"
        )
        transport = CcaHttpTransport(MagicMock(), "http://cca.local", None, None)
        transport.get = AsyncMock(
            side_effect=[PowerReportError("not found"), html, html]
        )
        await transport.version_cache()
        await transport.version_cache()
        self.assertEqual(
            [c.args[0] for c in transport.get.await_args_list],
            [MESH_VERSION_CACHE_PATH, MESH_NODE_VER_PATH, MESH_NODE_VER_PATH],
        )

    def test_mesh_nodes_parser_and_stale_or_malformed_pages(self) -> None:
        html = html_table(
            "Node MAC|Barcode|Label|Gateway MAC|NWID|ParN|Traceroute",
            "04:C0:5B:40:00:00:00:02|TS4-SERIAL-2|A2|04:C0:5B:30:00:00:C1:53|00A2|00A1|1001&gt;1002&gt;00A2",
            "04C05B4000000001|TS4-SERIAL-1|A1|04C05B300000C153|00A1|1201|1201&gt;00A1",
            "not-a-mac|bad|bad|bad|bad|bad|bad",
        )
        nodes = parse_mesh_nodes(html)
        self.assertEqual(set(nodes), {"04C05B4000000001", "04C05B4000000002"})
        n2 = nodes["04C05B4000000002"]
        self.assertEqual(
            (n2["label"], n2["barcode"], n2["gateway_mac"], n2["parent_nwid"]),
            ("A2", "TS4-SERIAL-2", "04C05B300000C153", "00A1"),
        )
        self.assertEqual(parse_mesh_nodes(html_table("Node MAC|Label")), {})
        stale_row = html_table(
            "Node MAC|Barcode|Label|Since Report",
            "04C05B4000000001|OLD-SERIAL|A1|1 day",
        )
        for page in (
            "",
            "<html>login</html>",
            "<H1>Access Denied.</H1>",
            "Data is at least <div>2&nbsp;hrs</div> old." + html,
            stale_row,
        ):
            with self.subTest(page=page), self.assertRaises(PowerReportError):
                parse_mesh_nodes(page)

    async def test_web_report_request_uses_basic_auth_without_redirects(self) -> None:
        power_html = html_table(
            "Node MAC|Vin|Vout|Iin|Pin", "04C05B4000000001|40|35|8|320"
        )
        nodes_html = html_table(
            "|Node MAC|Barcode|Label|Since Answer|Since Report|Since Parent Move"
            "|Gateway MAC|Chan|TUID|NWID|ParN|RSSI|Traceroute",
            "1|04C05B4000000001|4-000001S|C1||||04C05B300000C153|20|0031||||C1 [Parent-Unreported]",
            title="All known nodes in Mesh network",
        )
        bodies, requests = iter((power_html, nodes_html)), []
        session = MagicMock()
        session.request.side_effect = lambda _m, url, **kw: (
            requests.append((url, kw)) or FakeHttpResponse(next(bodies))
        )
        with patch.object(web_report, "async_get_clientsession", lambda _hass: session):
            transport = CcaHttpTransport(
                MagicMock(), "http://192.168.1.50", "operator", "secret"
            )
            report = await transport.power_report()
            nodes = await transport.mesh_nodes()

        self.assertEqual(
            [url for url, _ in requests],
            [
                "http://192.168.1.50/cgi-bin/meshdatapower?api=/cgi-bin/mobile_api",
                "http://192.168.1.50/cgi-bin/meshnodes?api=/cgi-bin/mobile_api",
            ],
        )
        self.assertEqual(
            (
                requests[0][1].get("params"),
                requests[1][1].get("params"),
                requests[0][1]["headers"]["Authorization"],
                requests[0][1]["allow_redirects"],
            ),
            (None, None, "Basic b3BlcmF0b3I6c2VjcmV0", False),
        )
        self.assertIn("04C05B4000000001", report)
        self.assertEqual(
            nodes["04C05B4000000001"],
            {
                "barcode": "4-000001S",
                "label": "C1",
                "gateway_mac": "04C05B300000C153",
                "channel": 20,
                "nwid": None,
                "parent_nwid": None,
                "traceroute": "C1 [Parent-Unreported]",
            },
        )

    def test_tap_firmware_with_literal_carriage_return_escapes(self) -> None:
        html = html_table(
            "Gateway MAC|Gateway Version String",
            r"04C05B300000C153|\rMgate Version H1.0007\rApr 22 2025\r15:28:25\rGW-H158.7.10\r",
            r"04C05B300000C154| \r ",
        )
        self.assertEqual(
            parse_gateway_versions(html),
            {
                "04C05B300000C153": {
                    "version": "Mgate Version H1.0007 - Apr 22 2025 - 15:28:25 - GW-H158.7.10"
                },
                "04C05B300000C154": {"version": None},
            },
        )

    def test_large_table_preserves_footer_banner_and_fractional_durations(self) -> None:
        for text, expected in (
            ("5.2 ms", 0.0052),
            ("5.2ms", 0.0052),
            ("1.5 min", 90.0),
            ("1 hr 2.5 min 0.5 sec", 3750.5),
        ):
            self.assertAlmostEqual(_sample_age(text), expected)

        rows = "".join(
            f"<tr><td>{i}</td><td>04C05B400000{i:04X}</td><td>Panel-{i:02d}-LongLabelPadding</td>"
            "<td>10 sec</td><td>12:00:00</td><td>9 sec</td><td>12:00:01</td><td>5.2 ms</td>"
            "<td>40.00</td><td>35.00</td><td>8.00</td><td>42.0</td>"
            "<td>40.25 V</td><td>35.50 V</td><td>8.10 A</td><td>326.03 W</td>"
            "<td>210</td><td>42.4 C</td><td>0</td><td>0</td><td>00</td><td>190</td><td>0</td></tr>"
            for i in range(1, 61)
        )
        wrapped = (
            f"<table><tr><td><table><tr><th>#</th>{_POWER_HDR}</tr>{rows}</table>"
            "Data is at least <div>1.5&nbsp;min</div> old.</td></tr></table>"
        )
        self.assertGreater(len(wrapped), 12_000)
        parsed = parse_power_report(wrapped)
        self.assertEqual(len(parsed), 60)
        self.assertAlmostEqual(parsed["04C05B4000000001"]["age"], 100.0)
        self.assertAlmostEqual(parsed["04C05B4000000001"]["latency"], 0.005)

        node_rows = "".join(
            f"<tr><td>04C05B400000{i:04X}</td><td>SERIAL-{i:04d}</td>"
            f"<td>Panel-{i:02d}-LongLabelPadding</td><td>04C05B300000C153</td>"
            f"<td>00{i:02X}</td><td>1201</td><td>1201&gt;00{i:02X}</td></tr>"
            for i in range(1, 61)
        )
        with self.assertRaises(PowerReportError):
            parse_mesh_nodes(
                f"<table><tr><td><table>{_NODES_HDR}{node_rows}</table>"
                "Data is at least <div>2&nbsp;hrs</div> old.</td></tr></table>"
            )

    async def test_transport_bounds_concurrent_requests(self) -> None:
        in_flight = peak = 0

        def _enter() -> None:
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)

        def _exit() -> None:
            nonlocal in_flight
            in_flight -= 1

        session = MagicMock()
        session.request.side_effect = lambda *_a, **_kw: FakeHttpResponse(
            delay=0.02, on_enter=_enter, on_exit=_exit
        )
        with patch.object(web_report, "async_get_clientsession", lambda _h: session):
            transport = CcaHttpTransport(MagicMock(), "http://cca.local", None, None)
            await asyncio.gather(
                *(
                    transport.get("/cgi-bin/mobile_api", {"cmd": "DEVICE_INFO"})
                    for _ in range(7)
                )
            )
        self.assertEqual(peak, 3)

    async def test_transport_fast_fails_queued_requests_when_unavailable(self) -> None:
        unavailable_flag, req_calls = False, 0

        class _FailResponse:
            async def __aenter__(self):
                nonlocal unavailable_flag, req_calls
                req_calls += 1
                await asyncio.sleep(0.01)
                unavailable_flag = True
                raise aiohttp.ClientConnectionError("down")

            async def __aexit__(self, *_args):
                return None

        session = MagicMock()
        session.request.side_effect = lambda *_a, **_kw: _FailResponse()
        with patch.object(web_report, "async_get_clientsession", lambda _h: session):
            transport = CcaHttpTransport(MagicMock(), "http://cca.local", None, None)
            transport.abort_if_unavailable = lambda: unavailable_flag
            results = await asyncio.gather(
                *(
                    transport.get("/cgi-bin/mobile_api", {"cmd": "DEVICE_INFO"})
                    for _ in range(6)
                ),
                return_exceptions=True,
            )
        self.assertTrue(all(isinstance(r, CcaHttpUnavailable) for r in results))
        self.assertEqual(req_calls, 3)

    def test_table_parser_inline_tags_and_nested_layout_footer(self) -> None:
        inner = html_table(
            "Node MAC|Vin|Vout|Iin|Pin",
            "<span>04C05B40</span><span>00000001</span>|40|35|8|320",
        )
        outer = html_table(
            "H1|H2|H3",
            "R1C1|R1C2|R1C3",
            f"R2C1|R2C2|{inner}The table below is 2 hrs old!",
        )
        with self.assertRaises(PowerReportError):
            parse_power_report(outer)
        self.assertIn(
            "04C05B4000000001",
            parse_power_report(outer.replace("The table below is 2 hrs old!", "")),
        )

    def test_powersets_nested_td_and_lmudui_query_parsing(self) -> None:
        nested_ps = (
            "<html><body>Power Production Settings<table><tr><td><table><tr><td>Inner cell</td></tr></table>"
            '<input type="radio" name="ACL" value="1" checked="checked" />AC Loss enabled'
            "</td></tr></table></body></html>"
        )
        self.assertIs(parse_powersets(nested_ps).ac_loss_enabled, True)
        self.assertIs(
            parse_lmudui_pv_off(
                '<a href="/cgi-bin/lmudui?api=/cgi-bin/mobile_api&State=1">On</a>'
            ),
            True,
        )
        with self.assertRaises(PowerReportError):
            parse_lmudui_pv_off("<h1>access denied</h1>")


class TestApiClient(unittest.IsolatedAsyncioTestCase):
    """Test BLE framing/sessions and HTTP mobile_api command parsing."""

    def test_sid_ble_packet_and_address_normalization(self) -> None:
        self.assertEqual(
            compute_sid(100000),
            "3055b94124cd033676e40bbbacd74d218ba298df5c4b334f21577535dc8b104d"
            "fb159b6969118ab21d28c9e295b3b7dd647494a7e3923ed2e2044a85b788f779",
        )
        self.assertEqual(len(compute_sid(100000)), 128)
        self.assertEqual(
            build_ble_packet(5, {"cmd": "DISCOVERY_STATUS", "gwt": "1"}),
            b"\x05cmd=DISCOVERY_STATUS gwt=1\x00",
        )
        self.assertEqual(
            normalize_ble_address("04-c0-5b-80-78-f6"), "04:C0:5B:80:78:F6"
        )
        self.assertEqual(normalize_ble_address("04c05b8078f6"), "04:C0:5B:80:78:F6")
        self.assertIsNone(normalize_ble_address("not-a-mac"))
        self.assertIsNone(normalize_ble_address(""))

    def test_ble_plus_one_mac_matching_and_repair_lookup(self) -> None:
        self.assertTrue(serial_matches_ble_address("04C05B8078F5", "04:C0:5B:80:78:F6"))
        self.assertFalse(
            serial_matches_ble_address("04C05B8078F5", "04:C0:5B:80:78:F7")
        )
        adv = types.SimpleNamespace(
            name="SolarCCA", address="04:C0:5B:80:78:F6", device=object()
        )
        self.assertEqual(extract_serial_from_service_info(adv), "04C05B8078F6")
        hass = MagicMock()
        hass.config.components = {"bluetooth"}
        with patch.object(
            sys.modules["homeassistant.components.bluetooth"],
            "async_discovered_service_info",
            return_value=[adv],
        ):
            self.assertIs(find_repair_device(hass, None, "04C05B8078F5"), adv.device)

    @staticmethod
    def _make_ble_mock(on_write) -> MagicMock:
        ble_client, callbacks = make_default_ble_mock(), []
        ble_client.start_notify = AsyncMock(
            side_effect=lambda _u, cb: callbacks.append(cb)
        )
        ble_client.write_gatt_char = AsyncMock(
            side_effect=lambda _u, data, response=True: on_write(
                data[0], data, callbacks[0]
            )
        )
        return ble_client

    async def test_ble_session_reuse_and_chunk_sequence_ordering(self) -> None:
        def _on_write(req_id: int, data: bytes, cb) -> None:
            if b"DEVICE_INFO" in data:
                payload = (
                    b'{ "code": 0, "serial": "04C05B901C63", "software": "4.0.1-nd-1", '
                    b'"uts": 42, "sysconfig_ts": 1764152185, "sysid": 190983, "status": [ '
                    b'{ "id": 1, "name": "Cloud Connection", "status": 0 }, '
                    b'{ "id": 3, "name": "Gateway Communication", "status": 0 }, '
                    b'{ "id": 4, "name": "Modules Communication", "status": 2 }, '
                    b'{ "id": 5, "name": "Discovery: 0/36", "status": 3 }, '
                    b'{ "id": 8, "name": "Last Data Sync: a long time ago", "status": 2 }, '
                    b'{ "id": 11, "name": "Kernel: 3.12.9-gm08", "status": 0 } ] }\n\x00'
                )
                for seq, off in enumerate(range(0, len(payload), 17)):
                    cb(
                        None,
                        bytearray(
                            bytes([req_id])
                            + seq.to_bytes(2, "big")
                            + payload[off : off + 17]
                        ),
                    )
            else:
                cb(None, bytearray([req_id, 0, 1]) + b'"ip": "10.0.0.2"}\x00')
                cb(None, bytearray([req_id, 0, 0]) + b'{"code": 0, ')

        ble_client = self._make_ble_mock(_on_write)
        self.assertFalse(hasattr(api_mod, "establish_connection"))

        with patch.object(
            sys.modules["bleak_retry_connector"],
            "establish_connection",
            AsyncMock(return_value=ble_client),
        ) as est_mock:
            client = TigoCcaClient(MagicMock, "04:C0:5B:80:78:F6")
            async with client.async_ble_session():
                r1 = await client.async_get_device_info()
                r2 = await client.async_get_network_info()
        self.assertEqual((r1["uts"], r2["code"]), (42, 0))
        est_mock.assert_awaited_once()
        ble_client.stop_notify.assert_awaited_once()
        ble_client.disconnect.assert_awaited_once()

    async def test_ble_large_response_reassembly_big_and_little_endian(self) -> None:
        big_json = ("{" + ",".join(f'"k{i}":{i}' for i in range(500)) + "}\x00").encode(
            "ascii"
        )
        chunks = [big_json[off : off + 17] for off in range(0, len(big_json), 17)]
        self.assertGreater(len(chunks), 256)

        for endian in ("big", "little"):
            with self.subTest(endian=endian):

                def _send_chunks(
                    req_id: int, _data: bytes, cb, byteorder: str = endian
                ) -> None:
                    for idx, chunk in enumerate(chunks):
                        cb(
                            None,
                            bytearray(
                                bytes([req_id]) + idx.to_bytes(2, byteorder) + chunk
                            ),
                        )

                with patch.object(
                    sys.modules["bleak_retry_connector"],
                    "establish_connection",
                    AsyncMock(return_value=self._make_ble_mock(_send_chunks)),
                ):
                    res = await TigoCcaClient(
                        MagicMock, "04:C0:5B:80:78:F6"
                    )._send_raw_ble({"cmd": "TEST"})
                self.assertEqual((len(res), res["k499"]), (500, 499))

    async def test_ble_concurrent_tasks_serialize_safely(self) -> None:
        order, gate = [], asyncio.Event()
        with patch.object(
            sys.modules["bleak_retry_connector"],
            "establish_connection",
            AsyncMock(side_effect=[make_default_ble_mock(), make_default_ble_mock()]),
        ):
            client = TigoCcaClient(MagicMock, "04:C0:5B:80:78:F6")

            async def _task_a() -> None:
                async with client.async_ble_session():
                    order.append("a_enter")
                    await gate.wait()
                    order.append("a_exit")

            async def _task_b() -> None:
                await asyncio.sleep(0.01)
                async with client.async_ble_session():
                    order.append("b_enter")

            ta, tb = asyncio.create_task(_task_a()), asyncio.create_task(_task_b())
            await asyncio.sleep(0.03)
            self.assertEqual(order, ["a_enter"])
            gate.set()
            await asyncio.gather(ta, tb)
            self.assertEqual(order, ["a_enter", "a_exit", "b_enter"])

    async def test_confirmed_ble_reboot_checks_identity_and_reply(self) -> None:
        serial = "04C05B8078F5"
        client = TigoCcaClient(lambda: MagicMock(address="04:C0:5B:80:78:F6"))
        for candidate, code, expected in (
            ("wrong-device", 0, ["DEVICE_INFO"]),
            (serial, 3, ["DEVICE_INFO", "REBOOT"]),
            (serial, 0, ["DEVICE_INFO", "REBOOT"]),
        ):
            client._send_raw_ble = AsyncMock(
                side_effect=[
                    {"code": 0, "serial": candidate, "uts": 42},
                    {"code": code},
                ]
            )
            if candidate == serial and code == 0:
                await client.async_reboot_cca(serial)
            else:
                with self.assertRaises(TigoError):
                    await client.async_reboot_cca(serial)
            payloads = [c.args[0] for c in client._send_raw_ble.await_args_list]
            self.assertEqual([p["cmd"] for p in payloads], expected)
            if len(payloads) == 2:
                self.assertEqual(payloads[1], {"cmd": "REBOOT", "sid": compute_sid(42)})

    async def test_http_status_and_diagnostics(self) -> None:
        responses = {
            "DEVICE_INFO": {
                "code": 0,
                "serial": "04C05B905400",
                "software": "4.0.8",
                "uts": 500,
                "status": [
                    {"id": 1, "status": 0, "name": "Internet Connection"},
                    {"id": 3, "status": 0, "name": "Gateway Communication"},
                    {"id": 4, "status": 0, "name": "Modules Communication"},
                    {"id": 8, "status": 0, "name": "Last Data Sync: 5 mins ago"},
                    {"id": 9, "status": 1, "name": "Cellular detected"},
                    {"id": 10, "status": 1, "name": "Cellular up"},
                    {"id": 11, "status": 0, "name": "Kernel: 2.6.35.3"},
                ],
            },
            "DISCOVERY_STATUS": {
                "code": 0,
                "state": 0,
                "percent": 100,
                "last_update": 14,
                "found_modules": 2,
                "total_modules": 2,
                "found_gateways": 1,
                "total_gateways": 1,
                "gateways": ["04C05B300000C153"],
                "modules": [
                    {
                        "mac": "04C05B4000000001",
                        "hardware_version": 4,
                        "V": "38.5",
                        "I": "8.0",
                        "P": "308.0",
                        "RSSI": 205,
                    },
                    {"mac": "04C05B4000000002", "hardware_version": 4, "RSSI": 0},
                ],
                "enemies": ["04C05B4000DEAD01"],
            },
            "NETWORK_INFO": {
                "code": 0,
                "ip": "192.168.1.50",
                "dev": "eth0",
                "mac": "04:C0:5B:90:54:00",
            },
            "GET_LED_STATUS": {
                "code": 0,
                "led_status": {"led_colour": "green", "verbose": "Solid Green"},
            },
            "CELLULAR_INFO": {"code": 0, "Carrier": "T-Mobile", "SignalQuality": 24},
        }
        client = CcaWebClient(MagicMock(), "http://cca.local")
        client.transport.get = AsyncMock(
            side_effect=lambda _p, params: json.dumps(responses[params["cmd"]])
        )
        state = CcaSystemData(serial="CCA")
        await client.async_fetch_device_info(state)
        await client.async_fetch_discovery(state)
        await client.async_fetch_diagnostics(
            state, {Report.NETWORK, Report.LED, Report.CELLULAR}
        )

        self.assertEqual(
            (state.serial, state.software, state.kernel, state.last_cloud_sync),
            ("04C05B905400", "4.0.8", "2.6.35.3", "5 mins ago"),
        )
        self.assertTrue(
            all(
                (
                    state.internet_ok,
                    state.gateway_comm_ok,
                    state.modules_comm_ok,
                    state.cellular_up,
                )
            )
        )
        self.assertIsInstance(state.last_discovery_update, datetime)
        self.assertEqual(state.last_discovery_update.tzinfo, UTC)
        self.assertEqual(
            (
                state.enemies_count,
                state.ip_address,
                state.led_status,
                state.cellular_carrier,
            ),
            (1, "192.168.1.50", "Solid Green", "T-Mobile"),
        )
        for mac in ("04C05B4000000001", "04C05B4000000002"):
            mod = state.modules[mac]
            self.assertEqual(
                (mod.vin, mod.vout, mod.iin, mod.pin, mod.rssi), (None,) * 5
            )

        eth = {"dev": "eth0", "mac": "04:C0:5B:90:1C:64"}
        wlan = {"dev": "wlan0", "mac": "04:C0:5B:90:1C:63", "ssid": "SolarWiFi"}

        def _net(dev: str | None, eth_ip: str, wlan_ip: str) -> dict:
            p: dict = {
                "code": 0,
                "eth": {**eth, "ip": eth_ip},
                "wlan": {**wlan, "ip": wlan_ip},
            }
            return {**p, "dev": dev} if dev is not None else p

        for payload, exp in (
            (
                _net(None, "0.0.0.0", "192.168.1.99"),
                ("192.168.1.99", "wlan0", "SolarWiFi", "04:C0:5B:90:1C:63"),
            ),
            (
                _net("wlan0", "0.0.0.0", "0.0.0.0"),
                (None, "wlan0", "SolarWiFi", "04:C0:5B:90:1C:63"),
            ),
            (
                _net("wlan0", "192.168.1.64", "192.168.1.63"),
                ("192.168.1.63", "wlan0", "SolarWiFi", "04:C0:5B:90:1C:63"),
            ),
            (
                {"code": 0, "dev": "eth0", "eth": {"mac": "00:00:00:00:00:00"}},
                (None, "eth0", None, None),
            ),
        ):
            st = CcaSystemData(serial="04C05B901C63")
            CcaWebClient._apply_network_info(st, payload)
            self.assertEqual(
                (st.ip_address, st.network_type, st.wifi_ssid, st.mac_address), exp
            )

        nested = CcaSystemData(serial="04C05B901C63")

        CcaWebClient._apply_cellular_info(
            nested,
            {
                "code": 0,
                "is_detected": "1",
                "is_up": "1",
                "rssi": "-45",
                "iccid": "89852350823010286036",
            },
        )
        self.assertEqual(
            (
                nested.cellular_detected,
                nested.cellular_up,
                nested.cellular_signal,
                nested.cellular_carrier,
            ),
            (True, True, -45, "89852350823010286036"),
        )
        CcaWebClient._apply_led_status(
            nested,
            {
                "code": 0,
                "led_status": {
                    "status": "3",
                    "led_colour": "GREEN/OFF",
                    "verbose": "not implemented",
                },
            },
        )
        self.assertEqual((nested.led_colour, nested.led_status), ("GREEN/OFF", "3"))

    async def test_transient_discovery_failure_keeps_previous_timestamp(self) -> None:
        client = CcaWebClient(MagicMock(), "http://cca.local")
        client._command = AsyncMock(side_effect=CcaHttpUnavailable("offline"))
        previous = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
        state = CcaSystemData(serial="CCA", last_discovery_update=previous)
        await client.async_fetch_discovery(state)
        self.assertEqual(state.last_discovery_update, previous)

    async def test_mobile_diagnostics_stop_after_transport_failure(self) -> None:
        client = CcaWebClient(MagicMock(), "http://cca.local")
        client._command = AsyncMock(side_effect=CcaHttpUnavailable("offline"))
        await client.async_fetch_diagnostics(
            CcaSystemData(serial="CCA"), {Report.NETWORK, Report.LED}
        )
        client._command.assert_awaited_once_with("NETWORK_INFO")

    async def test_user_commands_do_not_wait_for_session_handshake_lock(self) -> None:
        client = CcaWebClient(MagicMock(), "http://cca.local")
        client._sid = "active-session"
        client._request = AsyncMock(return_value={"code": 0})
        async with client._session_lock:
            await asyncio.wait_for(client.async_run_network_test(), timeout=0.1)
        client._request.assert_awaited_once_with(
            "NETWORK_RUN_TEST", sid="active-session", rts="1"
        )

    async def test_status_distinguishes_http_outages_from_invalid_responses(
        self,
    ) -> None:
        session = MagicMock()
        client = CcaWebClient(MagicMock(), "http://cca.local")
        with patch.object(web_report, "async_get_clientsession", lambda _hass: session):
            for error in (aiohttp.ClientConnectionError(), TimeoutError()):
                session.request.side_effect = error
                with self.assertRaises(TigoConnectionError):
                    await client.async_get_device_info()
            session.request.side_effect = None
            response = MagicMock()
            session.request.return_value.__aenter__.return_value = response
            for status in (401, 403, 404, 500, 200):
                response.status = status
                with self.assertRaises(TigoError) as ctx:
                    await client.async_get_device_info()
                self.assertNotIsInstance(ctx.exception, TigoConnectionError)
