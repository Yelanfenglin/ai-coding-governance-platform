"""K5 负载实验：按目标速率产生 1000 个工单，测量发布/端到端延迟、追平时间与资源占用。

指标口径：

- 发布延迟 = `outbox_events.updated_at(done) - created_at`（Relay 从入队到 Broker ACK）；
- 端到端延迟 = `ticket_activity.created_at - domain_events.created_at`（事件入队到活动投影落库）；
- 追平时间 = 最后一个工单创建完成 → 两组 lag 归零且投影等于源事件数；
- 资源占用 = 实验容器 `docker stats --no-stream` 快照（CPU% / 内存）。

用法：`python scripts/verify_kafka_k5_load.py --tickets 1000 --rate 50`
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import subprocess
import threading
import time
import uuid
from urllib import error, request

PASSWORD = "Kafka-k5l-verify#2026"
COMPOSE_ROOT = "infra/kafka/compose.yaml"
PROJECT = "governance-kafka-lab"
STATS_GROUP = "lab-ticket-stats-v1"
ACTIVITY_GROUP = "lab-ticket-activity-v1"


def _psql(args, sql: str) -> str:
    cmd = ["docker", "exec", "-i", args.pg_container, "psql", "-U", args.db_user,
           "-d", args.db, "-v", "ON_ERROR_STOP=1", "-At"]
    result = subprocess.run(cmd, input=sql, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=300)
    if result.returncode:
        raise RuntimeError((result.stdout + result.stderr)[-1200:])
    return result.stdout.strip()


def _wipe(args, statements: list[str]) -> None:
    for statement in statements:
        subprocess.run(
            ["docker", "exec", "-i", args.pg_container, "psql", "-U", args.db_user,
             "-d", args.db, "-q", "-c", statement],
            capture_output=True, text=True, timeout=120,
        )


#: 故障注入延迟（毫秒），仅边界实验用；正常负载保持 0。
_DELAY_ENV: dict[str, str] = {"KAFKA_HANDLER_DELAY_MS": "0"}


def _compose(args, *extra: str) -> subprocess.CompletedProcess:
    cmd = ["docker", "compose", "-p", PROJECT, "-f", COMPOSE_ROOT, *extra]
    return subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=300,
                          env={**os.environ, **_DELAY_ENV})


def _metrics(args) -> dict:
    result = subprocess.run(
        ["docker", "exec", args.api_container, "python", "-m", "app.kafka.metrics"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
    if result.returncode:
        raise RuntimeError((result.stdout + result.stderr)[-800:])
    return json.loads(result.stdout)


def _lag(report: dict, group_id: str) -> int:
    for consumer in report.get("consumers", []):
        if consumer.get("group_id") == group_id:
            return int(consumer.get("total", 0))
    return -1


def _scrape(args, service: str, port: int) -> str:
    result = subprocess.run(
        ["docker", "exec", args.api_container, "python", "-c",
         "import urllib.request;"
         f"print(urllib.request.urlopen('http://{service}:{port}/metrics',"
         "timeout=5).read().decode())"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    return result.stdout


def _applied(args, service: str, port: int) -> int:
    """该进程累计 applied 数（每个消费组各一个进程）。"""
    total = 0
    for line in _scrape(args, service, port).splitlines():
        if line.startswith("kafka_events_handled_total") and 'outcome="applied"' in line:
            try:
                total += int(float(line.rsplit(" ", 1)[1]))
            except (IndexError, ValueError):
                continue
    return total


def _memory_mib(text: str) -> float:
    """`docker stats` 的 `168.4MiB / 7.6GiB` 取左半部分并换算成 MiB。"""
    value = text.split("/")[0].strip()
    for unit, factor in (("GiB", 1024.0), ("MiB", 1.0), ("KiB", 1 / 1024)):
        if value.endswith(unit):
            try:
                return round(float(value[: -len(unit)]) * factor, 1)
            except ValueError:
                return 0.0
    return 0.0


class _PeakSampler:
    """生产期内的周期采样：只做前后两次快照无法支撑「峰值」的说法。

    `request_stop()` 只发信号（不阻塞），`wait()` 才 join —— 这样 `t1` 之后可以先发停止信号
    就立刻进入追平观测，不会因为等 `docker stats` 而推迟观测起点。
    """

    def __init__(self, interval: float = 3.0) -> None:
        self._interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._sample_times: list[float] = []
        self._started_at = 0.0
        self._stopped_at = 0.0
        self._peak: dict[str, dict[str, float]] = {}

    def start(self) -> None:
        self._started_at = time.time()
        self._thread = threading.Thread(target=self._run, name="stats-sampler", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            for row in _resources():
                try:
                    cpu = float(row["cpu_percent"].rstrip("%") or 0)
                except ValueError:
                    cpu = 0.0
                entry = self._peak.setdefault(
                    row["container"], {"cpu_percent": 0.0, "memory_mib": 0.0})
                entry["cpu_percent"] = max(entry["cpu_percent"], cpu)
                entry["memory_mib"] = max(entry["memory_mib"], _memory_mib(row["memory"]))
            self._sample_times.append(time.time())
            self._stop.wait(self._interval)

    def request_stop(self) -> None:
        self._stopped_at = time.time()
        self._stop.set()

    def wait(self, timeout: float = 20.0) -> dict:
        if self._thread is not None:
            self._thread.join(timeout=timeout)
        return self.result()

    def result(self) -> dict:
        return {
            "samples": len(self._sample_times),
            "interval_seconds": self._interval,
            # 采样窗口 = 生产期（start → t1 发停止信号处），不含尾部追平。
            "window_seconds": round(self._stopped_at - self._started_at, 2)
            if self._started_at and self._stopped_at else None,
            "peak": self._peak,
        }


def _processed_counts(args, team: str) -> tuple[dict[str, int], float]:
    """一次查询取两组的处理条数，并返回观测时刻（请求期中点）。"""
    started = time.time()
    values = _psql(args, (
        "select (select count(*) from control.processed_events p "
        f"  where p.consumer_id='{STATS_GROUP}' and p.event_id in "
        f"    (select event_id from control.domain_events where team_id='{team}')), "
        "       (select count(*) from control.processed_events p "
        f"  where p.consumer_id='{ACTIVITY_GROUP}' and p.event_id in "
        f"    (select event_id from control.domain_events where team_id='{team}'))"
    )).split("|")
    observed_at = (started + time.time()) / 2
    return {"stats": int(values[0]), "activity": int(values[1])}, observed_at


def _db_settle_seconds(args, team: str, t1_epoch: float) -> float | None:
    """独立口径：最后一条收件记录的写入时刻（DB 时钟）相对 t1 的偏移。

    用于交叉验证尾部区间是否覆盖真实追平时刻，不参与区间本身的计算。
    """
    value = _psql(args, (
        "select extract(epoch from max(p.processed_at)) from control.processed_events p "
        f"where p.consumer_id in ('{STATS_GROUP}','{ACTIVITY_GROUP}') and p.event_id in "
        f"  (select event_id from control.domain_events where team_id='{team}')"))
    if not value:
        return None
    return round(float(value) - t1_epoch, 2)


def _settle_state(args, team: str) -> dict:
    """用 PG 单条语句判断是否追平（比启动 metrics CLI 快一个数量级）。"""
    values = _psql(args, (
        "select "
        "(select count(*) from control.domain_events "
        f"  where team_id='{team}') "
        "- (select count(*) from control.processed_events p "
        f"   where p.consumer_id='{STATS_GROUP}' and p.event_id in "
        f"     (select event_id from control.domain_events where team_id='{team}')), "
        "(select count(*) from control.domain_events "
        f"  where team_id='{team}') "
        "- (select count(*) from control.processed_events p "
        f"   where p.consumer_id='{ACTIVITY_GROUP}' and p.event_id in "
        f"     (select event_id from control.domain_events where team_id='{team}')), "
        "(select count(*) from control.outbox_events "
        f"  where team_id='{team}' and state in ('pending','processing'))"
    )).split("|")
    stats_pending, activity_pending, outbox_pending = (int(v) for v in values)
    return {
        "stats_pending": stats_pending,
        "activity_pending": activity_pending,
        "outbox_pending": outbox_pending,
        "pending": stats_pending + activity_pending + outbox_pending,
    }


def _resources() -> list[dict]:
    names = subprocess.run(
        ["docker", "ps", "--filter", "name=governance-kafka-lab", "--format", "{{.Names}}"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60
    ).stdout.split()
    if not names:
        return []
    result = subprocess.run(
        ["docker", "stats", "--no-stream", "--format",
         "{{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}", *names],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    rows = []
    for line in result.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            rows.append({"container": parts[0], "cpu_percent": parts[1], "memory": parts[2]})
    return rows


def _wait(fn, predicate, timeout: float = 180.0, interval: float = 1.0):
    deadline = time.time() + timeout
    latest = None
    while time.time() < deadline:
        latest = fn()
        if predicate(latest):
            return latest
        time.sleep(interval)
    return latest


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:18090")
    parser.add_argument("--pg-container", default="governance-kafka-lab-postgres-1")
    parser.add_argument("--api-container", default="governance-kafka-lab-control-api-1")
    parser.add_argument("--db", default="kafka_lab")
    parser.add_argument("--db-user", default="rag")
    parser.add_argument("--tickets", type=int, default=1000)
    parser.add_argument("--rate", type=float, default=50.0, help="target tickets per second")
    parser.add_argument("--handler-delay-ms", type=int, default=0,
                        help="边界实验用：注入每条消息的处理延迟（默认 0）")
    parser.add_argument("--settle-delay-ms", type=int, default=0,
                        help="边界实验用：给每次追平查询注入响应延迟（默认 0）")
    args = parser.parse_args()

    checks: list[tuple[str, bool, str]] = []
    summary: dict[str, object] = {"tickets": args.tickets, "target_rate": args.rate}

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, ok, detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not ok else ""))

    suffix = uuid.uuid4().hex[:8]
    email = f"kafka-k5l-{suffix}@verify.local"
    org, team, user, project, conversation = (str(uuid.uuid4()) for _ in range(5))

    password_hash = subprocess.run(
        ["docker", "exec", args.api_container, "python", "-c",
         f"from app.security import hash_password; print(hash_password({PASSWORD!r}))"],
        capture_output=True, text=True, timeout=60).stdout.strip()

    jar = http.cookiejar.CookieJar()
    opener = request.build_opener(request.ProxyHandler({}), request.HTTPCookieProcessor(jar))
    csrf = ""

    def send_http(method: str, path: str, body: dict | None = None):
        headers = {"Content-Type": "application/json"}
        if csrf:
            headers["X-CSRF-Token"] = csrf
        data = json.dumps(body).encode() if body is not None else None
        req = request.Request(args.base_url + path, data=data, headers=headers, method=method)
        try:
            with opener.open(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode() or "{}")
        except error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode() or "{}")

    try:
        _psql(args, (
            f"insert into control.organizations(id,slug,name) "
            f"  values('{org}','k5l-{suffix}','K5L');"
            f"insert into control.teams(id,org_id,slug,name) "
            f"  values('{team}','{org}','k5l-team-{suffix}','K5L');"
            f"insert into control.users(id,email,password_hash,display_name) "
            f"  values('{user}','{email}','{password_hash}','k5l');"
            f"insert into control.team_memberships(team_id,user_id,role) "
            f"  values('{team}','{user}','admin');"
            f"insert into control.projects(id,team_id,owner_id,slug,name) "
            f"  values('{project}','{team}','{user}','k5l-proj-{suffix}','K5L');"
            f"insert into control.conversations(id,team_id,project_id,owner_id,title) "
            f"  values('{conversation}','{team}','{project}','{user}','K5L');"
        ))
        code, login = send_http("POST", "/api/v1/auth/login",
                                {"email": email, "password": PASSWORD})
        assert code == 200, (code, login)
        csrf = login["csrf_token"]

        _DELAY_ENV["KAFKA_HANDLER_DELAY_MS"] = str(args.handler_delay_ms)
        _compose(args, "--profile", "relay", "--profile", "consumers", "up", "-d",
                 "relay", "consumer-stats", "consumer-activity")
        _wait(lambda: _metrics(args), lambda r: _lag(r, STATS_GROUP) == 0, timeout=60)

        before = _resources()
        # 速率必须用「计数实际采样区间」：前后各取一次 PG 处理计数，并记录观测时刻。
        counts_before, before_at = _processed_counts(args, team)
        sampler = _PeakSampler()
        sampler.start()
        interval = 1.0 / args.rate
        failures = 0
        t0 = time.time()
        for _ in range(args.tickets):
            tick = time.time()
            code, created = send_http(
                "POST", f"/api/v1/teams/{team}/projects/{project}/tickets",
                {"conversation_id": conversation,
                 "idempotency_key": "k5l-" + uuid.uuid4().hex,
                 "request_hash": uuid.uuid4().hex, "policy_version": "k5l",
                 "prompt": "kafka k5 load experiment"})
            if code != 201:
                failures += 1
            elapsed = time.time() - tick
            if elapsed < interval:
                time.sleep(interval - elapsed)
        t1 = time.time()
        t1_epoch = time.time()
        # 资源峰值只统计生产期：先发停止信号（不 join，避免推迟追平观测）。
        sampler.request_stop()

        # t1 之后第一件事：取一次计数（~0.2s），紧接着进入追平观测。
        counts_after, after_at = _processed_counts(args, team)
        produce_seconds = round(t1 - t0, 2)
        counter_interval = round(after_at - before_at, 2)
        stats_delta = counts_after["stats"] - counts_before["stats"]
        activity_delta = counts_after["activity"] - counts_before["activity"]
        achieved = round(args.tickets / produce_seconds, 1) if produce_seconds else 0.0
        summary["produce_seconds"] = produce_seconds
        summary["achieved_rate"] = achieved
        summary["http_failures"] = failures
        summary["counter_interval_seconds"] = counter_interval
        summary["counter_observation_lag_seconds"] = round(after_at - t1, 2)
        summary["consumed_during_counter_interval"] = {
            "stats": stats_delta, "activity": activity_delta}
        summary["consumer_events_per_second"] = (
            round(min(stats_delta, activity_delta) / counter_interval, 1)
            if counter_interval else 0.0)

        # 追平观测：记录每次查询的**开始/结束**，用它们构造严格边界——
        #   下界 = 最后一次「仍看到积压」的查询**开始**时刻；
        #   上界 = 首次「已清零」的查询**结束**时刻；
        #   首次查询就是零时，下界取 0（真实值落在 [0, 上界]）。
        # 查询中点只是估计值，不能当边界（慢响应时会把真实时刻排除在区间外）。
        observations: list[tuple[float, float, int]] = []
        deadline = time.time() + 180
        while True:
            query_started = time.time()
            state = _settle_state(args, team)
            if args.settle_delay_ms:
                time.sleep(args.settle_delay_ms / 1000)  # 仅边界实验：模拟慢响应
            observations.append((query_started, time.time(), state["pending"]))
            if state["pending"] == 0 or time.time() > deadline:
                break
            time.sleep(0.2)
        resources_peak = sampler.wait()

        first_zero = next((obs for obs in observations if obs[2] == 0), None)
        tail_upper = round((first_zero[1] if first_zero else observations[-1][1]) - t1, 2)
        non_zero_starts = [start for start, _end, pending in observations if pending > 0]
        tail_lower = round(max(non_zero_starts) - t1, 2) if non_zero_starts else 0.0
        summary["tail_drain_seconds"] = tail_upper
        summary["tail_drain_lower_seconds"] = tail_lower
        summary["tail_drain_first_observation_lag_seconds"] = round(observations[0][0] - t1, 2)
        summary["tail_drain_observations"] = len(observations)
        summary["resources_peak_during_production"] = resources_peak
        check("both groups drained the backlog",
              state["pending"] == 0,
              json.dumps({**state, "observations": len(observations)}, ensure_ascii=False))

        # 交叉验证：DB 侧最后写入时刻必须落在报告的区间内。
        db_settle = _db_settle_seconds(args, team, t1_epoch)
        summary["db_settle_offset_seconds"] = db_settle
        check("tail interval contains the DB-observed settle time",
              db_settle is not None
              and tail_lower - 0.05 <= max(0.0, db_settle) <= tail_upper + 0.05,
              f"db={db_settle} interval=[{tail_lower}, {tail_upper}]")

        # 下面这次 metrics 只用于 lag/对账/死信断言，不参与任何计时。
        final = _metrics(args)
        check("lag is zero for both groups",
              _lag(final, STATS_GROUP) == 0 and _lag(final, ACTIVITY_GROUP) == 0
              and final["outbox"]["backlog"] == 0,
              json.dumps({"stats": _lag(final, STATS_GROUP),
                          "activity": _lag(final, ACTIVITY_GROUP),
                          "outbox": final["outbox"]}, ensure_ascii=False))

        expected_produced = _psql(args, (
            "select count(*) from control.domain_events "
            f"where team_id='{team}'"))
        summary["in_flight_at_counter_sample"] = max(
            0, int(expected_produced) - counts_after["stats"])
        check("consumption is measured over the counter interval",
              stats_delta <= args.tickets and activity_delta <= args.tickets
              and counter_interval >= produce_seconds,
              f"stats={stats_delta} activity={activity_delta} "
              f"interval={counter_interval}s produce={produce_seconds}s "
              f"rate={summary['consumer_events_per_second']}/s")

        expected = str(args.tickets)
        stats_total = _psql(args, (
            "select coalesce(sum(event_count),0) from control_lab.ticket_event_stats "
            f"where team_id='{team}'"))
        activity_rows = _psql(args, (
            "select count(*) from control_lab.ticket_activity "
            f"where team_id='{team}'"))
        check("projections equal the source event count",
              stats_total == expected and activity_rows == expected,
              f"stats={stats_total} activity={activity_rows} expected={expected}")
        check("reconciliation is consistent",
              final["reconciliation"]["consistent"] is True,
              json.dumps(final["reconciliation"], ensure_ascii=False)[:300])
        check("no dead letters under load",
              all(v.get("total", 0) == 0 for v in final["dead_letters"].values()),
              json.dumps(final["dead_letters"], ensure_ascii=False))

        # ---- 延迟 ----
        publish = _psql(args, (
            "select coalesce(round(percentile_cont(0.5) within group "
            "  (order by extract(epoch from updated_at - created_at))::numeric, 3), 0) || '|' || "
            "       coalesce(round(percentile_cont(0.95) within group "
            "  (order by extract(epoch from updated_at - created_at))::numeric, 3), 0) || '|' || "
            "       count(*) "
            "from control.outbox_events "
            f"where team_id='{team}' and state='done'"))
        p50, p95, count = publish.split("|")
        summary["publish_latency_p50_seconds"] = float(p50)
        summary["publish_latency_p95_seconds"] = float(p95)
        summary["published_rows"] = int(count)

        e2e = _psql(args, (
            "select coalesce(round(percentile_cont(0.5) within group "
            "  (order by extract(epoch from a.created_at - d.created_at))::numeric, 3), 0) || '|' || "
            "       coalesce(round(percentile_cont(0.95) within group "
            "  (order by extract(epoch from a.created_at - d.created_at))::numeric, 3), 0) "
            "from control_lab.ticket_activity a "
            "join control.domain_events d on d.event_id = a.event_id "
            f"where a.team_id='{team}'"))
        e2e_p50, e2e_p95 = e2e.split("|")
        summary["end_to_end_latency_p50_seconds"] = float(e2e_p50)
        summary["end_to_end_latency_p95_seconds"] = float(e2e_p95)
        check("publish and end-to-end latency were measured",
              summary["published_rows"] == args.tickets
              and float(e2e_p50) >= 0 and float(p50) >= 0,
              json.dumps(summary, ensure_ascii=False))

        summary["resources_before"] = before
        summary["resources_after"] = _resources()
    finally:
        _compose(args, "--profile", "consumers", "--profile", "relay", "stop",
                 "consumer-stats", "consumer-activity", "relay")
        _wipe(args, [
            f"delete from control_lab.ticket_activity where team_id='{team}'",
            f"delete from control_lab.ticket_event_stats where team_id='{team}'",
            "delete from control.processed_events where event_id in "
            f"(select event_id from control.domain_events where team_id='{team}')",
            f"delete from control.ticket_events where team_id='{team}'",
            f"delete from control.approvals where team_id='{team}'",
            f"delete from control.artifacts where team_id='{team}'",
            f"delete from control.assignments where team_id='{team}'",
            f"delete from control.dispatch_commands where team_id='{team}'",
            f"delete from control.tickets where team_id='{team}'",
            f"delete from control.conversations where team_id='{team}'",
            f"delete from control.projects where team_id='{team}'",
            f"delete from control.outbox_events where team_id='{team}'",
            f"delete from control.domain_events where team_id='{team}'",
            f"delete from control.team_memberships where team_id='{team}'",
            f"delete from control.audit_events where team_id='{team}'",
            f"delete from control.teams where id='{team}'",
            f"delete from control.organizations where id='{org}'",
            f"delete from control.users where id='{user}'",
        ])
        _wipe(args, [
            "delete from control_lab.ticket_event_stats s "
            "where not exists (select 1 from control.teams t where t.id = s.team_id)",
            "delete from control_lab.ticket_activity a "
            "where not exists (select 1 from control.teams t where t.id = a.team_id)",
            "delete from control.processed_events p where not exists "
            "(select 1 from control.domain_events d where d.event_id = p.event_id)",
        ])

    print(json.dumps({"summary": summary}, ensure_ascii=False))
    passed = sum(1 for _, ok, _ in checks if ok)
    print(f"\nK5 load: {passed}/{len(checks)} checks passed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
