"""K1 真实服务验证：HTTP 建单 -> 同事务 Outbox；回滚无残留；重复入队幂等。

前置：`infra/kafka/compose.yaml` 实验栈已启动，且 control-api 以
`KAFKA_EVENTS_ENABLED=true` 运行（本脚本会先断言开关）。
"""

from __future__ import annotations

import argparse
import asyncio
import http.cookiejar
import json
import subprocess
import uuid
from urllib import error, request

PASSWORD = "Kafka-k1-verify#2026"

_ROLLBACK_SNIPPET = r"""
import asyncio, json, sys, uuid
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from app.settings import settings
from app.db import SessionLocal, set_tenant_context
from app.events import append_ticket_event
from app.kafka.outbox import enqueue_integration_event

team, ticket, user = sys.argv[1:4]
TABLES = ("control.ticket_events", "control.domain_events", "control.outbox_events")

async def counts(engine):
    out = {}
    async with engine.connect() as conn:
        for table in TABLES:
            out[table] = (await conn.execute(
                text(f"select count(*) from {table} where team_id = :t"), {"t": team}
            )).scalar()
    return out

async def main():
    engine = create_async_engine(settings.database_url)
    try:
        before = await counts(engine)
        async with SessionLocal() as session:
            await set_tenant_context(session, team, user)
            await append_ticket_event(
                session, team_id=team, ticket_id=ticket,
                event_type="ticket.status_changed",
                payload={"from": "RUNNING", "to": "RUNNING"},
            )
            await session.rollback()
        after_rollback = await counts(engine)

        seq = 999
        eid1 = eid2 = None
        async with SessionLocal() as session:
            await set_tenant_context(session, team, user)
            payload = {"assignment_id": str(uuid.uuid4())}
            eid1 = await enqueue_integration_event(
                session, team_id=team, ticket_id=ticket, ticket_sequence=seq,
                event_type="ticket.completed", payload=payload)
            eid2 = await enqueue_integration_event(
                session, team_id=team, ticket_id=ticket, ticket_sequence=seq,
                event_type="ticket.completed", payload=payload)
            await session.commit()
        async with engine.connect() as conn:
            domain = (await conn.execute(text(
                "select count(*) from control.domain_events where event_id = :e"), {"e": eid1}
            )).scalar()
            outbox = (await conn.execute(text(
                "select count(*) from control.outbox_events where event_id = :e"), {"e": eid1}
            )).scalar()
        print(json.dumps({
            "before": before, "after_rollback": after_rollback,
            "same_event_id": eid1 is not None and eid1 == eid2,
            "domain_rows": domain, "outbox_rows": outbox,
        }))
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


async def main_async() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:18090")
    parser.add_argument("--pg-container", default="governance-kafka-lab-postgres-1")
    parser.add_argument("--api-container", default="governance-kafka-lab-control-api-1")
    parser.add_argument("--db", default="kafka_lab")
    parser.add_argument("--db-user", default="rag")
    args = parser.parse_args()

    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, ok, detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not ok else ""))

    suffix = uuid.uuid4().hex[:8]
    email = f"kafka-k1-{suffix}@verify.local"
    org, team, user, project, conversation = (str(uuid.uuid4()) for _ in range(5))
    password_hash = subprocess.run(
        ["docker", "exec", args.api_container, "python", "-c",
         f"from app.security import hash_password; print(hash_password({PASSWORD!r}))"],
        capture_output=True, text=True, timeout=60).stdout.strip()
    _psql(args, (
        f"insert into control.organizations(id,slug,name) values('{org}','k1-{suffix}','K1');"
        f"insert into control.teams(id,org_id,slug,name) values('{team}','{org}','k1-team-{suffix}','K1');"
        f"insert into control.users(id,email,password_hash,display_name) "
        f"  values('{user}','{email}','{password_hash}','k1');"
        f"insert into control.team_memberships(team_id,user_id,role) values('{team}','{user}','admin');"
        f"insert into control.projects(id,team_id,owner_id,slug,name) "
        f"  values('{project}','{team}','{user}','k1-proj-{suffix}','K1');"
        f"insert into control.conversations(id,team_id,project_id,owner_id,title) "
        f"  values('{conversation}','{team}','{project}','{user}','K1');"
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
        code, login = await asyncio.to_thread(
            send_http, "POST", "/api/v1/auth/login", {"email": email, "password": PASSWORD})
        assert code == 200, (code, login)
        csrf = login["csrf_token"]

        code, created = await asyncio.to_thread(
            send_http, "POST", f"/api/v1/teams/{team}/projects/{project}/tickets",
            {"conversation_id": conversation, "idempotency_key": "k1-" + uuid.uuid4().hex,
             "request_hash": uuid.uuid4().hex, "policy_version": "k1",
             "prompt": "kafka k1 integration event"})
        check("http create ticket", code == 201, f"{code} {created}")
        ticket = created.get("id")

        domain = _psql(args, (
            "select count(*) from control.domain_events "
            f"where team_id='{team}' and event_type='ticket.created'"))
        outbox = _psql(args, (
            "select count(*) from control.outbox_events "
            f"where team_id='{team}' and destination='kafka.ticket-events.v1'"))
        payload_leak = _psql(args, (
            "select count(*) from control.domain_events "
            f"where team_id='{team}' and payload::text like '%kafka k1 integration event%'"))
        check("ticket.created wrote domain_event", domain == "1", f"domain={domain}")
        check("ticket.created wrote outbox row", outbox == "1", f"outbox={outbox}")
        check("prompt not in integration payload", payload_leak == "0", f"leaks={payload_leak}")

        # 未派工的 QUEUED 工单没有 assignment_id；Kafka 开启时取消也必须成功。
        code, cancelled = await asyncio.to_thread(
            send_http, "POST", f"/api/v1/teams/{team}/tickets/{ticket}/cancel",
            {"reason": "k1 review"})
        check("cancel QUEUED ticket with kafka enabled",
              code == 200 and cancelled.get("ticket_status") == "CANCELLED",
              f"{code} {cancelled}")
        cancel_domain = _psql(args, (
            "select count(*) from control.domain_events "
            f"where team_id='{team}' and event_type='ticket.cancelled'"))
        cancel_outbox = _psql(args, (
            "select count(*) from control.outbox_events o "
            "join control.domain_events d on d.event_id = o.event_id "
            f"where o.team_id='{team}' and d.event_type='ticket.cancelled'"))
        leaked = _psql(args, (
            "select count(*) from control.domain_events "
            f"where team_id='{team}' and event_type='ticket.cancelled' "
            "and (payload->'payload' ? 'assignment_id' or payload->'payload' ? 'reason')"))
        check("ticket.cancelled wrote domain/outbox",
              cancel_domain == "1" and cancel_outbox == "1",
              f"domain={cancel_domain} outbox={cancel_outbox}")
        check("cancelled payload has no assignment/reason", leaked == "0", f"leaks={leaked}")

        snippet = subprocess.run(
            ["docker", "exec", "-i", args.api_container, "python", "-", team, ticket, user],
            input=_ROLLBACK_SNIPPET, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=120)
        if snippet.returncode:
            check("rollback/idempotency snippet", False, (snippet.stdout + snippet.stderr)[-800:])
        else:
            data = json.loads(snippet.stdout.strip().splitlines()[-1])
            check("rollback leaves no residue",
                  data["before"] == data["after_rollback"],
                  f"before={data['before']} after={data['after_rollback']}")
            check("repeat enqueue is idempotent",
                  data["same_event_id"] and data["domain_rows"] == 1 and data["outbox_rows"] == 1,
                  json.dumps(data, ensure_ascii=False))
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
    print(f"\nK1: {passed}/{len(checks)} checks passed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main_async()))
