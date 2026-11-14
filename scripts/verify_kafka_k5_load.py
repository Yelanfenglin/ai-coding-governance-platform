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


def _compose(args, *extra: str) -> subprocess.CompletedProcess:
    cmd = ["docker", "compose", "-p", PROJECT, "-f", COMPOSE_ROOT, *extra]
    return subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=300)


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
    """负载期间的周期采样：只做前后两次快照无法支撑「峰值」的说法。"""

    def __init__(self, interval: float = 3.0) -> None:
        self._interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._samples = 0
        self._peak: dict[str, dict[str, float]] = {}

    def start(self) -> None:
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
            self._samples += 1
            self._stop.wait(self._interval)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=20)

    def result(self) -> dict:
        return {"samples": self._samples, "interval_seconds": self._interval,
                "peak": self._peak}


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

        _compose(args, "--profile", "relay", "--profile", "consumers", "up", "-d",
                 "relay", "consumer-stats", "consumer-activity")
        _wait(lambda: _metrics(args), lambda r: _lag(r, STATS_GROUP) == 0, timeout=60)

        before = _resources()
        # 速率与尾部耗时共用同一基准：t0 在生产前、t1 在最后一条之后立刻记录，
        # 采样（两次 docker exec）在 t1 之后进行，其滞后单独上报。
        stats_applied_before = _applied(args, "consumer-stats", 9102)
        activity_applied_before = _applied(args, "consumer-activity", 9103)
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
        stats_after = _applied(args, "consumer-stats", 9102)
        activity_after = _applied(args, "consumer-activity", 9103)
        counter_lag = round(time.time() - t1, 2)
        sampler.stop()
        peaks = sampler.result()
        produce_seconds = round(t1 - t0, 2)
        achieved = round(args.tickets / produce_seconds, 1) if produce_seconds else 0.0
        stats_delta = stats_after - stats_applied_before
        activity_delta = activity_after - activity_applied_before
        summary["produce_seconds"] = produce_seconds
        summary["achieved_rate"] = achieved
        summary["http_failures"] = failures
        summary["consumed_during_load"] = {"stats": stats_delta, "activity": activity_delta}
        summary["consumer_events_per_second"] = (
            round(min(stats_delta, activity_delta) / produce_seconds, 1)
            if produce_seconds else 0.0)
        summary["counter_sample_lag_seconds"] = counter_lag
        summary["resources_peak_during_load"] = peaks

        # 同一快照里取「已生产/已处理」，避免像 lag 那样两次采样的时间差。
        counts = _psql(args, (
            "select (select count(*) from control.domain_events "
            f"  where team_id='{team}'), "
            "       (select count(*) from control.processed_events "
            f"  where consumer_id='{STATS_GROUP}' and event_id in "
            "        (select event_id from control.domain_events "
            f"         where team_id='{team}'))"
        ))
        produced, processed_stats = [int(value) for value in counts.split("|")]
        summary["in_flight_at_scrape"] = max(0, produced - processed_stats)
        check("consumers processed events during the load window",
              stats_delta > 0 and activity_delta > 0
              and stats_delta <= args.tickets and activity_delta <= args.tickets,
              f"stats={stats_delta} activity={activity_delta} "
              f"in_flight={summary['in_flight_at_scrape']} produced={args.tickets}")
        check("produced the target ticket count",
              failures == 0 and _psql(args, (
                  "select count(*) from control.domain_events "
                  f"where team_id='{team}'")) == str(args.tickets),
              f"failures={failures} seconds={produce_seconds}")

        # ---- 追平：从 t1 起算，用 PG 快速判定（metrics CLI 起进程就要 1.5s，会把耗时算进去）----
        tail_poll = 0.2
        settled = _settle_state(args, team)
        deadline = time.time() + 180
        while settled["pending"] > 0 and time.time() < deadline:
            time.sleep(tail_poll)
            settled = _settle_state(args, team)
        tail_seconds = round(time.time() - t1, 2)
        summary["tail_drain_seconds"] = tail_seconds
        # 精度：一次轮询间隔 + 单次 psql 往返（约 0.2s）
        summary["tail_drain_accuracy_seconds"] = round(tail_poll + 0.2, 2)
        check("both groups drained the backlog",
              settled["pending"] == 0, json.dumps(settled, ensure_ascii=False))

        # 下面这次 metrics 只用于 lag/对账/死信断言，不参与任何计时。
        final = _metrics(args)
        check("lag is zero for both groups",
              _lag(final, STATS_GROUP) == 0 and _lag(final, ACTIVITY_GROUP) == 0
              and final["outbox"]["backlog"] == 0,
              json.dumps({"stats": _lag(final, STATS_GROUP),
                          "activity": _lag(final, ACTIVITY_GROUP),
                          "outbox": final["outbox"]}, ensure_ascii=False))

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
