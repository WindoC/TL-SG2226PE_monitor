"""Prometheus exposition for a single immutable collector snapshot."""

from time import monotonic

from prometheus_client import CollectorRegistry, generate_latest
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily

from .collector import Collector
from .parser import ERROR_TYPES, FRAME_SIZE_FIELDS, PACKET_TYPES


class SwitchMetrics:
    def __init__(self, collector: Collector):
        self.collector = collector

    def collect(self):
        snapshot = self.collector.snapshot()
        now = monotonic()
        max_age = self.collector.config.snapshot_max_age
        families = {}

        def emit(name, description, value, labels=(), *, counter=False):
            if value is None:
                return
            if name not in families:
                family_type = CounterMetricFamily if counter else GaugeMetricFamily
                families[name] = family_type("tplink_" + name, description, labels=[key for key, _ in labels])
            families[name].add_metric([str(value) for _, value in labels], value)

        def gauge(name, description, value, labels=()):
            emit(name, description, value, labels)

        def counter(name, description, value, labels=()):
            emit(name, description, value, labels, counter=True)

        up = snapshot.available(max_age, now)
        gauge("switch_up", "Whether the physical switch has fresh home-page data", int(up))
        sources = ("main", "overview", "poe", *(f"detail_{index}" for index in range(1, 27)))
        for source in sources:
            label = (("source", source),)
            status = snapshot.health.get(source)
            gauge("source_up", "Whether the source has fresh valid data", int(snapshot.fresh(source, max_age, now)), label)
            if status is not None:
                gauge("source_last_success_timestamp_seconds", "Unix timestamp of the last successful collection", status.last_success, label)
                gauge("source_collection_duration_seconds", "Duration of the most recent source collection", status.duration_seconds, label)

        if not up or snapshot.main is None:
            yield from families.values()
            return

        device = snapshot.main.device
        name = self.collector.config.switch_name or device.name or device.model
        gauge("switch_info", "Switch identity and network configuration", 1, (
            ("model", device.model), ("firmware", device.firmware), ("name", name),
            ("mac", device.mac), ("ip", device.ip), ("netmask", device.netmask),
            ("gateway", device.gateway), ("dns", device.dns),
        ))
        gauge("switch_uptime_seconds", "Uptime reported by the physical switch", device.uptime)
        gauge("switch_port_count", "Number of physical interfaces", len(snapshot.main.interfaces))
        gauge("switch_dhcp_enabled", "Whether DHCP is enabled", device.dhcp_enabled)
        gauge("switch_dns_enabled", "Whether DNS is enabled", device.dns_enabled)

        overview_available = snapshot.overview is not None and snapshot.fresh("overview", max_age, now)
        poe_available = snapshot.poe is not None and snapshot.fresh("poe", max_age, now)
        for interface in snapshot.main.interfaces:
            index = interface.index
            labels = (("port", index),)
            gauge("port_info", "Physical interface identity", 1, labels + (("name", interface.name), ("media", "sfp" if interface.sfp else "copper")))
            for metric, description, attribute in (
                ("port_admin_up", "Whether the physical interface is enabled", "admin_up"),
                ("port_oper_up", "Whether the physical link is up", "oper_up"),
                ("port_speed_bits_per_second", "Negotiated physical link speed", "speed_bps"),
                ("port_configured_speed_bits_per_second", "Configured physical link speed when fixed", "configured_speed_bps"),
                ("port_autoneg_enabled", "Whether automatic speed negotiation is configured", "autoneg"),
                ("port_full_duplex", "Whether the negotiated link uses full duplex", "full_duplex"),
                ("port_flow_control_enabled", "Configured flow control state", "flow_control_configured"),
                ("port_flow_control_active", "Negotiated flow control state", "flow_control_active"),
                ("port_uplink", "Whether the port is designated as an uplink", "uplink"),
                ("port_receive_bits_per_second", "Receive traffic rate measured by the switch", "rx_bps"),
                ("port_transmit_bits_per_second", "Transmit traffic rate measured by the switch", "tx_bps"),
            ):
                gauge(metric, description, getattr(interface, attribute), labels)

            estimate = snapshot.octets.get(index)
            if estimate is not None:
                counter("port_estimated_receive_bytes_total", "Approximate cumulative received bytes integrated from sampled rates", estimate.rx, labels)
                counter("port_estimated_transmit_bytes_total", "Approximate cumulative transmitted bytes integrated from sampled rates", estimate.tx, labels)

            if overview_available:
                stats = snapshot.overview[index - 1]
                for direction, good, bad in (("rx", stats.rx_good, stats.rx_bad), ("tx", stats.tx_good, stats.tx_bad)):
                    direction_labels = labels + (("direction", direction),)
                    counter("port_packets_total", "Packets reported by the switch by direction and category", good, direction_labels + (("category", "good"),))
                    counter("port_packet_errors_total", "Packet error counters reported by the switch", bad, direction_labels + (("category", "bad"),))

            detail = snapshot.details.get(index)
            if detail is not None and snapshot.fresh(f"detail_{index}", max_age, now):
                for direction, values in (("rx", detail.rx), ("tx", detail.tx)):
                    direction_labels = labels + (("direction", direction),)
                    for kind in PACKET_TYPES:
                        counter("port_packets_total", "Packets reported by the switch by direction and category", values[kind], direction_labels + (("category", kind),))
                    for kind in ERROR_TYPES:
                        counter("port_packet_errors_total", "Packet error counters reported by the switch", values[kind], direction_labels + (("category", kind),))
                    for size in FRAME_SIZE_FIELDS:
                        counter("port_frame_size_packets_total", "Packets by non-cumulative frame size category", values[size], direction_labels + (("frame_size_bytes", size),))

            if not poe_available:
                gauge("poe_power_watts", "Measured per-port PoE power", interface.poe_power_watts, labels)

        if poe_available:
            poe = snapshot.poe
            gauge("poe_budget_watts", "Configured PoE power budget", poe.budget_watts)
            gauge("poe_consumption_watts", "Total PoE power consumption", poe.consumption_watts)
            gauge("poe_remaining_watts", "Remaining PoE power budget", poe.remaining_watts)
            gauge("poe_capacity_watts", "Maximum PoE power budget", poe.capacity_watts)
            gauge("poe_minimum_budget_watts", "Minimum configurable PoE budget", poe.minimum_budget_watts)
            for port in poe.ports:
                labels = (("port", port.index),)
                for metric, description, attribute in (
                    ("poe_power_watts", "Measured per-port PoE power", "power_watts"),
                    ("poe_voltage_volts", "Measured per-port PoE voltage", "voltage_volts"),
                    ("poe_current_amperes", "Measured per-port PoE current", "current_amperes"),
                    ("poe_port_power_limit_watts", "Configured fixed PoE power limit", "power_limit_watts"),
                    ("poe_port_power_limit_auto", "Whether PoE power limit is automatic", "power_limit_auto"),
                    ("poe_port_enabled", "Whether PoE is administratively enabled", "enabled"),
                    ("poe_port_delivery_status", "Firmware PoE delivery status code (0 to 9)", "status"),
                    ("poe_port_priority", "Firmware PoE priority (0 high, 1 middle, 2 low)", "priority"),
                    ("poe_port_class", "Detected IEEE powered-device class", "pd_class"),
                    ("poe_port_fast_enabled", "Whether fast PoE is enabled", "fast_poe"),
                    ("poe_port_perpetual_enabled", "Whether perpetual PoE is enabled", "perpetual_poe"),
                ):
                    gauge(metric, description, getattr(port, attribute), labels)

        yield from families.values()


def create_registry(collector: Collector) -> CollectorRegistry:
    registry = CollectorRegistry()
    registry.register(SwitchMetrics(collector))
    return registry


def render_metrics(registry: CollectorRegistry) -> bytes:
    return generate_latest(registry)
