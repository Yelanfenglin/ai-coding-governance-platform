from __future__ import annotations

from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from prometheus_client import CollectorRegistry
from prometheus_client.parser import text_string_to_metric_families

from app.telemetry import METRICS, HTTPMetricsMiddleware, WorkerTelemetry


def test_http_metrics_use_route_template_instead_of_resource_id() -> None:
    app = FastAPI()
    app.add_middleware(HTTPMetricsMiddleware)

    @app.get("/metrics-check/{resource}")
    async def endpoint(resource: str):
        return {"ok": True}

    identifier = str(uuid4())
    with TestClient(app) as client:
        assert client.get("/metrics-check/" + identifier).status_code == 200
        assert client.get("/unregistered/" + identifier).status_code == 404
    samples = [s for family in METRICS.collect() for s in family.samples if s.name == "control_http_requests_total"]
    assert any(s.labels["route"] == "/metrics-check/{resource}" and s.labels["status"] == "200" for s in samples)
    assert any(s.labels["route"] == "unmatched" and s.labels["status"] == "404" for s in samples)
    assert not any(identifier in str(s.labels) for s in samples)


def test_partial_worker_failure_is_not_marked_successful() -> None:
    registry = CollectorRegistry()
    worker = WorkerTelemetry("retention", 5, registry=registry)
    worker.record({"purged": 2, "failed": 1})
    assert registry.get_sample_value("control_worker_last_success_timestamp_seconds", {"worker": "retention"}) == 0
    assert registry.get_sample_value("control_worker_cycles_total", {"worker": "retention", "status": "error"}) == 1
    assert registry.get_sample_value("control_worker_items_total", {"worker": "retention", "operation": "purged"}) == 2
    worker.record({"purged": 1, "failed": 0})
    assert registry.get_sample_value("control_worker_last_success_timestamp_seconds", {"worker": "retention"}) > 0


def test_worker_registry_does_not_export_api_default_state() -> None:
    worker = WorkerTelemetry("reconcile", 5)
    names = {s.name for family in worker.registry.collect() for s in family.samples}
    assert "control_worker_interval_seconds" in names
    assert "control_device_routing_ready" not in names
    assert "control_device_connections" not in names


def test_metrics_endpoint_exposes_router_and_drain_state_without_database() -> None:
    from app.main import app

    with TestClient(app) as client:
        response = client.get("/metrics")
    assert response.status_code == 200
    families = {f.name: f for f in text_string_to_metric_families(response.text)}
    assert families["control_device_routing_ready"].samples[0].value == 1
    assert families["control_process_draining"].samples[0].value == 0
