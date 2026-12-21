import os
import unittest
from pathlib import Path
from unittest.mock import patch

from prometheus_client.parser import text_string_to_metric_families
from pyasn1.codec.ber import decoder, encoder
from pysnmp.proto.api import v2c

from tplink_converter.client import SwitchError, encode_password
from tplink_converter.collector import Collector, _RateAccumulator
from tplink_converter.config import Config
from tplink_converter.parser import ParseError, parse_detail, parse_main, parse_overview, parse_poe
from tplink_converter.prometheus import create_registry, render_metrics
from tplink_converter.snmp import build_response

FIXTURES = Path(__file__).parent / "fixtures"
COMMUNITY = "test-community"


class FixtureClient:
    def __init__(self):
        self.requests = []
        self.unavailable = set()

    def get(self, path, *, detail_port=None):
        self.requests.append((path, detail_port))
        if path in self.unavailable:
            raise SwitchError("Fixture unavailable")
        return (FIXTURES / path.lstrip("/")).read_text(encoding="utf-8")

    def close(self):
        pass


def test_config():
    return Config("http://127.0.0.1", "fixture-user", "fixture-password", COMMUNITY)


def request(pdu, oids, community=COMMUNITY, *, repetitions=0, nonrepeaters=0):
    message = v2c.Message()
    v2c.apiMessage.set_defaults(message)
    v2c.apiMessage.set_community(message, community)
    if pdu.isSameTypeWith(v2c.GetBulkRequestPDU()):
        v2c.apiBulkPDU.set_defaults(pdu)
        v2c.apiBulkPDU.set_max_repetitions(pdu, repetitions)
        v2c.apiBulkPDU.set_non_repeaters(pdu, nonrepeaters)
    else:
        v2c.apiPDU.set_defaults(pdu)
    varbinds = [(oid, v2c.Integer32(1) if pdu.isSameTypeWith(v2c.SetRequestPDU()) else v2c.Null("")) for oid in oids]
    v2c.apiPDU.set_varbinds(pdu, varbinds)
    v2c.apiMessage.set_pdu(message, pdu)
    return encoder.encode(message)


def response_pdu(raw):
    message, rest = decoder.decode(raw, asn1Spec=v2c.Message())
    assert not rest
    return v2c.apiMessage.get_pdu(message)


class ParserTests(unittest.TestCase):
    def test_switch_url_must_be_configured(self):
        with patch.dict(os.environ, {"USERNAME": "fixture-user", "PASSWORD": "fixture-password", "SNMP_COMMUNITY": COMMUNITY}, clear=True):
            with self.assertRaisesRegex(ValueError, "SWITCH_URL"):
                Config.from_env(None)

    def test_auth_encoding_vector(self):
        self.assertEqual(encode_password("example"), "3iQPis7c9TefbwK")

    def test_fixture_layout_and_units(self):
        main = parse_main((FIXTURES / "MainRpm.htm").read_text())
        self.assertEqual(len(main.interfaces), 26)
        self.assertEqual(main.device.model, "TL-SG2226PE")
        self.assertEqual(main.device.uptime, 86400 + 2 * 3600 + 3 * 60 + 4)
        self.assertEqual(main.interfaces[0].rx_bps, 123_000)
        self.assertEqual(main.interfaces[0].speed_bps, 1_000_000_000)
        self.assertTrue(main.interfaces[24].sfp)
        self.assertIsNone(main.interfaces[25].poe_power_watts)
        overview = parse_overview((FIXTURES / "PortStatisticsRpm.htm").read_text(), 26)
        self.assertEqual(len(overview), 26)
        self.assertEqual(overview[0].tx_good, 100_000)
        detail = parse_detail((FIXTURES / "PortStatisticsAllRpm.htm").read_text())
        self.assertEqual(detail.rx["unicast"], 100_000)
        self.assertEqual(len(detail.tx), 16)
        poe = parse_poe((FIXTURES / "PoeConfigRpm.htm").read_text())
        self.assertEqual(len(poe.ports), 24)
        self.assertEqual(poe.budget_watts, 375)
        self.assertAlmostEqual(poe.ports[6].current_amperes, 0.077)
        self.assertEqual(poe.ports[6].power_watts, 4.1)
        self.assertEqual(poe.ports[6].voltage_volts, 53.2)

    def test_malformed_page_is_rejected(self):
        with self.assertRaises(ParseError):
            parse_main("<html>Login</html>")
        with self.assertRaises(ParseError):
            parse_detail("var pkts_rx_info=[1]; var pkts_tx_info=[1];")


