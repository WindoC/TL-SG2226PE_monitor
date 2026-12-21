"""Single-owner polling loop and shared, independently expiring snapshots."""

import logging
from dataclasses import dataclass
from threading import Event, Lock, Thread
from time import monotonic, monotonic_ns, time
from typing import Callable, TypeVar

from .client import SwitchClient, SwitchError
from .config import Config
from .model import EstimatedOctets, MainData, Snapshot, SourceHealth
from .parser import ParseError, parse_detail, parse_main, parse_overview, parse_poe

LOG = logging.getLogger(__name__)
T = TypeVar("T")
_OCTET_DIVISOR = 16_000_000_000  # trapezoid average, bits-to-bytes, ns-to-seconds


@dataclass
class _RateAccumulator:
    rx: int = 0
    tx: int = 0
    rx_remainder: int = 0
    tx_remainder: int = 0
    rx_rate: int | None = None
    tx_rate: int | None = None
    timestamp_ns: int | None = None
    discontinuity: int = 0

    def invalidate(self, ticks: int) -> None:
        if self.timestamp_ns is not None:
            self.discontinuity = ticks
        self.timestamp_ns = None
        self.rx_rate = self.tx_rate = None
        self.rx_remainder = self.tx_remainder = 0

    def sample(self, rx: int | None, tx: int | None, timestamp_ns: int, ticks: int, max_age: float) -> EstimatedOctets:
        if rx is None or tx is None:
            self.invalidate(ticks)
            return EstimatedOctets(self.rx, self.tx, self.discontinuity)
        if self.timestamp_ns is not None:
            elapsed = timestamp_ns - self.timestamp_ns
            if 0 < elapsed <= max_age * 1_000_000_000 and self.rx_rate is not None and self.tx_rate is not None:
                rx_increment, self.rx_remainder = divmod((self.rx_rate + rx) * elapsed + self.rx_remainder, _OCTET_DIVISOR)
                tx_increment, self.tx_remainder = divmod((self.tx_rate + tx) * elapsed + self.tx_remainder, _OCTET_DIVISOR)
                self.rx += rx_increment
                self.tx += tx_increment
            else:
                self.invalidate(ticks)
        self.timestamp_ns = timestamp_ns
        self.rx_rate, self.tx_rate = rx, tx
        return EstimatedOctets(self.rx, self.tx, self.discontinuity)


