"""A0a SSE 事件流真实容器验收（只用镜像）。

覆盖：
  1. 首连回放历史，id 连续且 Content-Type = text/event-stream
  2. 断开后带 Last-Event-ID 重连：不重发旧事件
  3. 两次连接之间新增事件：重连能收到（不丢）
  4. query last_event_id 优先于 Last-Event-ID 头；非法头按 0 回放
  5. 未认证 401 / 跨团队 404 / 同团队不存在工单 404

运行（agent-runtime venv）：
    PYTHONPATH=apps/agent-runtime apps/agent-runtime/.venv/Scripts/python.exe \
        scripts/verify_sse.py
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from verify_d6_e2e import CLEANUP as _E2E_CLEANUP
from verify_d6_e2e import post_json

PASSWORD = "SSE#2026"
ORG_SLUG = "a0a-ssev-verify"
TEAM_SLUG = "ssev-a"
EMAIL = "a0a-ssev-admin@example.com"
ROOT = Path(__file__).resolve().parents[1]
CLEANUP = _E2E_CLEANUP.replace("d6e", "ssev")
PG_CONTAINER = "embedded-ai-coding-postgres-1"


def psql(sql: str, *, tuples: bool = False) -> str:
    cmd = ["docker", "exec", "-i", PG_CONTAINER, "psql", "-U", "rag", "-d", "control",
           "-v", "ON_ERROR_STOP=1"]
    if tuples:
        cmd.append("-At")
    result = subprocess.run(cmd, input=sql, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=120)
    if result.returncode:
        raise RuntimeError(f"psql failed: {(result.stdout + result.stderr)[-500:]}")
    return result.stdout.strip()


def read_events(
    url: str, cookie: str, *, headers: dict[str, str] | None = None,
    want: int = 3, timeout: float = 15.0, with_cookie: bool = True,
) -> tuple[int, str, list[dict[str, str]]]:
    """读满 want 个事件就关闭连接（模拟断线）。"""
    request_headers = {"Accept": "text/event-stream", **(headers or {})}
    if with_cookie:
        request_headers["Cookie"] = cookie
    request = urllib.request.Request(url, headers=request_headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    events: list[dict[str, str]] = []
    try:
        response = opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Content-Type", ""), []
    status = response.status
    content_type = response.headers.get("Content-Type", "")
    current: dict[str, str] = {}
    deadline = time.monotonic() + timeout
    try:
        while len(events) < want and time.monotonic() < deadline:
            try:
                line = response.readline()
            except (TimeoutError, OSError):
                break
            if not line:
                break
            raw = line.decode("utf-8", errors="replace").rstrip("\r\n")
            if raw == "":
                if "id" in current:
                    events.append(current)
                current = {}
            elif raw.startswith(":"):
                continue  # keep-alive 注释
            elif ":" in raw:
                key, _, value = raw.partition(":")
                current[key] = value.lstrip(" ")
    finally:
        response.close()
    return status, content_type, events


def main() -> int:
    base = "http://127.0.0.1:8090"
    org, team, user = (str(uuid.uuid4()) for _ in range(3))
    project, conv = (str(uuid.uuid4()) for _ in range(2))
    other_team = str(uuid.uuid4())
    missing_ticket = str(uuid.uuid4())

    try:
        psql(CLEANUP)
        phash = subprocess.run(
            ["docker", "exec", "-i", "embedded-ai-coding-control-api-1", "python", "-c",
             f"from app.security import hash_password; print(hash_password({PASSWORD!r}))"],
            capture_output=True, text=True, timeout=60).stdout.strip()
        psql(f"""
insert into control.organizations (id, slug, name) values ('{org}','{ORG_SLUG}','SSE Verify');
insert into control.teams (id, org_id, slug, name) values ('{team}','{org}','{TEAM_SLUG}','SSE Team');
insert into control.users (id, email, password_hash, display_name)
  values ('{user}','{EMAIL}','{phash}','sse');
insert into control.team_memberships (team_id, user_id, role) values ('{team}','{user}','admin');
insert into control.projects (id, team_id, owner_id, slug, name)
  values ('{project}','{team}','{user}','ssev-proj','SSE Project');
