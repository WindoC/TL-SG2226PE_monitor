"""Small HTTP server for Prometheus exposition and Kubernetes probes."""

import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import urlsplit

from prometheus_client import CONTENT_TYPE_LATEST

from .collector import Collector
from .prometheus import create_registry, render_metrics

LOG = logging.getLogger(__name__)


class _Handler(BaseHTTPRequestHandler):
    def _response(self, head_only=False):
        path = urlsplit(self.path).path
        if path == "/metrics":
            payload = render_metrics(self.server.registry)
            content_type, status = CONTENT_TYPE_LATEST, 200
        elif path == "/healthz":
            payload, content_type, status = b"ok\n", "text/plain; charset=utf-8", 200
        elif path == "/readyz":
            ready = self.server.collector.snapshot().available(self.server.collector.config.snapshot_max_age)
            payload = b"ready\n" if ready else b"switch unavailable\n"
            content_type, status = "text/plain; charset=utf-8", 200 if ready else 503
        else:
            payload, content_type, status = b"not found\n", "text/plain; charset=utf-8", 404
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if not head_only:
            self.wfile.write(payload)

    def do_GET(self):
        self._response()

    def do_HEAD(self):
        self._response(head_only=True)

    def log_message(self, format, *args):
        # Normal monitoring polls are frequent and should not flood service logs.
        return


class MetricsServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, collector: Collector):
        super().__init__((collector.config.http_host, collector.config.http_port), _Handler)
        self.collector = collector
        self.registry = create_registry(collector)
        self.thread: Thread | None = None

    def start(self):
        self.thread = Thread(target=self.serve_forever, name="metrics-http", daemon=True)
        self.thread.start()
        LOG.info("Prometheus exporter listening on TCP %s", self.server_address[1])

    def stop(self):
        if self.thread is not None:
            self.shutdown()
            self.thread.join()
        self.server_close()