class CounterTests(unittest.TestCase):
    def test_trapezoidal_estimation_and_gap(self):
        accumulator = _RateAccumulator()
        self.assertEqual(accumulator.sample(80_000_000, 40_000_000, 0, 0, 360).rx, 0)
        result = accumulator.sample(80_000_000, 0, 300_000_000_000, 30_000, 360)
        self.assertEqual(result.rx, 3_000_000_000)
        self.assertEqual(result.tx, 750_000_000)
        accumulator.invalidate(30_100)
        result = accumulator.sample(80_000_000, 0, 900_000_000_000, 90_000, 360)
        self.assertEqual(result.rx, 3_000_000_000)
        self.assertEqual(result.discontinuity_ticks, 30_100)
        result = accumulator.sample(80_000_000, 0, 1_800_000_000_000, 180_000, 360)
        self.assertEqual(result.rx, 3_000_000_000)
        self.assertEqual(result.discontinuity_ticks, 180_000)


class ExporterTests(unittest.TestCase):
    def setUp(self):
        self.client = FixtureClient()
        self.collector = Collector(test_config(), self.client)
        self.snapshot = self.collector.poll_once()

    def test_shared_collection_and_metrics(self):
        self.assertEqual(len(self.client.requests), 29)
        self.assertEqual(len(self.snapshot.details), 26)
        self.assertEqual(len(self.snapshot.poe.ports), 24)
        text = render_metrics(create_registry(self.collector)).decode()
        families = list(text_string_to_metric_families(text))
        samples = {sample.name for family in families for sample in family.samples}
        self.assertIn("tplink_port_estimated_receive_bytes_total", samples)
        self.assertIn("tplink_poe_voltage_volts", samples)
        self.assertIn('tplink_port_receive_bits_per_second{port="1"} 123000.0', text)
        self.assertIn('tplink_poe_power_watts{port="7"} 4.1', text)
        self.assertEqual(len(self.client.requests), 29)

    def test_snmp_uptime_uses_physical_clock(self):
        uptime = 86400 + 2 * 3600 + 3 * 60 + 4
        sampled_at = self.snapshot.health["main"].last_success_monotonic
        get = request(v2c.GetRequestPDU(), [
            (1, 3, 6, 1, 2, 1, 1, 3, 0),
            (1, 3, 6, 1, 2, 1, 31, 1, 1, 1, 19, 1),
        ])
        with patch("tplink_converter.snmp.monotonic", return_value=sampled_at + 25):
            values = v2c.apiPDU.get_varbinds(response_pdu(build_response(get, self.collector)))
        self.assertEqual(int(values[0][1]), (uptime + 25) * 100)
        self.assertEqual(int(values[1][1]), uptime * 100)

    def test_switch_reboot_rebases_discontinuity_clock(self):
        original_get = self.client.get

        def rebooted_get(path, *, detail_port=None):
            body = original_get(path, detail_port=detail_port)
            if path == "/MainRpm.htm":
                return body.replace("1 day - 2 hour - 3 min - 4 sec", "0 day - 0 hour - 1 min - 0 sec")
            return body

        with patch.object(self.client, "get", side_effect=rebooted_get):
            snapshot = self.collector.poll_once()
        self.assertEqual(snapshot.discontinuities[1], 6000)
        self.assertEqual(snapshot.last_changes.get(1, 0), 0)
        self.assertEqual(snapshot.switch_uptime_ticks(snapshot.health["main"].last_success_monotonic), 6000)

    def test_snmp_get_getnext_bulk_and_read_only(self):
        get = request(v2c.GetRequestPDU(), [(1, 3, 6, 1, 2, 1, 2, 1, 0), (1, 3, 6, 1, 2, 1, 31, 1, 1, 1, 6, 1)])
        pdu = response_pdu(build_response(get, self.collector))
        first, second = v2c.apiPDU.get_varbinds(pdu)
        self.assertEqual(int(first[1]), 26)
        self.assertTrue(second[1].isSameTypeWith(v2c.Counter64(0)))
        poe_get = request(v2c.GetRequestPDU(), [
            (1, 3, 6, 1, 2, 1, 105, 1, 3, 1, 1, 2, 1),
            (1, 3, 6, 1, 2, 1, 105, 1, 1, 1, 3, 1, 1),
        ])
        poe_pdu = response_pdu(build_response(poe_get, self.collector))
        poe_values = v2c.apiPDU.get_varbinds(poe_pdu)
        self.assertEqual(int(poe_values[0][1]), 375)
        self.assertEqual(int(poe_values[1][1]), 1)
        jetstream_get = request(v2c.GetRequestPDU(), [
            (1, 3, 6, 1, 2, 1, 1, 1, 0),
            (1, 3, 6, 1, 2, 1, 2, 2, 1, 2, 7),
            (1, 3, 6, 1, 4, 1, 11863, 6, 56, 1, 1, 1, 3, 0),
            (1, 3, 6, 1, 4, 1, 11863, 6, 56, 1, 1, 2, 1, 1, 7, 7),
            (1, 3, 6, 1, 4, 1, 11863, 6, 56, 1, 1, 2, 1, 1, 8, 7),
            (1, 3, 6, 1, 4, 1, 11863, 6, 56, 1, 1, 2, 1, 1, 11, 7),
        ])
        values = v2c.apiPDU.get_varbinds(response_pdu(build_response(jetstream_get, self.collector)))
        self.assertIn("JetStream PoE MIB compatible", str(values[0][1]))
        self.assertEqual(str(values[1][1]), "gigabitEthernet 1/0/7")
        self.assertEqual([int(value) for _, value in values[2:]], [220, 41, 77, 2])
        next_req = request(v2c.GetNextRequestPDU(), [(1, 3, 6, 1, 2, 1, 2, 2, 1, 1)])
        pdu = response_pdu(build_response(next_req, self.collector))
        self.assertEqual(tuple(v2c.apiPDU.get_varbinds(pdu)[0][0]), (1, 3, 6, 1, 2, 1, 2, 2, 1, 1, 1))
        bulk = request(v2c.GetBulkRequestPDU(), [(1, 3, 6, 1, 2, 1, 2, 2, 1, 1)], repetitions=26)
        pdu = response_pdu(build_response(bulk, self.collector))
        self.assertEqual([int(value) for _, value in v2c.apiPDU.get_varbinds(pdu)], list(range(1, 27)))
        set_req = request(v2c.SetRequestPDU(), [(1, 3, 6, 1, 2, 1, 2, 2, 1, 7, 1)])
        pdu = response_pdu(build_response(set_req, self.collector))
        self.assertEqual(int(v2c.apiPDU.get_error_status(pdu)), 17)
        self.assertIsNone(build_response(request(v2c.GetRequestPDU(), [(1, 3, 6)], "wrong"), self.collector))
        self.assertIsNone(build_response(b"malformed", self.collector))
        missing = request(v2c.GetRequestPDU(), [(1, 3, 6, 1, 2, 1, 2, 2, 1, 1, 999), (1, 3, 6, 1, 4, 1, 999999)])
        pdu = response_pdu(build_response(missing, self.collector))
        values = v2c.apiPDU.get_varbinds(pdu)
        self.assertTrue(values[0][1].isSameTypeWith(v2c.NoSuchInstance("")))
        self.assertTrue(values[1][1].isSameTypeWith(v2c.NoSuchObject("")))
        self.assertEqual(len(self.client.requests), 29)

    def test_primary_failure_and_recovery(self):
        self.client.unavailable.add("/MainRpm.htm")
        with patch.object(self.collector._stop, "wait", return_value=False):
            self.collector.poll_once()
        text = render_metrics(create_registry(self.collector)).decode()
        self.assertIn("tplink_switch_up 0.0", text)
        self.assertNotIn("tplink_port_receive_bits_per_second", text)
        self.assertIsNone(build_response(request(v2c.GetRequestPDU(), [(1, 3, 6, 1, 2, 1, 2, 1, 0)]), self.collector))
        self.client.unavailable.clear()
        self.snapshot = self.collector.poll_once()
        self.assertTrue(self.snapshot.available(360))
        self.assertEqual(self.snapshot.octets[1].rx, 0)

    def test_partial_failure_and_stale_data(self):
        self.client.unavailable.add("/PoeConfigRpm.htm")
        with patch.object(self.collector._stop, "wait", return_value=False):
            snapshot = self.collector.poll_once()
        self.assertTrue(snapshot.available(360))
        self.assertIsNone(snapshot.poe)
        text = render_metrics(create_registry(self.collector)).decode()
        self.assertIn('tplink_source_up{source="poe"} 0.0', text)
        self.assertNotIn("tplink_poe_voltage_volts", text)
        self.assertIn("tplink_poe_power_watts", text)  # valid fallback from main
        old = snapshot.health["main"].last_success_monotonic
        with patch("tplink_converter.prometheus.monotonic", return_value=old + 361):
            self.assertIn("tplink_switch_up 0.0", render_metrics(create_registry(self.collector)).decode())

    def test_transient_detail_failure_is_retried(self):
        original_get = self.client.get
        attempts = 0

        def flaky_get(path, *, detail_port=None):
            nonlocal attempts
            if detail_port == 9:
                attempts += 1
                if attempts == 1:
                    raise SwitchError("Transient timeout")
            return original_get(path, detail_port=detail_port)

        with patch.object(self.client, "get", side_effect=flaky_get), patch.object(self.collector._stop, "wait", return_value=False):
            snapshot = self.collector.poll_once()
        self.assertEqual(attempts, 2)
        self.assertEqual(len(snapshot.details), 26)
        self.assertTrue(snapshot.fresh("detail_10", 360))


if __name__ == "__main__":
    unittest.main()