insert into control.conversations (id, team_id, project_id, owner_id, title)
  values ('{conv}','{team}','{project}','{user}','ssev-conv');
""")

        import http.cookiejar

        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar))
        login = urllib.request.Request(
            base + "/api/v1/auth/login",
            data=json.dumps({"email": EMAIL, "password": PASSWORD}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with opener.open(login, timeout=10) as response:
            response.read()
        cookie = "; ".join(f"{c.name}={c.value}" for c in jar)

        code, created = post_json(
            base, f"/api/v1/teams/{team}/projects/{project}/tickets",
            {"conversation_id": conv, "idempotency_key": "ssev-t1",
             "request_hash": "r1", "policy_version": "v1", "prompt": "SSE probe"},
            cookie)
        if code != 201:
            print("create ticket failed:", code, created, file=sys.stderr)
            return 1
        ticket = created["id"]
        url = f"{base}/api/v1/teams/{team}/tickets/{ticket}/events"

        status, content_type, first = read_events(url, cookie, want=1, timeout=12)
        first_ids = [int(event["id"]) for event in first]

        # 两次连接之间插入一条新事件（直接落库，模拟 daemon 上报）。
        psql(f"""
insert into control.ticket_events
  (team_id, ticket_id, ticket_sequence, type, payload, content_class, emitted_at)
select '{team}', '{ticket}', coalesce(max(ticket_sequence), 0) + 1,
       'ticket.sse_probe', '{{"probe": 1}}'::jsonb, 'internal', now()
from control.ticket_events where ticket_id = '{ticket}';
""")
        max_sequence = int(psql(
            f"select max(ticket_sequence) from control.ticket_events "
            f"where ticket_id = '{ticket}'", tuples=True))

        status2, _, resumed = read_events(
            url, cookie, headers={"Last-Event-ID": str(first_ids[0])},
            want=max_sequence - first_ids[0], timeout=20)
        resumed_ids = [int(event["id"]) for event in resumed]

        status3, _, from_zero = read_events(
            url, cookie, headers={"Last-Event-ID": "not-a-number"}, want=1, timeout=12)
        status4, _, query_wins = read_events(
            url + f"?last_event_id={max_sequence}", cookie,
            headers={"Last-Event-ID": "1"}, want=1, timeout=4)

        no_auth, _, _ = read_events(
            url, cookie, want=1, timeout=8, with_cookie=False)
        cross_team, _, _ = read_events(
            f"{base}/api/v1/teams/{other_team}/tickets/{ticket}/events",
            cookie, want=1, timeout=8)
        missing, _, _ = read_events(
            f"{base}/api/v1/teams/{team}/tickets/{missing_ticket}/events",
            cookie, want=1, timeout=8)

        checks = [
            ("SSE stream is 200 text/event-stream",
             status == 200 and content_type.startswith("text/event-stream")),
            ("first connection replays history with numeric id",
             first_ids == [1] and first[0].get("event") == "ticket.created"),
            ("Last-Event-ID resume does not replay old events",
             status2 == 200 and resumed_ids
             and min(resumed_ids) > first_ids[0]),
            ("events inserted while disconnected are not lost",
             resumed_ids == list(range(first_ids[0] + 1, max_sequence + 1))),
            ("invalid Last-Event-ID falls back to full replay",
             status3 == 200 and from_zero and int(from_zero[0]["id"]) == 1),
            ("query last_event_id takes precedence over header",
             status4 == 200 and query_wins == []),
            ("unauthenticated SSE is 401", no_auth == 401),
            ("cross-team SSE is 404", cross_team == 404),
            ("missing ticket in same team is 404", missing == 404),
        ]
        failed = False
        for label, ok in checks:
            print(f"{'PASS' if ok else 'FAIL'}  {label}")
            failed |= not ok
        if failed:
            print("first:", first, "resumed:", resumed,
                  "max_sequence:", max_sequence, file=sys.stderr)
            return 1
        print("\n=== A0a SSE PASSED ===")
        return 0
    finally:
        try:
            psql(CLEANUP)
            print("fixture cleanup: OK")
        except RuntimeError as exc:
            print("fixture cleanup: FAILED", exc, file=sys.stderr)
            raise SystemExit(1) from exc


if __name__ == "__main__":
    raise SystemExit(main())
