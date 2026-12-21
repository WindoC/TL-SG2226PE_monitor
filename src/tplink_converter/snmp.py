"""SNMPv2c read-only agent using PySNMP's protocol codec and UDP transport."""

import bisect
import hmac
import logging
import socketserver
from threading import Thread
from time import monotonic

from pyasn1.codec.ber import decoder, encoder
from pyasn1.error import PyAsn1Error
from pysnmp.proto import api
from pysnmp.proto.api import v2c

from .collector import Collector
from .model import Snapshot

LOG = logging.getLogger(__name__)
OID = tuple[int, ...]
_SYSTEM = (1, 3, 6, 1, 2, 1, 1)
_IF = (1, 3, 6, 1, 2, 1, 2, 2, 1)
_IFX = (1, 3, 6, 1, 2, 1, 31, 1, 1, 1)
_ETHER = (1, 3, 6, 1, 2, 1, 10, 7, 2, 1)
_POE_PORT = (1, 3, 6, 1, 2, 1, 105, 1, 1, 1)
_POE_MAIN = (1, 3, 6, 1, 2, 1, 105, 1, 3, 1, 1)
# TPLINK-POWER-OVER-ETHERNET-MIB, published TP-Link compatibility objects.
_TPLINK_POE_GLOBAL = (1, 3, 6, 1, 4, 1, 11863, 6, 56, 1, 1, 1)
_TPLINK_POE_PORT = (1, 3, 6, 1, 4, 1, 11863, 6, 56, 1, 1, 2, 1, 1)
_IF_NUMBER = (1, 3, 6, 1, 2, 1, 2, 1)
_KNOWN_OBJECTS = (
    *(_SYSTEM + (column,) for column in (1, 2, 3, 5, 7)), _IF_NUMBER,
    *(_IF + (column,) for column in (1, 2, 3, 5, 7, 8, 9, 10, 11, 12, 14, 16, 17, 18, 20)),
    *(_IFX + (column,) for column in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 15, 17, 18, 19)),
    *(_ETHER + (column,) for column in (1, 3, 19)),
    *(_POE_PORT + (column,) for column in (3, 6, 7, 10)),
    *(_POE_MAIN + (column,) for column in (2, 4)),
    *(_TPLINK_POE_GLOBAL + (column,) for column in (1, 3, 4)),
    *(_TPLINK_POE_PORT + (column,) for column in (1, 2, 3, 4, 7, 8, 9, 10, 11)),
)
_MAX_VARBINDS = 512
_MAX_RESPONSE_BYTES = 16_384


def counter32(value: int) -> v2c.Counter32:
    return v2c.Counter32(value % 2**32)


def counter64(value: int) -> v2c.Counter64:
    return v2c.Counter64(value % 2**64)


class MibView:
    """A coherent lexicographic view for one SNMP request."""

    def __init__(self, values: dict):
        self.values = values
        self.oids = sorted(values)

    def get(self, oid: OID):
        if oid in self.values:
            return oid, self.values[oid]
        known = any(oid[:len(prefix)] == prefix for prefix in _KNOWN_OBJECTS)
        return oid, v2c.NoSuchInstance("") if known else v2c.NoSuchObject("")

    def next(self, oid: OID):
        index = bisect.bisect_right(self.oids, oid)
        if index == len(self.oids):
            return oid, v2c.EndOfMibView("")
        successor = self.oids[index]
        return successor, self.values[successor]


