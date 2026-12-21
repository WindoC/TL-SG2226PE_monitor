"""Entrypoint for the standalone converter."""

import argparse
import logging
import signal
from threading import Event

from .collector import Collector
from .config import Config
from .http import MetricsServer
from .snmp import SnmpServer

LOG = logging.getLogger(__name__)


def main() -> int:
    parser = argparse.ArgumentParser(description="TL-SG2226PE Prometheus and SNMPv2c converter")
    parser.add_argument("--env-file", default=".env", help="Local dotenv file (overrides process environment for specified variables)")
    parser.add_argument("--no-env-file", action="store_true", help="Use runtime environment only")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        config = Config.from_env(None if args.no_env_file else args.env_file)
    except (ValueError, OSError) as exc:
        # Configuration validators include names or expected formats, never secret values.
        LOG.error("Invalid configuration: %s", exc)
        return 2

    stopped = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stopped.set())

    collector = Collector(config)
    http_server = None
    snmp_server = None
    try:
        http_server = MetricsServer(collector)
        snmp_server = SnmpServer(collector)
        collector.start()
        http_server.start()
        snmp_server.start()
        LOG.info("Polling one switch every %g seconds", config.poll_interval)
        stopped.wait()
    except OSError as exc:
        LOG.error("Could not start listening service: %s", exc)
        return 1
    finally:
        if snmp_server is not None:
            snmp_server.stop()
        if http_server is not None:
            http_server.stop()
        collector.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
