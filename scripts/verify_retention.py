"""Prompt 保留期清理集成负测（真实容器 + 真实 PG）。

四张工单覆盖四条分支：
  A 已过 30 天绝对上限 + QUEUED  -> purged + CANCELLED + 事件
  B 终态且交付后 8 天            -> purged，但状态仍是 COMPLETED
  C 非终态且未过期               -> 不动
  D 已经是 purged                -> 不动
再跑第二次验证幂等（purged=0）。fixture 无论成败都在 finally 清理。

用法：python scripts/verify_retention.py
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import uuid

PREFIX = "d4r-"
ORG_SLUG = "a0a-d4r-verify"
TEAM_SLUG = "d4r-a"

CLEANUP = """
delete from control.ticket_events where ticket_id in
  (select id from control.tickets where idempotency_key like 'd4r-%');
delete from control.event_stream_cursors where stream_id in
  (select id from control.tickets where idempotency_key like 'd4r-%');
delete from control.tickets where idempotency_key like 'd4r-%';
delete from control.conversations where title like 'd4r-%';
delete from control.projects where slug like 'd4r-%';
delete from control.auth_sessions where user_id in
  (select id from control.users where email like 'a0a-d4r-%@example.com');
delete from control.team_memberships where user_id in
  (select id from control.users where email like 'a0a-d4r-%@example.com');
delete from control.team_memberships where team_id in
  (select id from control.teams where slug like 'd4r-%');
delete from control.users where email like 'a0a-d4r-%@example.com';
delete from control.teams where slug like 'd4r-%';
delete from control.organizations where slug = 'a0a-d4r-verify';
"""


def _dexec(container: str, args: list[str], sql: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "exec", "-i", container, *args], input=sql,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pg-container", default="embedded-ai-coding-postgres-1")
    parser.add_argument("--api-container", default="embedded-ai-coding-control-api-1")
    parser.add_argument("--db", default="control")
    parser.add_argument("--db-user", default="rag")
    args = parser.parse_args()

    def psql(sql: str, *, tuples_only: bool = False) -> subprocess.CompletedProcess:
        cmd = ["psql", "-U", args.db_user, "-d", args.db, "-v", "ON_ERROR_STOP=1"]
        if tuples_only:
            cmd.append("-At")
        return _dexec(args.pg_container, cmd, sql)

    org, team, user = (str(uuid.uuid4()) for _ in range(3))
    project, conv = str(uuid.uuid4()), str(uuid.uuid4())
    expired, delivered, running, already = (str(uuid.uuid4()) for _ in range(4))

    try:
        r = psql(CLEANUP)
        if r.returncode:
            print("pre-clean failed:", (r.stdout + r.stderr)[-400:], file=sys.stderr)
            return 1

        fixture = f"""
insert into control.organizations (id, slug, name)
  values ('{org}','{ORG_SLUG}','D4 Retention Verify');
insert into control.teams (id, org_id, slug, name)
  values ('{team}','{org}','{TEAM_SLUG}','D4R Team A');
insert into control.users (id, email, display_name)
  values ('{user}','a0a-d4r-user@example.com','D4R User');
insert into control.team_memberships (team_id, user_id, role)
  values ('{team}','{user}','admin');
insert into control.projects (id, team_id, owner_id, slug, name)
  values ('{project}','{team}','{user}','d4r-proj','D4R Project');
insert into control.conversations (id, team_id, project_id, owner_id, title)
  values ('{conv}','{team}','{project}','{user}','d4r-conv');

insert into control.tickets (
  id, team_id, project_id, conversation_id, owner_id, status, prompt_storage,
  prompt_ciphertext, prompt_nonce, prompt_key_version, prompt_hash, prompt_expires_at,
  prompt_purged_at, policy_version, idempotency_key, request_hash)
