"""K5 故障矩阵：消费者 1→2→3 扩容、处理中 kill -9、连续多轮。

断言的是**业务效果**而不是进程存活：

- 扩缩容触发重平衡后，投影仍然精确等于源事件数（不重复、不丢失）；
- 消费者在处理积压时被 SIGKILL，重启后从已提交位点继续，最终投影一致；
- 以上过程不产生死信（没有消息因为进程死亡被误判为坏消息）。

用法：`python scripts/verify_kafka_k5_faults.py --repeats 3`
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import subprocess
import time
import uuid
from urllib import error, request

PASSWORD = "Kafka-k5f-verify#2026"
COMPOSE_ROOT = "infra/kafka/compose.yaml"
PROJECT = "governance-kafka-lab"
STATS_GROUP = "lab-ticket-stats-v1"


def _psql(args, sql: str) -> str:
    cmd = ["docker", "exec", "-i", args.pg_container, "psql", "-U", args.db_user,
           "-d", args.db, "-v", "ON_ERROR_STOP=1", "-At"]
    result = subprocess.run(cmd, input=sql, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=120)
    if result.returncode:
        raise RuntimeError((result.stdout + result.stderr)[-1200:])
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
                          encoding="utf-8", errors="replace", timeout=300)


def _stats_containers() -> list[str]:
    result = subprocess.run(
        ["docker", "ps", "--filter", "name=governance-kafka-lab-consumer-stats",
         "--format", "{{.Names}}", "--filter", "status=running"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    return sorted(line for line in result.stdout.splitlines() if line.strip())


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
    parser.add_argument("--batch", type=int, default=30)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()

    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, ok, detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not ok else ""))

    suffix = uuid.uuid4().hex[:8]
    email = f"kafka-k5f-{suffix}@verify.local"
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
            with opener.open(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode() or "{}")
        except error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode() or "{}")

    def produce(count: int) -> None:
        for _ in range(count):
            code, created = send_http(
                "POST", f"/api/v1/teams/{team}/projects/{project}/tickets",
                {"conversation_id": conversation,
                 "idempotency_key": "k5f-" + uuid.uuid4().hex,
                 "request_hash": uuid.uuid4().hex, "policy_version": "k5f",
                 "prompt": "kafka k5 fault matrix"})
            if code != 201:
                raise AssertionError((code, created))

    def source_events() -> int:
        return int(_psql(args, (
            "select count(*) from control.domain_events "
            f"where team_id='{team}'")) or 0)

    def stats_total() -> int:
        return int(_psql(args, (
            "select coalesce(sum(event_count),0) from control_lab.ticket_event_stats "
            f"where team_id='{team}'")) or 0)

    def activity_rows() -> int:
        return int(_psql(args, (
            "select count(*) from control_lab.ticket_activity "
            f"where team_id='{team}'")) or 0)

    def dead_letters() -> int:
        return int(_psql(args, (
            "select count(*) from control_lab.consumer_dead_letters "
            f"where created_at >= '{started}'")) or 0)

    started = time.strftime("%Y-%m-%d %H:%M:%S%z")

    try:
        _psql(args, (
            f"insert into control.organizations(id,slug,name) "
            f"  values('{org}','k5f-{suffix}','K5F');"
            f"insert into control.teams(id,org_id,slug,name) "
            f"  values('{team}','{org}','k5f-team-{suffix}','K5F');"
            f"insert into control.users(id,email,password_hash,display_name) "
            f"  values('{user}','{email}','{password_hash}','k5f');"
            f"insert into control.team_memberships(team_id,user_id,role) "
            f"  values('{team}','{user}','admin');"
            f"insert into control.projects(id,team_id,owner_id,slug,name) "
            f"  values('{project}','{team}','{user}','k5f-proj-{suffix}','K5F');"
            f"insert into control.conversations(id,team_id,project_id,owner_id,title) "
            f"  values('{conversation}','{team}','{project}','{user}','K5F');"
        ))
        code, login = send_http("POST", "/api/v1/auth/login",
                                {"email": email, "password": PASSWORD})
        assert code == 200, (code, login)
        csrf = login["csrf_token"]

        _compose(args, "--profile", "relay", "--profile", "consumers", "up", "-d",
                 "relay", "consumer-activity")
        _compose(args, "--profile", "consumers", "up", "-d", "--scale",
                 "consumer-stats=1", "consumer-stats")
        check("baseline consumer running", len(_stats_containers()) == 1,
              str(_stats_containers()))

        # ---- 1. 扩容 1 -> 2 -> 3：重平衡后投影仍精确 ----
        produce(args.batch)
        for replicas in (2, 3):
            up = _compose(args, "--profile", "consumers", "up", "-d",
                          "--scale", f"consumer-stats={replicas}", "consumer-stats")
            check(f"scale consumer-stats to {replicas}", up.returncode == 0,
                  (up.stderr or up.stdout)[-300:])
            running = _wait(lambda: _stats_containers(),
                            lambda names, want=replicas: len(names) == want, timeout=60)
            check(f"{replicas} replicas are running", len(running) == replicas, str(running))
            produce(args.batch)
            expected = source_events()
            converged = _wait(lambda: stats_total(), lambda v, want=expected: v == want, timeout=120)
            check(f"projection stays exact at {replicas} replicas",
                  converged == expected and activity_rows() == expected,
                  f"stats={converged} activity={activity_rows()} source={expected}")

        # ---- 2. 处理中 kill -9，重启后从已提交位点继续（重复 3 轮）----
        for round_no in range(1, args.repeats + 1):
            _compose(args, "--profile", "consumers", "stop", "consumer-stats")
            produce(args.batch)  # 制造积压
            _compose(args, "--profile", "consumers", "up", "-d",
                     "--scale", "consumer-stats=1", "consumer-stats")
            time.sleep(0.4)  # 让消费者开始处理
            containers = _stats_containers()
            if containers:
                subprocess.run(["docker", "kill", "--signal", "KILL", containers[0]],
                               capture_output=True, text=True, timeout=60)
            killed = not _stats_containers()
            expected = source_events()
            _compose(args, "--profile", "consumers", "up", "-d",
                     "--scale", "consumer-stats=1", "consumer-stats")
            converged = _wait(lambda: stats_total(), lambda v, want=expected: v == want, timeout=150)
            check(f"round {round_no}: kill -9 mid-backlog then converge",
                  killed and converged == expected and activity_rows() == expected,
                  f"killed={killed} stats={converged} activity={activity_rows()} src={expected}")

        check("fault rounds produced no dead letters", dead_letters() == 0,
              f"dead={dead_letters()}")
    finally:
        _compose(args, "--profile", "consumers", "--profile", "relay", "stop",
                 "consumer-stats", "consumer-activity", "relay")
        # scale 出来的副本不在 compose 管理范围内时用 docker rm 兜底
        for name in _stats_containers():
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=60)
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

    passed = sum(1 for _, ok, _ in checks if ok)
    print(f"\nK5 faults: {passed}/{len(checks)} checks passed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
