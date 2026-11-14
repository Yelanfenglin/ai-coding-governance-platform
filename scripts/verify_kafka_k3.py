"""K3 真实验证：事件 -> Outbox -> Kafka -> 两个消费组 -> 查询 API。

与 K0/K2 的一次性进程不同，这里用**常驻服务**：relay 与两个消费者按 compose
`--profile relay --profile consumers` 启动并持续轮询，脚本通过轮询数据库断言结果，
覆盖「一组停机另一组照常」「重复投递不重复计数」「坏消息进死信后不阻塞后续消息」
「跨团队查询隔离」「工作账号最小权限」这些只能靠持续运行才看得见的行为。

前置：`infra/kafka/compose.yaml` 实验栈已启动，control-api 以
`CONTROL_KAFKA_EVENTS_ENABLED=true` 运行（本脚本会先断言）。
"""

from __future__ import annotations

import argparse
import asyncio
import http.cookiejar
import json
import subprocess
import time
import uuid
from urllib import error, request

PASSWORD = "Kafka-k3-verify#2026"
COMPOSE_ROOT = "infra/kafka/compose.yaml"
PROJECT = "governance-kafka-lab"

#: 工作账号自检：当前连接身份 + 是否被拒绝读取用户表。
_WHOAMI_SNIPPET = r"""
import asyncio, json, sys
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from app.settings import settings

group = sys.argv[1]
url = getattr(settings, f"kafka_{group}_database_url", "") or settings.database_url

async def main():
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            me = (await conn.execute(text("select current_user"))).scalar()
            try:
                await conn.execute(text("select count(*) from control.users"))
                denied = False
            except Exception:
                denied = True
            await conn.rollback()
            try:
                await conn.execute(text("select count(*) from control_lab.ticket_event_stats"))
                stats_readable = True
            except Exception:
                stats_readable = False
            await conn.rollback()
        print(json.dumps({"user": me, "users_denied": denied,
                          "stats_readable": stats_readable}))
    finally:
        await engine.dispose()

asyncio.run(main())
"""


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


def _produce(args, payload: str, key: str | None = None) -> subprocess.CompletedProcess:
    """向主 Topic 写一条消息（字符串原样发送，用于重复投递/坏消息）。"""
    line = f"{key}|{payload}" if key else payload
    cmd = ["docker", "exec", "-i", args.kafka_container, "/opt/kafka/bin/kafka-console-producer.sh",
           "--bootstrap-server", "kafka:9092", "--topic", args.topic]
    if key:
        cmd += ["--property", "parse.key=true", "--property", "key.separator=|"]
    return subprocess.run(cmd, input=line + "\n", capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=120)


def _wait(args, sql: str, want: str, timeout: float = 75.0, interval: float = 2.0) -> str:
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        last = _psql(args, sql)
        if last == str(want):
            return last
        time.sleep(interval)
    return last