def build_mib(collector: Collector, snapshot: Snapshot, now: float) -> MibView:
    values = {}
    main = snapshot.main
    if main is None or not snapshot.available(collector.config.snapshot_max_age, now):
        return MibView(values)
    device = main.device
    cfg = collector.config
    uptime = snapshot.switch_uptime_ticks(now)

    def put(oid: OID, syntax, value):
        if value is not None:
            values[oid] = syntax(value)

    def table(base: OID, index: tuple[int, ...], columns: dict):
        for column, (syntax, value) in columns.items():
            put(base + (column,) + index, syntax, value)

    int32 = v2c.Integer32
    string = v2c.OctetString
    gauge = v2c.Gauge32
    ticks = v2c.TimeTicks
    table(_SYSTEM, (0,), {
        1: (string, f"TP-Link {device.model} {device.firmware}; web SNMP converter (JetStream PoE MIB compatible)"),
        2: (v2c.ObjectIdentifier, tuple(map(int, cfg.sys_object_id.split(".")))),
        3: (ticks, uptime),
        5: (string, cfg.switch_name or device.name or device.model),
        7: (int32, 2),  # layer 2 bridge
    })
    put(_IF_NUMBER + (0,), int32, len(main.interfaces))

    overview_available = snapshot.overview is not None and snapshot.fresh("overview", cfg.snapshot_max_age, now)
    for interface in main.interfaces:
        index = interface.index
        row = (index,)
        speed = interface.speed_bps or interface.configured_speed_bps or 1_000_000_000
        admin = None if interface.admin_up is None else (1 if interface.admin_up else 2)
        oper = 4 if interface.oper_up is None else (1 if interface.oper_up else 2)
        table(_IF, row, {
            # LibreNMS's JetStream PoE discovery maps this physical-port description.
            1: (int32, index), 2: (string, f"gigabitEthernet 1/0/{index}"), 3: (int32, 6),
            5: (gauge, min(speed, 2**32 - 1)), 7: (int32, admin), 8: (int32, oper),
            9: (ticks, snapshot.last_changes.get(index, 0)),
        })
        table(_IFX, row, {
            1: (string, interface.name), 15: (gauge, round(speed / 1_000_000)),
            17: (int32, 1),  # physical connector present
            18: (string, ""),
            19: (ticks, snapshot.discontinuities.get(index, 0)),
        })
        table(_ETHER, row, {
            1: (int32, index),
            19: (int32, 1 if interface.full_duplex is None else (3 if interface.full_duplex else 2)),
        })
        estimate = snapshot.octets.get(index)
        if estimate is not None:
            table(_IF, row, {10: (counter32, estimate.rx), 16: (counter32, estimate.tx)})
            table(_IFX, row, {6: (counter64, estimate.rx), 10: (counter64, estimate.tx)})
        if overview_available:
            stats = snapshot.overview[index - 1]
            table(_IF, row, {14: (counter32, stats.rx_bad), 20: (counter32, stats.tx_bad)})
        detail = snapshot.details.get(index)
        if detail is not None and snapshot.fresh(f"detail_{index}", cfg.snapshot_max_age, now):
            rx, tx = detail.rx, detail.tx
            table(_IF, row, {
                11: (counter32, rx["unicast"]), 12: (counter32, rx["multicast"] + rx["broadcast"]),
                17: (counter32, tx["unicast"]), 18: (counter32, tx["multicast"] + tx["broadcast"]),
            })
            table(_IFX, row, {
                2: (counter32, rx["multicast"]), 3: (counter32, rx["broadcast"]),
                4: (counter32, tx["multicast"]), 5: (counter32, tx["broadcast"]),
                7: (counter64, rx["unicast"]), 8: (counter64, rx["multicast"]), 9: (counter64, rx["broadcast"]),
                11: (counter64, tx["unicast"]), 12: (counter64, tx["multicast"]), 13: (counter64, tx["broadcast"]),
            })
            table(_ETHER, row, {3: (counter32, rx["crc"])})

    if snapshot.poe is not None and snapshot.fresh("poe", cfg.snapshot_max_age, now):
        poe = snapshot.poe
        table(_POE_MAIN, (1,), {
            2: (gauge, None if poe.capacity_watts is None else round(poe.capacity_watts)),
            4: (gauge, None if poe.consumption_watts is None else round(poe.consumption_watts)),
        })
        table(_TPLINK_POE_GLOBAL, (0,), {
            1: (int32, None if poe.budget_watts is None else round(poe.budget_watts * 10)),
            3: (int32, None if poe.consumption_watts is None else round(poe.consumption_watts * 10)),
            4: (int32, None if poe.remaining_watts is None else round(poe.remaining_watts * 10)),
        })
        for port in poe.ports:
            detection = None
            if port.enabled is False:
                detection = 1  # disabled
            elif port.status is not None:
                detection = 2 if port.status <= 1 else (3 if port.status == 2 else 4)
            table(_POE_PORT, (1, port.index), {
                3: (int32, None if port.enabled is None else (1 if port.enabled else 2)),
                6: (int32, detection),
                7: (int32, None if port.priority is None else port.priority + 1),
                10: (int32, port.pd_class + 1 if detection == 3 and port.pd_class is not None else None),
            })
            # The vendor MIB uses the firmware's native tenths of watts/volts,
            # milliamps, 0/1 enable values, and delivery-state enumerations.
            table(_TPLINK_POE_PORT, (port.index,), {
                1: (int32, port.index),
                2: (int32, None if port.enabled is None else int(port.enabled)),
                3: (int32, port.priority),
                4: (int32, None if port.power_limit_watts is None else round(port.power_limit_watts * 10)),
                7: (int32, None if port.power_watts is None else round(port.power_watts * 10)),
                8: (int32, None if port.current_amperes is None else round(port.current_amperes * 1000)),
                9: (int32, None if port.voltage_volts is None else round(port.voltage_volts * 10)),
                10: (int32, port.pd_class if port.pd_class is not None else 7),
                11: (int32, port.status),
            })
    return MibView(values)


