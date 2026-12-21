"""Normalized data shared between the collector and both monitoring protocols."""

from dataclasses import dataclass, field
from time import monotonic


@dataclass(frozen=True)
class Device:
    model: str
    firmware: str
    mac: str
    ip: str
    uptime: int
    name: str = ""
    netmask: str = ""
    gateway: str = ""
    dns: str = ""
    dhcp_enabled: bool | None = None
    dns_enabled: bool | None = None


@dataclass(frozen=True)
class Interface:
    index: int
    sfp: bool
    admin_up: bool | None
    oper_up: bool | None
    speed_bps: int | None
    configured_speed_bps: int | None
    full_duplex: bool | None
    rx_bps: int | None
    tx_bps: int | None
    flow_control_configured: bool | None = None
    flow_control_active: bool | None = None
    uplink: bool | None = None
    poe_power_watts: float | None = None
    autoneg: bool | None = None

    @property
    def name(self) -> str:
        return f"Port {self.index}"


@dataclass(frozen=True)
class MainData:
    device: Device
    interfaces: tuple[Interface, ...]


@dataclass(frozen=True)
class Overview:
    tx_good: int
    tx_bad: int
    rx_good: int
    rx_bad: int


@dataclass(frozen=True)
class PacketDetail:
    rx: dict[str, int]
    tx: dict[str, int]


@dataclass(frozen=True)
class PoePort:
    index: int
    enabled: bool | None
    status: int | None
    priority: int | None
    pd_class: int | None
    power_watts: float | None
    current_amperes: float | None
    voltage_volts: float | None
    power_limit_watts: float | None
    power_limit_auto: bool | None = None
    fast_poe: bool | None = None
    perpetual_poe: bool | None = None


@dataclass(frozen=True)
class PoeData:
    budget_watts: float | None
    consumption_watts: float | None
    remaining_watts: float | None
    ports: tuple[PoePort, ...]
    capacity_watts: float | None = None
    minimum_budget_watts: float | None = None


@dataclass(frozen=True)
class EstimatedOctets:
    rx: int = 0
    tx: int = 0
    discontinuity_ticks: int = 0


@dataclass(frozen=True)
class SourceHealth:
    up: bool = False
    last_success: float | None = None  # wall-clock timestamp for metrics
    last_success_monotonic: float | None = None
    duration_seconds: float = 0

    def fresh(self, max_age: float, now: float) -> bool:
        return self.up and self.last_success_monotonic is not None and now - self.last_success_monotonic <= max_age


@dataclass(frozen=True)
class Snapshot:
    main: MainData | None = None
    overview: tuple[Overview, ...] | None = None
    details: dict[int, PacketDetail] = field(default_factory=dict)
    poe: PoeData | None = None
    octets: dict[int, EstimatedOctets] = field(default_factory=dict)
    health: dict[str, SourceHealth] = field(default_factory=dict)
    discontinuities: dict[int, int] = field(default_factory=dict)
    last_changes: dict[int, int] = field(default_factory=dict)

    def fresh(self, source: str, max_age: float, now: float | None = None) -> bool:
        status = self.health.get(source)
        return status is not None and status.fresh(max_age, monotonic() if now is None else now)

    def available(self, max_age: float, now: float | None = None) -> bool:
        return self.main is not None and self.fresh("main", max_age, now)

    def switch_uptime_ticks(self, now: float | None = None) -> int:
        """Physical device uptime in SNMP TimeTicks, advanced since the main-page read."""
        if self.main is None:
            return 0
        status = self.health.get("main")
        sampled_at = status.last_success_monotonic if status else None
        elapsed = 0 if sampled_at is None else max(0, (monotonic() if now is None else now) - sampled_at)
        return int(self.main.device.uptime * 100 + elapsed * 100) % (2**32)
