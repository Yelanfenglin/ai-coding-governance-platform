"""K2 真实服务验证：Relay 发送并标 done、Broker 不可用不误标、过期租约重认领。

前置：`infra/kafka/compose.yaml` 实验栈已启动；control-api 镜像包含 aiokafka；
`CONTROL_KAFKA_EVENTS_ENABLED=true`、`CONTROL_KAFKA_BOOTSTRAP_SERVERS=kafka:9092`。
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import subprocess
import time
import uuid
from urllib import error, request

PASSWORD = "Kafka-k2-verify#2026"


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


def _relay_once(args, *, env: dict[str, str] | None = None) -> dict:
    cmd = ["docker", "exec"]
    for key, value in (env or {}).items():
        cmd += ["-e", f"{key}={value}"]
    cmd += [args.api_container, "python", "-m", "app.kafka.relay", "--once"]
    result = subprocess.run(cmd, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=120)
    if result.returncode:
        raise RuntimeError((result.stdout + result.stderr)[-1200:])
    lines = [line for line in result.stdout.splitlines() if line.strip().startswith("{")]
    return json.loads(lines[-1]) if lines else {}


def _consume(args, team: str) -> list[dict]:
    cmd = ["docker", "exec", args.kafka_container,
           "/opt/kafka/bin/kafka-console-consumer.sh",
           "--bootstrap-server", "kafka:9092", "--topic", args.topic,
           "--from-beginning", "--timeout-ms", "6000", "--max-messages", "200"]
    result = subprocess.run(cmd, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=120)
    messages: list[dict] = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if payload.get("team_id") == team:
            messages.append(payload)
    return messages


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:18090")
    parser.add_argument("--pg-container", default="governance-kafka-lab-postgres-1")
    parser.add_argument("--api-container", default="governance-kafka-lab-control-api-1")
    parser.add_argument("--kafka-container", default="governance-kafka-lab-kafka-1")
    parser.add_argument("--db", default="kafka_lab")
    parser.add_argument("--db-user", default="rag")
    parser.add_argument("--topic", default="lab.ticket-events.v1")
    args = parser.parse_args()

    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, ok, detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not ok else ""))

    suffix = uuid.uuid4().hex[:8]
    email = f"kafka-k2-{suffix}@verify.local"
    org, team, user, project, conversation = (str(uuid.uuid4()) for _ in range(5))
    password_hash = subprocess.run(
        ["docker", "exec", args.api_container, "python", "-c",
         f"from app.security import hash_password; print(hash_password({PASSWORD!r}))"],
        capture_output=True, text=True, timeout=60).stdout.strip()
    _psql(args, (
        f"insert into control.organizations(id,slug,name) values('{org}','k2-{suffix}','K2');"
        f"insert into control.teams(id,org_id,slug,name) values('{team}','{org}','k2-team-{suffix}','K2');"
        f"insert into control.users(id,email,password_hash,display_name) "
        f"  values('{user}','{email}','{password_hash}','k2');"
        f"insert into control.team_memberships(team_id,user_id,role) values('{team}','{user}','admin');"
        f"insert into control.projects(id,team_id,owner_id,slug,name) "
        f"  values('{project}','{team}','{user}','k2-proj-{suffix}','K2');"
        f"insert into control.conversations(id,team_id,project_id,owner_id,title) "
        f"  values('{conversation}','{team}','{project}','{user}','K2');"
    ))

    jar = http.cookiejar.CookieJar()
    opener = request.build_opener(
        request.ProxyHandler({}), request.HTTPCookieProcessor(jar))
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

    try:
        code, login = send_http("POST", "/api/v1/auth/login",
                                {"email": email, "password": PASSWORD})
        assert code == 200, (code, login)
        csrf = login["csrf_token"]

        def create_ticket() -> str:
            code, created = send_http(
                "POST", f"/api/v1/teams/{team}/projects/{project}/tickets",
                {"conversation_id": conversation,
                 "idempotency_key": "k2-" + uuid.uuid4().hex,
                 "request_hash": uuid.uuid4().hex, "policy_version": "k2",
                 "prompt": "kafka k2 relay"})
            assert code == 201, (code, created)
            return created["id"]

        first = create_ticket()
        send_http("POST", f"/api/v1/teams/{team}/tickets/{first}/cancel",
                  {"reason": "k2"})
        expected = _psql(args, (
            "select string_agg(o.event_id::text, ',' order by o.id) "
            "from control.outbox_events o join control.domain_events d "
            "  on d.event_id = o.event_id and d.team_id = o.team_id "
            f"where o.team_id='{team}' and o.destination='kafka.ticket-events.v1'"))
        expected_ids = set(filter(None, expected.split(",")))
        check("two outbox rows from create+cancel", len(expected_ids) == 2,
              f"ids={expected_ids}")

        sent = 0
        for _ in range(6):
            result = _relay_once(args)
            if not result.get("claimed"):
                break
            if result.get("sent"):
                sent += 1
        done = _psql(args, (
            "select count(*) from control.outbox_events "
            f"where team_id='{team}' and destination='kafka.ticket-events.v1' "
            "and state='done'"))
        check("relay published both events", sent >= 2 and done == "2",
              f"sent={sent} done={done}")

        messages = _consume(args, team)
        received = {m.get("event_id") for m in messages}
        check("kafka contains the stored event ids",
              expected_ids.issubset(received),
              f"expected={expected_ids} received={received}")

        sample_id = sorted(expected_ids)[0] if expected_ids else ""
        stored = _psql(args, (
            "select payload::text from control.domain_events "
            f"where event_id='{sample_id}'"))
        matched = next((m for m in messages if m.get("event_id") == sample_id), None)
        check("message body equals stored envelope",
              matched is not None and json.loads(stored) == matched,
              f"stored={stored[:120]} matched={str(matched)[:120]}")

        # Broker 不可用：不能标 done，必须回到 pending 并累计 attempts。
        third = create_ticket()
        fail = _relay_once(args, env={
            "CONTROL_KAFKA_BOOTSTRAP_SERVERS": "127.0.0.1:1",
            "CONTROL_KAFKA_RELAY_SEND_TIMEOUT_SECONDS": "2",
        })
        state = _psql(args, (
            "select o.state, o.attempts, coalesce(o.last_error,'') from control.outbox_events o "
            "join control.domain_events d on d.event_id=o.event_id "
            f"where o.team_id='{team}' and d.aggregate_id='{third}'"))
        parts = state.split("|")
        check("broker down -> not done",
              fail.get("retried") is True and parts[0] == "pending" and int(parts[1]) >= 1,
              f"result={fail} state={state}")

        time.sleep(1.5)  # 等退避后的 next_attempt_at 到期
        recovered = _relay_once(args)
        state_after = _psql(args, (
            "select o.state from control.outbox_events o "
            "join control.domain_events d on d.event_id=o.event_id "
            f"where o.team_id='{team}' and d.aggregate_id='{third}'"))
        check("broker back -> published",
              recovered.get("sent") is True and state_after == "done",
              f"result={recovered} state={state_after}")

        # 过期 processing 租约：模拟 Relay 发完未标 done 就退出，下一次应重认领并发送。
        fourth = create_ticket()
        _psql(args, (
            "update control.outbox_events o set state='processing', "
            "claim_token=gen_random_uuid(), locked_by='crashed', "
            "locked_until=now() - interval '1 second', attempts=1 "
            "from control.domain_events d "
            "where d.event_id=o.event_id and o.team_id="
            f"'{team}' and d.aggregate_id='{fourth}'"))
        # 断言「最终被重认领」，而不是「第一次 poll 就认领」：另一个 Relay 持有行锁时
        # SKIP LOCKED 会让本次 --once 返回 claimed=false，这不是租约语义的问题。
        reclaimed: dict = {}
        fourth_state = "processing"
        for _ in range(4):
            reclaimed = _relay_once(args)
            fourth_state = _psql(args, (
                "select o.state from control.outbox_events o "
                "join control.domain_events d on d.event_id=o.event_id "
                f"where o.team_id='{team}' and d.aggregate_id='{fourth}'"))
            if fourth_state == "done":
                break
            time.sleep(2)
        attempts = _psql(args, (
            "select o.attempts from control.outbox_events o "
            "join control.domain_events d on d.event_id=o.event_id "
            f"where o.team_id='{team}' and d.aggregate_id='{fourth}'"))
        check("expired processing lease is reclaimed",
              fourth_state == "done" and int(attempts) >= 2,
              f"result={reclaimed} state={fourth_state} attempts={attempts}")
    finally:
        _wipe(args, [
            f"delete from control.ticket_events where team_id='{team}'",
            f"delete from control.approvals where team_id='{team}'",
            f"delete from control.artifacts where team_id='{team}'",
            "delete from control.assignment_leases where assignment_id in "
            f"(select id from control.assignments where team_id='{team}')",
            f"delete from control.dispatch_commands where team_id='{team}'",
            f"delete from control.assignments where team_id='{team}'",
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

    # K1/K2 只产生事件；若消费组正在运行会写出投影，按孤儿再清一次。
    _wipe(args, [
        "delete from control_lab.ticket_event_stats s "
        "where not exists (select 1 from control.teams t where t.id = s.team_id)",
        "delete from control_lab.ticket_activity a "
        "where not exists (select 1 from control.teams t where t.id = a.team_id)",
        "delete from control.processed_events p where not exists "
        "(select 1 from control.domain_events d where d.event_id = p.event_id)",
    ])

    passed = sum(1 for _, ok, _ in checks if ok)
    print(f"\nK2: {passed}/{len(checks)} checks passed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
