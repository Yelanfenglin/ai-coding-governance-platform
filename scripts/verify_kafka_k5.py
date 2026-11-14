"""K5 真实实验：指标口径 + 「一组停机积压、另一组照常」+ 追平。

用真实 PG/Kafka 与常驻服务跑一遍计划 §8 的验收点：

1. `python -m app.kafka.metrics` 能给出 Outbox 积压/年龄、两组 lag、DLQ、投影对账；
2. 稳态下两组 lag 都是 0，投影行数与源事件一致、对账无差异；
3. 停掉统计组后继续产生事件：**统计组 lag 增长，活动组 lag 仍为 0**，且 Outbox 不积压
   （Relay 与消费者互不影响）；
4. 重启统计组后 lag 归零、投影补齐，记录追平耗时；
5. 全过程没有死信（正常负载不应进 DLQ）。
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import subprocess
import time
import uuid
from urllib import error, request

PASSWORD = "Kafka-k5-verify#2026"
COMPOSE_ROOT = "infra/kafka/compose.yaml"
PROJECT = "governance-kafka-lab"
BATCH = 25


def _psql(args, sql: str) -> str:
    cmd = ["docker", "exec", "-i", args.pg_container, "psql", "-U", args.db_user,
           "-d", args.db, "-v", "ON_ERROR_STOP=1", "-At"]
    result = subprocess.run(cmd, input=sql, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=120)
    if result.returncode:
        raise RuntimeError((result.stdout + result.stderr)[-1500:])
    return result.stdout.strip()


def _wipe(args, statements: list[str]) -> None:
    for statement in statements:
        subprocess.run(
            ["docker", "exec", "-i", args.pg_container, "psql", "-U", args.db_user,
             "-d", args.db, "-q", "-c", statement],
            capture_output=True, text=True, timeout=60,
        )


def _compose(args, *extra: str) -> subprocess.CompletedProcess:
    cmd = ["docker", "compose", "-p", PROJECT, "-f", COMPOSE_ROOT, *extra]
    return subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=180)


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


def _wait(fn, predicate, timeout: float = 90.0, interval: float = 2.0):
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
    parser.add_argument("--batch", type=int, default=BATCH)
    args = parser.parse_args()

    checks: list[tuple[str, bool, str]] = []
    summary: dict[str, object] = {}

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, ok, detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not ok else ""))

    suffix = uuid.uuid4().hex[:8]
    email = f"kafka-k5-{suffix}@verify.local"
    org, team, user, project, conversation = (str(uuid.uuid4()) for _ in range(5))
    stats_group = "lab-ticket-stats-v1"
    activity_group = "lab-ticket-activity-v1"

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
            with opener.open(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode() or "{}")
        except error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode() or "{}")

    def produce(count: int) -> None:
        for _ in range(count):
            code, created = send_http(
                "POST", f"/api/v1/teams/{team}/projects/{project}/tickets",
                {"conversation_id": conversation,
                 "idempotency_key": "k5-" + uuid.uuid4().hex,
                 "request_hash": uuid.uuid4().hex, "policy_version": "k5",
                 "prompt": "kafka k5 backlog experiment"})
            if code != 201:
                raise AssertionError((code, created))

    def stats_total() -> int:
        return int(_psql(args, (
            "select coalesce(sum(event_count),0) from control_lab.ticket_event_stats "
            f"where team_id='{team}'")) or 0)

    def source_events() -> int:
        return int(_psql(args, (
            "select count(*) from control.domain_events "
            f"where team_id='{team}'")) or 0)

    try:
        _psql(args, (
            f"insert into control.organizations(id,slug,name) "
            f"  values('{org}','k5-{suffix}','K5');"
            f"insert into control.teams(id,org_id,slug,name) "
            f"  values('{team}','{org}','k5-team-{suffix}','K5');"
            f"insert into control.users(id,email,password_hash,display_name) "
            f"  values('{user}','{email}','{password_hash}','k5');"
            f"insert into control.team_memberships(team_id,user_id,role) "
            f"  values('{team}','{user}','admin');"
            f"insert into control.projects(id,team_id,owner_id,slug,name) "
            f"  values('{project}','{team}','{user}','k5-proj-{suffix}','K5');"
            f"insert into control.conversations(id,team_id,project_id,owner_id,title) "
            f"  values('{conversation}','{team}','{project}','{user}','K5');"
        ))
        code, login = send_http("POST", "/api/v1/auth/login",
                                {"email": email, "password": PASSWORD})
        assert code == 200, (code, login)
        csrf = login["csrf_token"]

        up = _compose(args, "--profile", "relay", "--profile", "consumers", "up", "-d",
                      "relay", "consumer-stats", "consumer-activity")
        check("services started", up.returncode == 0, (up.stderr or up.stdout)[-300:])

        # ---- 1. 指标结构 ----
        report = _metrics(args)
        shape_ok = (
            {"outbox", "consumers", "dead_letters", "projections", "reconciliation"}
            <= set(report)
            and len(report["consumers"]) == 2
            and all("by_partition" in c for c in report["consumers"])
        )
        check("metrics report has outbox/lag/dlq/reconciliation", shape_ok,
              json.dumps(report, ensure_ascii=False)[:300])

        # ---- 2. 稳态：lag 归零、投影与源事件一致 ----
        produce(args.batch)
        steady = _wait(lambda: _metrics(args),
                       lambda r: _lag(r, stats_group) == 0 and _lag(r, activity_group) == 0
                       and r["outbox"]["backlog"] == 0)
        expected = source_events()
        check("steady state: both groups at zero lag",
              _lag(steady, stats_group) == 0 and _lag(steady, activity_group) == 0,
              f"stats={_lag(steady, stats_group)} activity={_lag(steady, activity_group)}")
        check("projection matches source events after warm-up",
              stats_total() == expected and expected == args.batch,
              f"stats={stats_total()} source={expected}")
        check("reconciliation reports no mismatch",
              steady["reconciliation"]["consistent"] is True,
              json.dumps(steady["reconciliation"], ensure_ascii=False)[:300])

        # ---- 2b. 指标口径：只统计本 destination；对账取团队并集 ----
        _psql(args, (
            "insert into control.outbox_events(team_id,event_id,destination,state,created_at) "
            "select team_id, event_id, 'dispatch', 'pending', now() - interval '1 hour' "
            f"from control.domain_events where team_id='{team}' limit 1"))
        scoped = _metrics(args)
        check("outbox metrics ignore other destinations",
              scoped["outbox"]["backlog"] == 0
              and scoped["outbox"]["oldest_unfinished_age_seconds"] < 5,
              json.dumps(scoped["outbox"]))

        orphan_team = str(uuid.uuid4())
        _psql(args, (
            "insert into control_lab.ticket_event_stats"
            "  (team_id, event_date, event_type, event_count) "
            f"values ('{orphan_team}', current_date, 'ticket.created', 1)"))
        union = _metrics(args)
        check("reconciliation reports projection-only teams",
              union["reconciliation"]["consistent"] is False
              and any(t["team_id"] == orphan_team
                      for t in union["reconciliation"]["mismatched"]),
              json.dumps(union["reconciliation"], ensure_ascii=False)[:300])
        _wipe(args, [
            f"delete from control_lab.ticket_event_stats where team_id='{orphan_team}'",
            f"delete from control.outbox_events where team_id='{team}' "
            "and destination='dispatch'",
        ])

        def scrape(container: str, port: int) -> str:
            result = subprocess.run(
                ["docker", "exec", container, "python", "-c",
                 "import urllib.request;"
                 f"print(urllib.request.urlopen('http://127.0.0.1:{port}/metrics',"
                 "timeout=5).read().decode())"],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=60)
            return result.stdout

        consumer_metrics = scrape("governance-kafka-lab-consumer-stats-1", 9102)
        check("consumer exposes prometheus metrics",
              "kafka_events_handled_total" in consumer_metrics
              and "kafka_rebalances_total" in consumer_metrics
              and "kafka_event_handle_seconds_count" in consumer_metrics
              and "kafka_offset_commits_total" in consumer_metrics,
              consumer_metrics[:300])
        relay_metrics = scrape("governance-kafka-lab-relay-1", 9101)
        check("relay exposes publish metrics",
              "kafka_relay_publish_total" in relay_metrics
              and "kafka_relay_publish_seconds_count" in relay_metrics,
              relay_metrics[:300])

        # ---- 3. 停掉统计组：它积压，活动组照常 ----
        _compose(args, "--profile", "consumers", "stop", "consumer-stats")
        produce(args.batch)
        backlog = _wait(lambda: _metrics(args),
                        lambda r: _lag(r, stats_group) >= args.batch,
                        timeout=60)
        stats_lag = _lag(backlog, stats_group)
        activity_lag = _lag(backlog, activity_group)
        summary["max_stats_lag"] = stats_lag
        check("stopped group accumulates lag while the other keeps up",
              stats_lag >= args.batch and activity_lag == 0,
              f"stats={stats_lag} activity={activity_lag}")
        check("outbox does not back up while a consumer is down",
              backlog["outbox"]["backlog"] == 0,
              f"backlog={backlog['outbox']['backlog']}")

        # ---- 4. 重启统计组：追平并记录耗时 ----
        _compose(args, "--profile", "consumers", "start", "consumer-stats")
        started = time.time()
        caught_up = _wait(lambda: _metrics(args),
                          lambda r: _lag(r, stats_group) == 0 and stats_total() == 2 * args.batch,
                          timeout=180)
        catch_up_seconds = round(time.time() - started, 1)
        summary["catch_up_seconds"] = catch_up_seconds
        summary["events"] = 2 * args.batch
        check("restarted group catches up to zero lag",
              _lag(caught_up, stats_group) == 0
              and caught_up["outbox"]["backlog"] == 0,
              f"lag={_lag(caught_up, stats_group)} backlog={caught_up['outbox']['backlog']}")
        check("projection is complete after catch-up",
              stats_total() == 2 * args.batch and source_events() == 2 * args.batch,
              f"stats={stats_total()} source={source_events()}")
        check("no dead letters under normal load",
              caught_up["dead_letters"].get(stats_group, {}).get("total", 0) == 0
              and caught_up["dead_letters"].get(activity_group, {}).get("total", 0) == 0,
              json.dumps(caught_up["dead_letters"], ensure_ascii=False))
        # 对账要等投影真正落库：metrics 快照与 stats_total() 是两次读，不能拿同一份报告比对。
        final = _wait(lambda: _metrics(args),
                      lambda r: r["reconciliation"]["consistent"] is True,
                      timeout=60)
        check("reconciliation consistent after catch-up",
              final["reconciliation"]["consistent"] is True,
              json.dumps(final["reconciliation"], ensure_ascii=False)[:300])
    finally:
        _compose(args, "--profile", "consumers", "--profile", "relay",
                 "stop", "consumer-stats", "consumer-activity", "relay")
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

        # 兜底清扫：消费端可能在清理窗口内又写入几行，按「孤儿」再删一次。
        _wipe(args, [
            "delete from control_lab.ticket_event_stats s "
            "where not exists (select 1 from control.teams t where t.id = s.team_id)",
            "delete from control_lab.ticket_activity a "
            "where not exists (select 1 from control.teams t where t.id = a.team_id)",
            "delete from control.processed_events p "
            "where not exists (select 1 from control.domain_events d where d.event_id = p.event_id)",
        ])

    print(json.dumps({"summary": summary}, ensure_ascii=False))
    passed = sum(1 for _, ok, _ in checks if ok)
    print(f"\nK5: {passed}/{len(checks)} checks passed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