values
  ('{expired}','{team}','{project}','{conv}','{user}','QUEUED','inline',
   decode('00','hex'), decode('00','hex'), 1, 'h1', now() - interval '1 day',
   null, 'v1','d4r-expired','r1'),
  ('{delivered}','{team}','{project}','{conv}','{user}','COMPLETED','inline',
   decode('00','hex'), decode('00','hex'), 1, 'h2', now() + interval '10 days',
   null, 'v1','d4r-delivered','r2'),
  ('{running}','{team}','{project}','{conv}','{user}','RUNNING','inline',
   decode('00','hex'), decode('00','hex'), 1, 'h3', now() + interval '10 days',
   null, 'v1','d4r-running','r3'),
  ('{already}','{team}','{project}','{conv}','{user}','COMPLETED','purged',
   null, null, null, 'h4', now() - interval '1 day',
   now(), 'v1','d4r-already','r4');

update control.tickets set updated_at = now() where id = '{delivered}';

insert into control.ticket_events (
  team_id, ticket_id, ticket_sequence, type, payload, emitted_at)
values
  ('{team}','{delivered}',1,'ticket.status_changed',
   '{{"from": "RUNNING", "to": "COMPLETED"}}', now() - interval '8 days');

insert into control.event_stream_cursors (stream_id, next_sequence) values
  ('{expired}',1), ('{delivered}',2), ('{running}',1)
  on conflict (stream_id) do nothing;
"""
        r = psql(fixture)
        if r.returncode:
            print("fixture failed:", (r.stdout + r.stderr)[-800:], file=sys.stderr)
            return 1

        first = _dexec(args.api_container, ["python", "-m", "app.retention", "--once"])
        print("run#1:", (first.stdout or "").strip()[-200:], flush=True)
        if first.returncode:
            print("retention run#1 failed:", first.stderr[-600:], file=sys.stderr)
            return 1

        rows = psql(
            "select idempotency_key, prompt_storage, status, "
            "       (prompt_ciphertext is null), (prompt_purged_at is not null) "
            "from control.tickets where idempotency_key like 'd4r-%' order by idempotency_key",
            tuples_only=True,
        ).stdout.strip().splitlines()
        state = {line.split("|")[0]: line.split("|")[1:] for line in rows if "|" in line}
        print("after run#1:", json.dumps(state, ensure_ascii=False), flush=True)

        checks: list[tuple[str, bool]] = [
            ("expired -> purged", state.get("d4r-expired", [""])[0] == "purged"),
            ("expired -> CANCELLED", state.get("d4r-expired", ["", ""])[1] == "CANCELLED"),
            ("expired ciphertext cleared", state.get("d4r-expired", ["", "", "t"])[2] == "t"),
            ("expired purged_at set", state.get("d4r-expired", ["", "", "", "t"])[3] == "t"),
            ("delivered -> purged", state.get("d4r-delivered", [""])[0] == "purged"),
            ("delivered keeps COMPLETED", state.get("d4r-delivered", ["", ""])[1] == "COMPLETED"),
            ("running untouched", state.get("d4r-running", [""])[0] == "inline"),
            ("already purged untouched", state.get("d4r-already", [""])[0] == "purged"),
        ]

        events = psql(
            f"select count(*) from control.ticket_events where ticket_id = '{expired}' "
            "and type = 'ticket.prompt_purged'",
            tuples_only=True,
        ).stdout.strip()
        checks.append(("expired got prompt_purged event", events.endswith("1")))

        second = _dexec(args.api_container, ["python", "-m", "app.retention", "--once"])
        print("run#2:", (second.stdout or "").strip()[-200:], flush=True)
        checks.append(("second run is idempotent (purged=0)",
                       "'purged': 0" in (second.stdout or "")))

        failed = False
        for label, ok in checks:
            print(f"{'PASS' if ok else 'FAIL'}  {label}")
            failed |= not ok
        if failed:
            return 1
        print("\n=== Prompt retention cleanup PASSED ===")
        return 0
    finally:
        r = psql(CLEANUP)
        print("fixture cleanup:", "OK" if r.returncode == 0 else "FAILED")
        if r.returncode:
            print((r.stdout + r.stderr)[-400:], file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