async def main_async() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:18090")
    parser.add_argument("--pg-container", default="governance-kafka-lab-postgres-1")
    parser.add_argument("--kafka-container", default="governance-kafka-lab-kafka-1")
    parser.add_argument("--api-container", default="governance-kafka-lab-control-api-1")
    parser.add_argument("--db", default="kafka_lab")
    parser.add_argument("--db-user", default="rag")
    parser.add_argument("--topic", default="lab.ticket-events.v1")
    args = parser.parse_args()

    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, ok, detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not ok else ""))

    suffix = uuid.uuid4().hex[:8]
    started = time.strftime("%Y-%m-%d %H:%M:%S%z")
    teams: dict[str, dict[str, str]] = {}
    jars: dict[str, tuple] = {}
    csrfs: dict[str, str] = {}

    password_hash = subprocess.run(
        ["docker", "exec", args.api_container, "python", "-c",
         f"from app.security import hash_password; print(hash_password({PASSWORD!r}))"],
        capture_output=True, text=True, timeout=60).stdout.strip()

    def send_http(team: str, method: str, path: str, body: dict | None = None):
        jar, opener = jars[team]
        headers = {"Content-Type": "application/json"}
        if csrfs.get(team):
            headers["X-CSRF-Token"] = csrfs[team]
        data = json.dumps(body).encode() if body is not None else None
        req = request.Request(args.base_url + path, data=data, headers=headers, method=method)
        try:
            with opener.open(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode() or "{}")
        except error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode() or "{}")

    try:
        # ---- fixture：两个团队，各自一个管理员 ----
        for label in ("a", "b"):
            email = f"kafka-k3-{suffix}-{label}@verify.local"
            org, team, user, project, conversation = (str(uuid.uuid4()) for _ in range(5))
            teams[label] = {"org": org, "team": team, "user": user, "project": project,
                            "conversation": conversation, "email": email}
            _psql(args, (
                f"insert into control.organizations(id,slug,name) "
                f"  values('{org}','k3-{suffix}-{label}','K3');"
                f"insert into control.teams(id,org_id,slug,name) "
                f"  values('{team}','{org}','k3-team-{suffix}-{label}','K3');"
                f"insert into control.users(id,email,password_hash,display_name) "
                f"  values('{user}','{email}','{password_hash}','k3');"
                f"insert into control.team_memberships(team_id,user_id,role) "
                f"  values('{team}','{user}','admin');"
                f"insert into control.projects(id,team_id,owner_id,slug,name) "
                f"  values('{project}','{team}','{user}','k3-proj-{suffix}-{label}','K3');"
                f"insert into control.conversations(id,team_id,project_id,owner_id,title) "
                f"  values('{conversation}','{team}','{project}','{user}','K3');"
            ))
            jar = http.cookiejar.CookieJar()
            jars[label] = (jar, request.build_opener(
                request.ProxyHandler({}), request.HTTPCookieProcessor(jar)))

        for label, data in teams.items():
            code, login = await asyncio.to_thread(
                send_http, label, "POST", "/api/v1/auth/login",
                {"email": data["email"], "password": PASSWORD})
            assert code == 200, (code, login, label)
            csrfs[label] = login["csrf_token"]

        # ---- 产生事件：A 两个工单（一个取消），B 一个工单 ----
        for label, count in (("a", 2), ("b", 1)):
            data = teams[label]
            for _ in range(count):
                code, created = await asyncio.to_thread(
                    send_http, label, "POST",
                    f"/api/v1/teams/{data['team']}/projects/{data['project']}/tickets",
                    {"conversation_id": data["conversation"],
                     "idempotency_key": "k3-" + uuid.uuid4().hex,
                     "request_hash": uuid.uuid4().hex, "policy_version": "k3",
                     "prompt": "kafka k3 stats/activity event"})
                assert code == 201, (code, created, label)
                data.setdefault("tickets", []).append(created["id"])

        code, cancelled = await asyncio.to_thread(
            send_http, "a", "POST",
            f"/api/v1/teams/{teams['a']['team']}/tickets/{teams['a']['tickets'][0]}/cancel",
            {"reason": "k3"})
        check("fixture: create tickets + cancel one",
              code == 200 and cancelled.get("ticket_status") == "CANCELLED",
              f"{code} {cancelled}")

        expected = {}
        for label, data in teams.items():
            expected[label] = int(_psql(args, (
                "select count(*) from control.domain_events "
                f"where team_id='{data['team']}'")))
        check("fixture: integration events written",
              expected["a"] == 3 and expected["b"] == 1, json.dumps(expected))

        # ---- Relay 常驻发布 ----
        up = _compose(args, "--profile", "relay", "up", "-d", "relay")
        check("relay service started", up.returncode == 0, (up.stderr or up.stdout)[-400:])

        for label, data in teams.items():
            drained = _wait(args, (
                "select count(*) from control.outbox_events "
                f"where team_id='{data['team']}' and state in ('pending','processing')"), "0")
            check(f"relay drained outbox for team {label.upper()}", drained == "0",
                  f"remaining={drained}")

        # ---- 先只启动活动消费者：统计组必须停在原地 ----
        up = _compose(args, "--profile", "consumers", "up", "-d", "consumer-activity")
        check("activity consumer started", up.returncode == 0, (up.stderr or up.stdout)[-400:])

        for label, data in teams.items():
            got = _wait(args, (
                "select count(*) from control_lab.ticket_activity "
                f"where team_id='{data['team']}'"), str(expected[label]))
            check(f"activity projection for team {label.upper()} = {expected[label]}",
                  got == str(expected[label]), f"got={got}")

        stats_untouched = _psql(args, (
            "select count(*) from control_lab.ticket_event_stats "
            f"where team_id='{teams['a']['team']}'"))
        check("groups progress independently (stats still empty)", stats_untouched == "0",
              f"stats_rows={stats_untouched}")

        # ---- 再启动统计消费者 ----
        up = _compose(args, "--profile", "consumers", "up", "-d", "consumer-stats")
        check("stats consumer started", up.returncode == 0, (up.stderr or up.stdout)[-400:])

        for label, data in teams.items():
            got = _wait(args, (
                "select coalesce(sum(event_count),0) from control_lab.ticket_event_stats "
                f"where team_id='{data['team']}'"), str(expected[label]))
            check(f"stats projection total for team {label.upper()} = {expected[label]}",
                  got == str(expected[label]), f"got={got}")

        # ---- 查询 API 与数据库口径一致 ----
        team_a = teams["a"]["team"]
        code, api_stats = await asyncio.to_thread(
            send_http, "a", "GET",
            f"/api/v1/teams/{team_a}/event-stats?from=2000-01-01&to=2100-01-01")
        by_type = {row["event_type"]: row["event_count"] for row in api_stats.get("stats", [])}
        db_by_type = {}
        for line in _psql(args, (
            "select event_type || '=' || count(*) from control.domain_events "
            f"where team_id='{team_a}' group by event_type")).splitlines():
            if "=" in line:
                name, value = line.split("=", 1)
                db_by_type[name] = int(value)
        check("event-stats API matches domain_events", code == 200 and by_type == db_by_type,
              f"{code} api={by_type} db={db_by_type}")

        code, api_activity = await asyncio.to_thread(
            send_http, "a", "GET", f"/api/v1/teams/{team_a}/activity?limit=200")
        rows = api_activity.get("activity", [])
        stamps = [row["occurred_at"] for row in rows]
        check("activity API returns rows newest first",
              code == 200 and len(rows) == expected["a"] and stamps == sorted(stamps, reverse=True),
              f"{code} rows={len(rows)} expected={expected['a']}")

        code, cross = await asyncio.to_thread(
            send_http, "a", "GET",
            f"/api/v1/teams/{teams['b']['team']}/event-stats?from=2000-01-01&to=2100-01-01")
        check("cross-team stats query is denied", code in (403, 404), f"{code} {cross}")

        # ---- 重复投递：同 event_id 同内容不得重复计数 ----
        envelope_json = _psql(args, (
            "select payload::text from control.domain_events "
            f"where team_id='{team_a}' and event_type='ticket.created' "
            "order by created_at limit 1"))
        before_stats = _psql(args, (
            "select coalesce(sum(event_count),0) from control_lab.ticket_event_stats "
            f"where team_id='{team_a}'"))
        before_activity = _psql(args, (
            "select count(*) from control_lab.ticket_activity "
            f"where team_id='{team_a}'"))
        before_processed = _psql(args, (
            "select count(*) from control.processed_events where consumer_id in "
            "('lab-ticket-stats-v1','lab-ticket-activity-v1')"))
        produced = _produce(args, envelope_json, key=f"{team_a}:{teams['a']['tickets'][0]}")
        time.sleep(6)
        after_stats = _psql(args, (
            "select coalesce(sum(event_count),0) from control_lab.ticket_event_stats "
            f"where team_id='{team_a}'"))
        after_activity = _psql(args, (
            "select count(*) from control_lab.ticket_activity "
            f"where team_id='{team_a}'"))
        after_processed = _psql(args, (
            "select count(*) from control.processed_events where consumer_id in "
            "('lab-ticket-stats-v1','lab-ticket-activity-v1')"))
        check("duplicate delivery does not double count",
              produced.returncode == 0 and (before_stats, before_activity, before_processed)
              == (after_stats, after_activity, after_processed),
              f"stats {before_stats}->{after_stats} activity {before_activity}->{after_activity} "
              f"processed {before_processed}->{after_processed}")

        # ---- 坏消息进死信，且不阻塞后续消息 ----
        _produce(args, "this-is-not-json")
        dead = _wait(args, (
            "select count(*) from control_lab.consumer_dead_letters "
            f"where created_at >= '{started}'"), "2", timeout=60)
        check("bad message is dead-lettered by both groups", dead == "2", f"dead={dead}")

        code, created = await asyncio.to_thread(
            send_http, "a", "POST",
            f"/api/v1/teams/{team_a}/projects/{teams['a']['project']}/tickets",
            {"conversation_id": teams["a"]["conversation"],
             "idempotency_key": "k3-" + uuid.uuid4().hex,
             "request_hash": uuid.uuid4().hex, "policy_version": "k3",
             "prompt": "after poison message"})
        assert code == 201, (code, created)
        follow_up = _wait(args, (
            "select coalesce(sum(event_count),0) from control_lab.ticket_event_stats "
            f"where team_id='{team_a}'"), str(int(before_stats) + 1))
        check("poison message does not block the partition",
              follow_up == str(int(before_stats) + 1), f"stats={follow_up}")

        # ---- 工作账号最小权限（真实连接身份）----
        who = {}
        containers = {
            "relay": f"{PROJECT}-relay-1",
            "stats": f"{PROJECT}-consumer-stats-1",
            "activity": f"{PROJECT}-consumer-activity-1",
        }
        for group, container in containers.items():
            result = subprocess.run(
                ["docker", "exec", "-i", container, "python", "-", group],
                input=_WHOAMI_SNIPPET, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=120)
            if result.returncode:
                who[group] = {"error": (result.stdout + result.stderr)[-300:]}
                continue
            who[group] = json.loads(result.stdout.strip().splitlines()[-1])
        check("workers connect as least-privilege roles",
              who.get("relay", {}).get("user") == "control_relay"
              and who.get("stats", {}).get("user") == "kafka_stats"
              and who.get("activity", {}).get("user") == "kafka_activity",
              json.dumps(who, ensure_ascii=False))
        check("workers cannot read user credentials / sessions",
              all(who.get(g, {}).get("users_denied") is True for g in ("relay", "stats", "activity")),
              json.dumps(who, ensure_ascii=False))
        check("only projection owners can read projections",
              who.get("stats", {}).get("stats_readable") is True
              and who.get("activity", {}).get("stats_readable") is False,
              json.dumps(who, ensure_ascii=False))
    finally:
        _compose(args, "--profile", "consumers", "--profile", "relay",
                 "stop", "consumer-stats", "consumer-activity", "relay")
        ids = [data["team"] for data in teams.values()]
        for team_id in ids:
            _wipe(args, [
                f"delete from control_lab.ticket_activity where team_id='{team_id}'",
                f"delete from control_lab.ticket_event_stats where team_id='{team_id}'",
            ])
        _wipe(args, [
            f"delete from control_lab.consumer_dead_letters where created_at >= '{started}'",
        ])
        for data in teams.values():
            _wipe(args, [
                f"delete from control.ticket_events where team_id='{data['team']}'",
                f"delete from control.approvals where team_id='{data['team']}'",
                f"delete from control.artifacts where team_id='{data['team']}'",
                "delete from control.assignment_leases where assignment_id in "
                f"(select id from control.assignments where team_id='{data['team']}')",
                f"delete from control.dispatch_commands where team_id='{data['team']}'",
                f"delete from control.assignments where team_id='{data['team']}'",
                f"delete from control.tickets where team_id='{data['team']}'",
                f"delete from control.conversations where team_id='{data['team']}'",
                f"delete from control.projects where team_id='{data['team']}'",
                "delete from control.processed_events where event_id in "
                "(select event_id from control.domain_events "
                f" where team_id='{data['team']}')",
                f"delete from control.outbox_events where team_id='{data['team']}'",
                f"delete from control.domain_events where team_id='{data['team']}'",
                f"delete from control.team_memberships where team_id='{data['team']}'",
                f"delete from control.audit_events where team_id='{data['team']}'",
                f"delete from control.teams where id='{data['team']}'",
                f"delete from control.organizations where id='{data['org']}'",
                f"delete from control.users where id='{data['user']}'",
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

    passed = sum(1 for _, ok, _ in checks if ok)
    print(f"\nK3: {passed}/{len(checks)} checks passed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main_async()))
