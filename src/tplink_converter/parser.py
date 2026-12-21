"""Parse the verified firmware JavaScript literals without executing JavaScript."""

import re
from collections.abc import Mapping

import json5

from .model import Device, Interface, MainData, Overview, PacketDetail, PoeData, PoePort


class ParseError(ValueError):
    pass


def literal(html: str, name: str):
    match = re.search(rf"\bvar\s+{re.escape(name)}\s*=\s*", html)
    if not match:
        raise ParseError(f"Missing firmware variable {name}")
    try:
        return json5.loads(html, start=match.end(), consume_trailing=False, allow_duplicate_keys=False)
    except ValueError:
        # The source may contain device information. Never log the parser's input.
        raise ParseError(f"Invalid literal for {name}") from None


def object_literal(html: str, name: str) -> Mapping:
    value = literal(html, name)
    if not isinstance(value, dict):
        raise ParseError(f"Unexpected object for {name}")
    return value


def number(value, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ParseError(f"Invalid unsigned integer in {name}")
    return value


def array(data: Mapping, name: str, count: int) -> list[int]:
    value = data.get(name)
    if not isinstance(value, list) or len(value) < count:
        raise ParseError(f"Short or missing array {name}")
    return [number(item, name) for item in value[:count]]


def text(data: Mapping, key: str, *, required: bool = False) -> str:
    value = data.get(key, "")
    if isinstance(value, list) and len(value) == 1:
        value = value[0]
    if not isinstance(value, str) or (required and not value):
        raise ParseError(f"Invalid text in {key}")
    return value


def flag(value: int | None) -> bool | None:
    return {0: False, 1: True}.get(value)


_SPEED = {0: 0, 2: 10_000_000, 3: 10_000_000, 4: 100_000_000, 5: 100_000_000, 6: 1_000_000_000}
_DUPLEX = {2: False, 3: True, 4: False, 5: True, 6: True}


def parse_uptime(value: str) -> int:
    match = re.fullmatch(r"\s*(\d+)\s*day(?:s)?\s*-\s*(\d+)\s*hour(?:s)?\s*-\s*(\d+)\s*min(?:s)?\s*-\s*(\d+)\s*sec(?:s)?\s*", value, re.I)
    if not match:
        raise ParseError("Unrecognized device uptime format")
    days, hours, minutes, seconds = map(int, match.groups())
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def parse_main(html: str) -> MainData:
    info = object_literal(html, "info_ds")
    count = number(literal(html, "max_port_num"), "max_port_num")
    sfp_count = number(literal(html, "max_sfp_port_num"), "max_sfp_port_num")
    if count != 26 or sfp_count != 2:
        raise ParseError("Unexpected port layout for TL-SG2226PE")
    ports = object_literal(html, "port_info")
    arrays = {name: array(ports, name, count) for name in (
        "state", "spd_cfg", "spd_act", "fc_cfg", "fc_act", "port_type", "is_uplink", "rx_rate", "tx_rate",
    )}
    poe = object_literal(html, "poeCfg")
    poe_count = number(poe.get("poePortNum"), "poePortNum")
    if poe_count != 24:
        raise ParseError("Unexpected PoE port count")
    powers = array(poe, "power", poe_count)
    model = text(info, "hardwareStr", required=True)
    device = Device(
        model=model, firmware=text(info, "firmwareStr", required=True), mac=text(info, "macStr"),
        ip=text(info, "ipStr"), uptime=parse_uptime(text(info, "workTime", required=True)),
        name=text(info, "descriStr"), netmask=text(info, "netmaskStr"), gateway=text(info, "gatewayStr"),
        dns=text(info, "dnsStr"), dhcp_enabled=flag(info.get("dhcpEnable")), dns_enabled=flag(info.get("dnsEnable")),
    )
    interfaces = []
    for i in range(count):
        speed = _SPEED.get(arrays["spd_act"][i])
        configured = _SPEED.get(arrays["spd_cfg"][i])
        interfaces.append(Interface(
            index=i + 1, sfp=arrays["port_type"][i] == 1, admin_up=flag(arrays["state"][i]),
            oper_up=None if speed is None else speed > 0, speed_bps=speed,
            configured_speed_bps=configured if configured else None,
            full_duplex=_DUPLEX.get(arrays["spd_act"][i]),
            rx_bps=arrays["rx_rate"][i] * 1000, tx_bps=arrays["tx_rate"][i] * 1000,
            flow_control_configured=flag(arrays["fc_cfg"][i]), flow_control_active=flag(arrays["fc_act"][i]),
            uplink=flag(arrays["is_uplink"][i]), poe_power_watts=powers[i] / 10 if i < poe_count else None,
            autoneg=arrays["spd_cfg"][i] == 1,
        ))
    return MainData(device, tuple(interfaces))


def parse_overview(html: str, count: int) -> tuple[Overview, ...]:
    if number(literal(html, "max_port_num"), "max_port_num") != count:
        raise ParseError("Overview port count differs from home page")
    raw = array(object_literal(html, "all_info"), "pkts", count * 4)
    return tuple(Overview(*raw[i:i + 4]) for i in range(0, len(raw), 4))


DETAIL_FIELDS = (
    "unicast", "multicast", "broadcast", "64", "65-127", "128-255", "256-511", "512-1023", "1024-1518",
    "pause", "undersize", "oversize", "crc", "fragment", "jabber", "collision",
)
FRAME_SIZE_FIELDS = DETAIL_FIELDS[3:9]
PACKET_TYPES = DETAIL_FIELDS[:3] + ("pause",)
ERROR_TYPES = DETAIL_FIELDS[10:]


def parse_detail(html: str) -> PacketDetail:
    values = {name: literal(html, name) for name in ("pkts_rx_info", "pkts_tx_info")}
    rx = dict(zip(DETAIL_FIELDS, array(values, "pkts_rx_info", len(DETAIL_FIELDS))))
    tx = dict(zip(DETAIL_FIELDS, array(values, "pkts_tx_info", len(DETAIL_FIELDS))))
    return PacketDetail(rx, tx)


POE_CLASSES = {330: 0, 40: 1, 70: 2, 154: 3, 300: 4}


def parse_poe(html: str) -> PoeData:
    count = number(literal(html, "poe_port_num"), "poe_port_num")
    if count != 24:
        raise ParseError("Unexpected PoE port count")
    global_data = object_literal(html, "globalConfig")
    raw = object_literal(html, "portConfig")
    fields = {name: array(raw, name, count) for name in (
        "state", "priority", "powerlimit", "power", "current", "voltage", "pdclass", "powerstatus", "fastpoe", "pptlpoe",
    )}
    ports = []
    for i in range(count):
        auto = fields["powerlimit"][i] == 330
        priority = fields["priority"][i]
        status = fields["powerstatus"][i]
        ports.append(PoePort(
            index=i + 1, enabled=flag(fields["state"][i]),
            status=status if status <= 9 else None,
            priority=priority if priority <= 2 else None,
            pd_class=POE_CLASSES.get(fields["pdclass"][i]),
            power_watts=fields["power"][i] / 10,
            current_amperes=fields["current"][i] / 1000,
            voltage_volts=fields["voltage"][i] / 10,
            power_limit_watts=None if auto else fields["powerlimit"][i] / 10,
            power_limit_auto=auto,
            fast_poe=flag(fields["fastpoe"][i]), perpetual_poe=flag(fields["pptlpoe"][i]),
        ))
    return PoeData(
        budget_watts=number(global_data.get("system_power_limit"), "system_power_limit") / 10,
        consumption_watts=number(global_data.get("system_power_consumption"), "system_power_consumption") / 10,
        remaining_watts=number(global_data.get("system_power_remain"), "system_power_remain") / 10,
        ports=tuple(ports),
        capacity_watts=number(global_data.get("system_power_limit_max"), "system_power_limit_max") / 10,
        minimum_budget_watts=number(global_data.get("system_power_limit_min"), "system_power_limit_min") / 10,
    )