class Collector:
    def __init__(self, config: Config, client: SwitchClient | None = None):
        self.config = config
        self.client = client or SwitchClient(config)
        self._snapshot = Snapshot()
        self._snapshot_lock = Lock()
        self._poll_lock = Lock()
        self._stop = Event()
        self._thread: Thread | None = None
        self._health: dict[str, SourceHealth] = {}
        self._accumulators: dict[int, _RateAccumulator] = {}
        self._device_uptime: int | None = None
        self._raw_counters: dict[int, dict[str, int]] = {}
        self._discontinuities: dict[int, int] = {}
        self._last_changes: dict[int, int] = {}
        self._last_oper: dict[int, bool | None] = {}

    def snapshot(self) -> Snapshot:
        with self._snapshot_lock:
            return self._snapshot

    def _publish(self, snapshot: Snapshot) -> Snapshot:
        with self._snapshot_lock:
            self._snapshot = snapshot
        return snapshot

    def _read(self, source: str, fetch: Callable[[], T], retry: bool = False) -> T | None:
        start = monotonic()
        attempts = 2 if retry else 1
        for attempt in range(attempts):
            try:
                result = fetch()
                now = monotonic()
                self._health[source] = SourceHealth(True, time(), now, now - start)
                return result
            except (SwitchError, ParseError) as exc:
                LOG.warning("Collection failed for %s: %s", source, exc)
                if isinstance(exc, ParseError):
                    # A schema mismatch will not be fixed by repeating the same read.
                    break
                if attempt + 1 < attempts and self._stop.wait(1):
                    break
        previous = self._health.get(source, SourceHealth())
        self._health[source] = SourceHealth(False, previous.last_success, previous.last_success_monotonic, monotonic() - start)
        return None

    def _mark_down(self, source: str) -> None:
        previous = self._health.get(source, SourceHealth())
        self._health[source] = SourceHealth(False, previous.last_success, previous.last_success_monotonic)

    def _invalidate_rates(self, ticks: int) -> None:
        for index, accumulator in self._accumulators.items():
            if accumulator.timestamp_ns is not None:
                self._discontinuities[index] = ticks
            accumulator.invalidate(ticks)

    def _octets(self, main: MainData, sample_ns: int, ticks: int) -> dict[int, EstimatedOctets]:
        if self._device_uptime is not None and main.device.uptime < self._device_uptime:
            self._invalidate_rates(ticks)
            for index, accumulator in self._accumulators.items():
                # The physical switch's uptime epoch has changed, even if a port was already stale.
                accumulator.discontinuity = ticks
                self._discontinuities[index] = ticks
            self._raw_counters.clear()
            self._last_changes.clear()
            self._last_oper.clear()
        self._device_uptime = main.device.uptime
        result = {}
        for interface in main.interfaces:
            index = interface.index
            if index not in self._accumulators:
                # Stateless converter restart resets the synthetic octets independently of switch uptime.
                self._accumulators[index] = _RateAccumulator(discontinuity=ticks)
                self._discontinuities[index] = ticks
            accumulator = self._accumulators[index]
            previous_discontinuity = accumulator.discontinuity
            value = accumulator.sample(interface.rx_bps, interface.tx_bps, sample_ns, ticks, self.config.snapshot_max_age)
            if value.discontinuity_ticks != previous_discontinuity:
                self._discontinuities[index] = value.discontinuity_ticks
            result[index] = value
            if index in self._last_oper and self._last_oper[index] != interface.oper_up:
                self._last_changes[index] = ticks
            self._last_oper[index] = interface.oper_up
        return result

    def _track_raw_counters(self, index: int, observed: dict[str, int], ticks: int) -> None:
        previous = self._raw_counters.setdefault(index, {})
        if any(key in previous and value < previous[key] for key, value in observed.items()):
            self._discontinuities[index] = ticks
        previous.update(observed)

    def poll_once(self) -> Snapshot:
        with self._poll_lock:
            main = self._read("main", lambda: parse_main(self.client.get("/MainRpm.htm")), retry=True)
            if main is None:
                self._invalidate_rates(self.snapshot().switch_uptime_ticks())
                for source in ("overview", "poe", *(f"detail_{i}" for i in range(1, 27))):
                    self._mark_down(source)
                return self._publish(Snapshot(health=dict(self._health)))

            now_ns = monotonic_ns()
            ticks = (main.device.uptime * 100) % (2**32)
            count = len(main.interfaces)
            octets = self._octets(main, now_ns, ticks)
            overview = self._read("overview", lambda: parse_overview(self.client.get("/PortStatisticsRpm.htm"), count), retry=True)
            if overview:
                for index, stats in enumerate(overview, 1):
                    self._track_raw_counters(index, {"overview_rx_good": stats.rx_good, "overview_rx_bad": stats.rx_bad, "overview_tx_good": stats.tx_good, "overview_tx_bad": stats.tx_bad}, ticks)
            poe = self._read("poe", lambda: parse_poe(self.client.get("/PoeConfigRpm.htm")), retry=True)
            details = {}
            for index in range(1, count + 1):
                source = f"detail_{index}"
                if self._stop.is_set() or not self._health["main"].fresh(self.config.snapshot_max_age, monotonic()):
                    self._mark_down(source)
                    continue
                detail = self._read(
                    source, lambda: parse_detail(self.client.get("/PortStatisticsAllRpm.htm", detail_port=index - 1)),
                    retry=True,
                )
                if detail is not None:
                    details[index] = detail
                    counters = {f"rx_{name}": value for name, value in detail.rx.items()}
                    counters.update({f"tx_{name}": value for name, value in detail.tx.items()})
                    self._track_raw_counters(index, counters, ticks)
            snapshot = Snapshot(
                main=main, overview=overview, details=details, poe=poe, octets=octets,
                health=dict(self._health), discontinuities=dict(self._discontinuities),
                last_changes=dict(self._last_changes),
            )
            LOG.info("Collected %s interfaces, %s detailed interfaces, PoE %s", count, len(details), "available" if poe else "unavailable")
            return self._publish(snapshot)

    def _run(self) -> None:
        while not self._stop.is_set():
            start = monotonic()
            try:
                self.poll_once()
            except Exception:
                # Unexpected programming/firmware errors must not leave stale data advertised.
                LOG.exception("Unexpected collector failure")
                self._invalidate_rates(self.snapshot().switch_uptime_ticks())
                self._mark_down("main")
                self._publish(Snapshot(health=dict(self._health)))
            self._stop.wait(max(0, self.config.poll_interval - (monotonic() - start)))

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("Collector already started")
        self._thread = Thread(target=self._run, name="switch-collector", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self.config.http_timeout * 3 + 2)
        self.client.close()