def build_response(payload: bytes, collector: Collector) -> bytes | None:
    """Return a response datagram; unavailable devices and invalid communities are silent."""
    if len(payload) > _MAX_RESPONSE_BYTES:
        return None
    try:
        if api.decodeMessageVersion(payload) != api.SNMP_VERSION_2C:
            return None
        message, remaining = decoder.decode(payload, asn1Spec=v2c.Message())
        if remaining or not hmac.compare_digest(v2c.apiMessage.get_community(message).asOctets(), collector.config.snmp_community.encode("utf-8")):
            return None
        snapshot = collector.snapshot()
        now = monotonic()
        if not snapshot.available(collector.config.snapshot_max_age, now):
            return None
        mib = build_mib(collector, snapshot, now)
        request = v2c.apiMessage.get_pdu(message)
        bindings = v2c.apiPDU.get_varbinds(request)
        oids = [tuple(oid) for oid, _ in bindings]
        response = v2c.apiMessage.get_response(message)
        pdu = v2c.apiMessage.get_pdu(response)
        if len(oids) > _MAX_VARBINDS:
            v2c.apiPDU.set_error_status(pdu, 1)  # tooBig
            result = []
        elif request.isSameTypeWith(v2c.GetRequestPDU()):
            result = [mib.get(oid) for oid in oids]
        elif request.isSameTypeWith(v2c.GetNextRequestPDU()):
            result = [mib.next(oid) for oid in oids]
        elif request.isSameTypeWith(v2c.GetBulkRequestPDU()):
            nonrepeaters = min(max(0, int(v2c.apiBulkPDU.get_non_repeaters(request))), len(oids))
            repetitions = max(0, int(v2c.apiBulkPDU.get_max_repetitions(request)))
            result = [mib.next(oid) for oid in oids[:nonrepeaters]]
            repeat = oids[nonrepeaters:]
            if repeat:
                for _ in range(min(repetitions, (_MAX_VARBINDS - len(result) + len(repeat) - 1) // len(repeat))):
                    row = [mib.next(oid) for oid in repeat]
                    result.extend(row[:_MAX_VARBINDS - len(result)])
                    if all(value.isSameTypeWith(v2c.EndOfMibView("")) for _, value in row):
                        break
                    repeat = [oid for oid, _ in row]
        elif request.isSameTypeWith(v2c.SetRequestPDU()):
            v2c.apiPDU.set_error_status(pdu, 17)  # notWritable
            v2c.apiPDU.set_error_index(pdu, 1 if bindings else 0)
            result = bindings
        else:
            return None
        v2c.apiPDU.set_varbinds(pdu, result)
        encoded = encoder.encode(response)
        if len(encoded) > _MAX_RESPONSE_BYTES and request.isSameTypeWith(v2c.GetBulkRequestPDU()):
            while len(encoded) > _MAX_RESPONSE_BYTES and result:
                result = result[:len(result) // 2]
                v2c.apiPDU.set_varbinds(pdu, result)
                encoded = encoder.encode(response)
        if len(encoded) > _MAX_RESPONSE_BYTES:
            v2c.apiPDU.set_varbinds(pdu, [])
            v2c.apiPDU.set_error_status(pdu, 1)
            v2c.apiPDU.set_error_index(pdu, 0)
            encoded = encoder.encode(response)
        return encoded
    except (PyAsn1Error, ValueError, TypeError, IndexError, OverflowError):
        # A malformed UDP packet must never stop the agent or reveal its community.
        return None


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        payload, socket = self.request
        response = build_response(payload, self.server.collector)
        if response is not None:
            socket.sendto(response, self.client_address)


class SnmpServer(socketserver.UDPServer):
    max_packet_size = 65535

    def __init__(self, collector: Collector):
        super().__init__((collector.config.snmp_host, collector.config.snmp_port), _Handler)
        self.collector = collector
        self.thread: Thread | None = None

    def start(self):
        self.thread = Thread(target=self.serve_forever, name="snmp-agent", daemon=True)
        self.thread.start()
        LOG.info("SNMPv2c agent listening on UDP %s", self.server_address[1])

    def stop(self):
        if self.thread is not None:
            self.shutdown()
            self.thread.join()
        self.server_close()
