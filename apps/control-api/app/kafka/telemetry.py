"""K5 进程内指标：Prometheus 文本格式 + 极简 HTTP 端点。

Relay 与两个消费者各自暴露 `/metrics`（默认端口由 `CONTROL_KAFKA_METRICS_PORT` 指定，
0 表示关闭），Prometheus 抓取后即可在 Grafana 上看板；本仓库不引入 Prometheus 依赖，
只输出标准 exposition 文本。

指标集合（计划 §8 的最小集合）：

- `kafka_events_handled_total{group,outcome}`：applied / duplicate / dead；
- `kafka_event_handle_seconds{group}`（sum/count）：单条处理耗时；
- `kafka_offset_commits_total{group}`、`kafka_consumer_paused_total{group}`；
- `kafka_rebalances_total{group}`：分区分配/撤销次数；
- `kafka_relay_publish_total{result}` 与 `kafka_relay_publish_seconds{result}`：发布结果与耗时。

Outbox 年龄、lag、死信与投影对账仍由 `app/kafka/metrics.py` 从 PG/Kafka 读取（那是
跨进程的权威口径），两者互补：一个看进程内部，一个看系统状态。
"""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

_LOCK = threading.Lock()
_COUNTERS: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
_SUMS: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
_COUNTS: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
_HELP = {
    "kafka_events_handled_total": ("counter", "Events handled by the consumer, by outcome"),
    "kafka_event_handle_seconds": ("summary", "Per-event handling time in seconds"),
    "kafka_offset_commits_total": ("counter", "Offset commits performed"),
    "kafka_consumer_paused_total": ("counter", "Polls that paused a partition after a failure"),
    "kafka_rebalances_total": ("counter", "Partition assignment/revocation events"),
    "kafka_relay_publish_total": ("counter", "Outbox publishes by result"),
    "kafka_relay_publish_seconds": ("summary", "Outbox publish time in seconds"),
}


def _key(name: str, labels: dict[str, str]) -> tuple[str, tuple[tuple[str, str], ...]]:
    return name, tuple(sorted(labels.items()))


def inc(name: str, amount: float = 1.0, **labels: str) -> None:
    with _LOCK:
        key = _key(name, labels)
        _COUNTERS[key] = _COUNTERS.get(key, 0.0) + amount


def seed(name: str, **labels: str) -> None:
    """把计数器预置为 0：没有流量时 Prometheus 也有序列，面板显示 0 而不是 No data。"""
    with _LOCK:
        _COUNTERS.setdefault(_key(name, labels), 0.0)


def observe(name: str, seconds: float, **labels: str) -> None:
    key = _key(name, labels)
    with _LOCK:
        _SUMS[key] = _SUMS.get(key, 0.0) + max(0.0, float(seconds))
        _COUNTS[key] = _COUNTS.get(key, 0.0) + 1.0


def reset() -> None:
    """单测用。"""
    with _LOCK:
        _COUNTERS.clear()
        _SUMS.clear()
        _COUNTS.clear()


def _fmt_labels(labels: tuple[tuple[str, str], ...]) -> str:
    if not labels:
        return ""
    body = ",".join(f'{k}="{v}"' for k, v in labels)
    return "{" + body + "}"


def render() -> str:
    """Prometheus exposition 文本（稳定排序，便于 diff）。"""
    with _LOCK:
        counters = dict(_COUNTERS)
        sums = dict(_SUMS)
        counts = dict(_COUNTS)

    lines: list[str] = []
    for name in sorted({key[0] for key in (*counters, *sums)}):
        kind, help_text = _HELP.get(name, ("counter", name))
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {kind}")
        if name in {key[0] for key in sums}:
            for (metric, labels), value in sorted(sums.items()):
                if metric != name:
                    continue
                lines.append(f"{name}_sum{_fmt_labels(labels)} {value:.6f}")
            for (metric, labels), value in sorted(counts.items()):
                if metric != name:
                    continue
                lines.append(f"{name}_count{_fmt_labels(labels)} {value:.0f}")
        for (metric, labels), value in sorted(counters.items()):
            if metric != name or name in {key[0] for key in sums}:
                continue
            lines.append(f"{name}{_fmt_labels(labels)} {value:.0f}")
    return "\n".join(lines) + "\n"


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - stdlib 接口
        if self.path.split("?")[0] not in ("/metrics", "/"):
            self.send_response(404)
            self.end_headers()
            return
        body = render().encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: Any) -> None:  # 静默
        return


def start_http(port: int) -> ThreadingHTTPServer | None:
    """在后台线程启动 `/metrics`；port<=0 时返回 None。"""
    if port <= 0:
        return None
    server = ThreadingHTTPServer(("0.0.0.0", int(port)), _Handler)
    thread = threading.Thread(target=server.serve_forever, name="metrics-http", daemon=True)
    thread.start()
    return server
