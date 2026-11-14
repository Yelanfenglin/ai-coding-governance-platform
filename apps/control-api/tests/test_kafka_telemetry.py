"""K5 进程内指标：Prometheus exposition 文本（纯内存）。"""

from __future__ import annotations

from app.kafka import telemetry


def test_render_emits_counters_and_summaries() -> None:
    telemetry.reset()
    telemetry.seed("kafka_events_handled_total", group="g", outcome="applied")
    telemetry.inc("kafka_events_handled_total", group="g", outcome="applied")
    telemetry.inc("kafka_events_handled_total", 2, group="g", outcome="dead")
    telemetry.observe("kafka_event_handle_seconds", 0.5, group="g")
    telemetry.observe("kafka_event_handle_seconds", 0.25, group="g")

    text = telemetry.render()
    try:
        assert "# TYPE kafka_events_handled_total counter" in text
        assert 'kafka_events_handled_total{group="g",outcome="applied"} 1' in text
        assert 'kafka_events_handled_total{group="g",outcome="dead"} 2' in text
        assert "# TYPE kafka_event_handle_seconds summary" in text
        assert 'kafka_event_handle_seconds_sum{group="g"} 0.750000' in text
        assert 'kafka_event_handle_seconds_count{group="g"} 2' in text
    finally:
        telemetry.reset()


def test_seed_keeps_zero_series_visible() -> None:
    telemetry.reset()
    telemetry.seed("kafka_relay_publish_total", result="ok")
    text = telemetry.render()
    try:
        assert 'kafka_relay_publish_total{result="ok"} 0' in text
    finally:
        telemetry.reset()


def test_http_server_disabled_for_zero_port() -> None:
    assert telemetry.start_http(0) is None
