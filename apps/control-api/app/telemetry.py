"""Control API 与维护 Worker 的进程指标；不包含租户、工单或设备标识。"""

from __future__ import annotations

import time
from typing import Any

from fastapi import Response
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    ProcessCollector,
    generate_latest,
    start_http_server,
)

METRICS = CollectorRegistry()
ProcessCollector(registry=METRICS)
REQUESTS = Counter("control_http_requests_total", "Completed HTTP requests", ["method", "route", "status"],
                   registry=METRICS)
DURATION = Histogram("control_http_request_duration_seconds", "HTTP response duration", ["method", "route"],
                     registry=METRICS)
CONNECTIONS = Gauge("control_device_connections", "Local device WebSocket connections", registry=METRICS)
ROUTING = Gauge("control_device_routing_ready", "Local device router readiness", registry=METRICS)
DRAINING = Gauge("control_process_draining", "Local API drain state", registry=METRICS)


class HTTPMetricsMiddleware:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["path"] == "/metrics":
            await self.app(scope, receive, send)
            return
        status = 500
        started = time.monotonic()

        async def observed(message: dict) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, observed)
        finally:
            route = getattr(scope.get("route"), "path", "unmatched")
            REQUESTS.labels(scope["method"], route, str(status)).inc()
            DURATION.labels(scope["method"], route).observe(time.monotonic() - started)


async def api_metrics() -> Response:
    from .registry import registry

    CONNECTIONS.set(len(registry.online_devices()))
    ROUTING.set(int(await registry.routing_ready()))
    DRAINING.set(int(registry.draining))
    return Response(generate_latest(METRICS), media_type=CONTENT_TYPE_LATEST)


class WorkerTelemetry:
    def __init__(self, worker: str, interval: float, *, registry: CollectorRegistry | None = None) -> None:
        if registry is None:
            registry = CollectorRegistry()
            ProcessCollector(registry=registry)
        self.worker = worker
        self.cycles = Counter("control_worker_cycles_total", "Worker cycles", ["worker", "status"], registry=registry)
        self.items = Counter("control_worker_items_total", "Worker batch counts", ["worker", "operation"],
                             registry=registry)
        self.success = Gauge("control_worker_last_success_timestamp_seconds", "Last fully successful worker batch",
                             ["worker"], registry=registry).labels(worker)
        self.completed = Gauge("control_worker_last_completed_timestamp_seconds", "Last completed worker batch",
                               ["worker"], registry=registry).labels(worker)
        Gauge("control_worker_interval_seconds", "Worker polling interval", ["worker"],
              registry=registry).labels(worker).set(interval)
        self.registry = registry

    def serve(self, port: int) -> None:
        if port:
            start_http_server(port, addr="0.0.0.0", registry=self.registry)

    def record(self, stats: dict[str, int]) -> None:
        self.completed.set(time.time())
        failed = any(value for key, value in stats.items() if key == "failed" or key.endswith("_failed"))
        self.cycles.labels(self.worker, "error" if failed else "success").inc()
        if not failed:
            self.success.set(time.time())
        for operation, value in stats.items():
            self.items.labels(self.worker, operation).inc(value)

    def error(self) -> None:
        self.cycles.labels(self.worker, "error").inc()
