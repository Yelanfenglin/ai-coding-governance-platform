"""A1b 自动化规则：真实容器端到端验收。

覆盖：规则 CRUD、触发器建「待确认工单」（auto_created + 默认 pending 审批）、
审批门禁阻断/放行派工、幂等、不匹配、跨团队 404、清理。
仅用镜像（无 docker cp）；需要嵌入式 PG + control-api 容器在运行。

用法：
  python scripts/verify_a1b_automation.py [--base-url URL] [--pg-container C] \
        [--api-container C] [--db DB] [--db-user U]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from urllib import error, request

from control_e2e import apply_csrf

ROOT = Path(__file__).resolve().parents[1]

EMAIL = "a1b@verify.local"
PASSWORD = "a1b-verify-password"
ORG_SLUG = "a1b-org"
TEAM_SLUG = "a1b-team"


def psql(args, sql: str, *, at: bool = False) -> subprocess.CompletedProcess:
    cmd = ["docker", "exec", "-i", args.pg_container, "psql", "-U", args.db_user,
           "-d", args.db, "-v", "ON_ERROR_STOP=1"]
    if at:
        cmd.append("-At")
    return subprocess.run(cmd, input=sql, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=120)


def _http(method: str, base: str, path: str, *, body=None, cookie: str | None = None):
    headers = {"Cookie": cookie} if cookie else {}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    headers = apply_csrf(headers, method, cookie=cookie)
    req = request.Request(base + path, data=data, headers=headers, method=method)
    opener = request.build_opener(request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode() or "{}")


def get_json(base, path, cookie):
    return _http("GET", base, path, cookie=cookie)


def post_json(base, path, body, cookie):
    return _http("POST", base, path, body=body, cookie=cookie)


def delete_json(base, path, cookie):
    return _http("DELETE", base, path, cookie=cookie)


def _team_pred(team_ident: str) -> str:
    import re as _re
    if _re.fullmatch(r"[0-9a-fA-F-]{36}", team_ident):
        return f"id = '{team_ident}'"
    return f"slug = '{team_ident}'"


def wipe_team(args, team_ident: str) -> None:
    """按 team（slug 或 uuid）级联清理其下所有子表；每条独立执行、忽略错误。

    避免「多语句一条失败整体中断」导致跨运行残留（见首版清理缺陷）。
    """
    pred = _team_pred(team_ident)
    team_id_sub = f"(select id from control.teams where {pred})"
    statements = [
        f"delete from control.approvals where ticket_id in "
        f"(select id from control.tickets where team_id in {team_id_sub})",
        f"delete from control.ticket_events where team_id in {team_id_sub}",
        f"delete from control.artifacts where ticket_id in "
        f"(select id from control.tickets where team_id in {team_id_sub})",
        f"delete from control.dispatch_commands where team_id in {team_id_sub}",
        f"delete from control.workspace_bindings where project_id in "
        f"(select id from control.projects where team_id in {team_id_sub})",
        f"delete from control.assignments where team_id in {team_id_sub}",
        f"delete from control.tickets where team_id in {team_id_sub}",
        f"delete from control.conversations where team_id in {team_id_sub}",
        f"delete from control.automation_rules where team_id in {team_id_sub}",
        f"delete from control.projects where team_id in {team_id_sub}",
        f"delete from control.team_memberships where team_id in {team_id_sub}",
        f"delete from control.audit_events where team_id in {team_id_sub}",
        f"delete from control.teams where {pred}",
    ]
    for sql in statements:
        psql(args, sql)  # 忽略返回码，逐条推进


def wipe_all(args) -> None:
    """按 a1b- 前缀 sweep 所有历史残留团队，避免跨运行污染。"""

    import re as _re

    out = psql(
        args,
        "select coalesce(string_agg(slug, ', '), '') from control.teams "
        "where slug like 'a1b-%'",
    ).stdout or ""
    for slug in _re.findall(r"a1b-[a-z0-9-]+", out):
        wipe_team(args, slug)


def wipe_org_user(args, org_ident: str, email: str) -> None:
    for sql in (
        f"delete from control.organizations where slug = '{org_ident}'",
        f"delete from control.users where email = '{email}'",
    ):
        psql(args, sql)


async def main_async() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8090")
    parser.add_argument("--pg-container", default="embedded-ai-coding-postgres-1")
    parser.add_argument("--api-container", default="embedded-ai-coding-control-api-1")
    parser.add_argument("--db", default="control")
    parser.add_argument("--db-user", default="rag")
    args = parser.parse_args()

    results: list[tuple[str, bool]] = []

    def check(name: str, ok: bool, detail: str = "") -> bool:
        results.append((name, ok))
        status = "PASS" if ok else "FAIL"
        print(f"[{status}] {name}" + (f" -- {detail}" if detail and not ok else ""))
        return ok

    org, team, user = (str(uuid.uuid4()) for _ in range(3))
    project = str(uuid.uuid4())

    try:
        wipe_team(args, TEAM_SLUG)
        wipe_all(args)
        wipe_org_user(args, ORG_SLUG, EMAIL)

        incarnation = psql(
            args, "select incarnation_id from control.cluster_meta where id").stdout.strip()
        env = {**os.environ, "CONTROL_EXPECTED_INCARNATION": incarnation}
        r = subprocess.run(["docker", "compose", "up", "-d", "control-api"],
                           cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=180)
        if r.returncode:
            print("compose up failed:", (r.stdout + r.stderr)[-400:], file=sys.stderr)
            return 1
        for _ in range(30):
            st = subprocess.run(
                ["docker", "inspect", "-f", "{{.State.Health.Status}}", args.api_container],
                capture_output=True, text=True).stdout.strip()
            if st == "healthy":
                break
            await asyncio.sleep(2)
        psql(args, "update control.cluster_meta set dispatch_enabled = true where id;")

        h = subprocess.run(
            ["docker", "exec", "-i", args.api_container, "python", "-c",
             f"from app.security import hash_password; print(hash_password({PASSWORD!r}))"],
            capture_output=True, text=True, timeout=60)
        phash = h.stdout.strip()
        fixture = f"""
insert into control.organizations (id, slug, name) values ('{org}','{ORG_SLUG}','A1b Verify');
insert into control.teams (id, org_id, slug, name) values ('{team}','{org}','{TEAM_SLUG}','A1b Team');
insert into control.users (id, email, password_hash, display_name)
  values ('{user}','{EMAIL}','{phash}','a1b');
insert into control.team_memberships (team_id, user_id, role) values ('{team}','{user}','admin');
insert into control.projects (id, team_id, owner_id, slug, name)
  values ('{project}','{team}','{user}','a1b-proj','A1b Project');
"""
        if psql(args, fixture).returncode:
            print("fixture failed", file=sys.stderr)
            return 1

        import http.cookiejar
        jar = http.cookiejar.CookieJar()
        opener = request.build_opener(
            request.ProxyHandler({}), request.HTTPCookieProcessor(jar))
        login = request.Request(
            args.base_url + "/api/v1/auth/login",
            data=json.dumps({"email": EMAIL, "password": PASSWORD}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with opener.open(login, timeout=10) as resp:
            resp.read()
        cookie = "; ".join(f"{c.name}={c.value}" for c in jar)
        base = args.base_url

        # 1. 创建匹配规则（issue_opened, repo=org/repo）
        code, created = post_json(
            base, f"/api/v1/teams/{team}/automation/rules",
            {"name": "bug-issues", "enabled": True, "trigger_source": "issue_opened",
             "match": {"repo": "org/repo", "labels_include": ["bug"]},
             "action": {"project_slug": "a1b-proj",
                        "prompt_template": "Triage {{title}} by {{author}}",
                        "prompt_class": "internal", "requires_approval": True}},
            cookie)
        rule_id = created.get("id")
        check("create rule", code == 201 and bool(rule_id), f"{code} {created}")

        # 2. 列出规则（含刚建的规则）
        code, listed = get_json(base, f"/api/v1/teams/{team}/automation/rules", cookie)
        rules = listed.get("rules", [])
        check("list rules shows 1", code == 200 and len(rules) == 1, f"{code} {len(rules)}")

        # 4. 触发器：命中规则 -> 建待确认工单（auto_created + pending 审批）
        code, trig = post_json(
            base, f"/api/v1/teams/{team}/automation/triggers",
            {"source": "issue_opened", "external_id": "ISSUE-1", "repo": "org/repo",
             "title": "panic on boot", "author": "alice", "labels": ["bug"],
             "rule_id": rule_id}, cookie)
        tk = (trig.get("tickets") or [{}])[0]
        ticket_id = tk.get("id")
        check("trigger creates ticket", code == 200 and bool(ticket_id) and trig.get("matched") == 1,
              f"{code} {trig}")
        check("ticket auto_created", tk.get("auto_created") is True, str(tk))
        check("ticket requires_approval", tk.get("requires_approval") is True, str(tk))

        # 5. GET 工单含 auto_created
        code, got = get_json(base, f"/api/v1/teams/{team}/tickets/{ticket_id}", cookie)
        check("get ticket auto_created", code == 200 and got.get("auto_created") is True,
              f"{code} {got.get('auto_created')}")

        # 6. 工单存在 pending 审批（待确认）
        code, apps = get_json(base, f"/api/v1/teams/{team}/tickets/{ticket_id}/approvals", cookie)
        pending = [a for a in apps.get("approvals", []) if a.get("status") == "pending"]
        check("ticket has pending approval", code == 200 and len(pending) == 1, f"{code} {apps}")

        # 7. 派工被审批门禁阻断 409 approval_required
        code, disp = post_json(
            base, f"/api/v1/teams/{team}/tickets/{ticket_id}/dispatch",
            {"device_id": str(uuid.uuid4()), "workspace_binding_id": str(uuid.uuid4())}, cookie)
        blocked = code == 409 and (disp.get("detail") or {}).get("code") == "approval_required"
        check("dispatch blocked by pending approval", blocked, f"{code} {disp}")

        # 8. 管理员批准
        approval_id = pending[0]["id"]
        code, decided = post_json(
            base, f"/api/v1/teams/{team}/approvals/{approval_id}/decide",
            {"decision": "approved"}, cookie)
        check("approve decision", code == 200 and decided.get("status") == "approved",
              f"{code} {decided}")

        # 9. 再次派工不再被 approval_required 阻断（门禁放行；无设备故 404 绑定，但非审批拦截）
        code, disp2 = post_json(
            base, f"/api/v1/teams/{team}/tickets/{ticket_id}/dispatch",
            {"device_id": str(uuid.uuid4()), "workspace_binding_id": str(uuid.uuid4())}, cookie)
        unblocked = not (code == 409 and (disp2.get("detail") or {}).get("code") == "approval_required")
        check("dispatch unblocked after approval", unblocked, f"{code} {disp2}")

        # 10. 幂等：相同 (source, external_id) 再触发不重复建单
        before = len(get_json(base, f"/api/v1/teams/{team}/projects/{project}/tickets", cookie)[1]
                     .get("tickets", []))
        code, trig2 = post_json(
            base, f"/api/v1/teams/{team}/automation/triggers",
            {"source": "issue_opened", "external_id": "ISSUE-1", "repo": "org/repo",
             "title": "panic on boot", "author": "alice", "labels": ["bug"],
             "rule_id": rule_id}, cookie)
        after = len(get_json(base, f"/api/v1/teams/{team}/projects/{project}/tickets", cookie)[1]
                    .get("tickets", []))
        idem = (trig2.get("tickets") or [{}])[0].get("idempotent") is True
        check("idempotent trigger no duplicate", code == 200 and idem and after == before,
              f"{code} before={before} after={after} idem={idem}")

        # 11. 不带 rule_id、事件不匹配任何规则 -> 0 命中（验证 match 机制为负向）
        before_nomatch = len(get_json(base, f"/api/v1/teams/{team}/projects/{project}/tickets", cookie)[1]
                              .get("tickets", []))
        code, trig3 = post_json(
            base, f"/api/v1/teams/{team}/automation/triggers",
            {"source": "issue_opened", "external_id": "ISSUE-2", "repo": "nowhere",
             "title": "x", "author": "y"}, cookie)
        after_nomatch = len(get_json(base, f"/api/v1/teams/{team}/projects/{project}/tickets", cookie)[1]
                             .get("tickets", []))
        check("no rule matches -> nothing created",
              code == 200 and trig3.get("matched") == 0 and after_nomatch == before_nomatch,
              f"{code} {trig3} before={before_nomatch} after={after_nomatch}")

        # 11b. 幂等作用域：同事件命中两条规则 -> 两张不同工单（不能合并成一张）
        post_json(
            base, f"/api/v1/teams/{team}/automation/rules",
            {"name": "issue-second", "enabled": True, "trigger_source": "issue_opened",
             "match": {"repo": "org/repo"},
             "action": {"project_slug": "a1b-proj", "requires_approval": False}}, cookie)
        code, multi = post_json(
            base, f"/api/v1/teams/{team}/automation/triggers",
            {"source": "issue_opened", "external_id": "ISSUE-MULTI", "repo": "org/repo",
             "title": "multi", "author": "z", "labels": ["bug"]}, cookie)
        multi_ids = {t.get("id") for t in multi.get("tickets", [])}
        check("same event matches two rules -> two tickets",
              code == 200 and multi.get("matched") == 2 and len(multi_ids) == 2,
              f"{code} {multi}")

        # 11c. 幂等作用域：同 external_id、不同 repo -> 两张不同工单
        post_json(
            base, f"/api/v1/teams/{team}/automation/rules",
            {"name": "pr-any", "enabled": True, "trigger_source": "pr_opened",
             "match": {},
             "action": {"project_slug": "a1b-proj", "requires_approval": False}}, cookie)
        _, pr_a = post_json(
            base, f"/api/v1/teams/{team}/automation/triggers",
            {"source": "pr_opened", "external_id": "pr-1", "repo": "repo-a", "title": "a"}, cookie)
        _, pr_b = post_json(
            base, f"/api/v1/teams/{team}/automation/triggers",
            {"source": "pr_opened", "external_id": "pr-1", "repo": "repo-b", "title": "b"}, cookie)
        pr_a_ids = {t.get("id") for t in pr_a.get("tickets", [])}
        pr_b_ids = {t.get("id") for t in pr_b.get("tickets", [])}
        check("same pr id different repo -> two tickets",
              len(pr_a_ids) == 1 and len(pr_b_ids) == 1 and pr_a_ids != pr_b_ids,
              f"a={pr_a_ids} b={pr_b_ids}")

        # 12. 跨团队 404（用户非成员）
        code, _ = post_json(
            base, f"/api/v1/teams/{uuid.uuid4()}/automation/triggers",
            {"source": "manual", "title": "x"}, cookie)
        check("cross-team trigger 404", code == 404, f"{code}")

        # 13. delete_rule 204
        code, _ = delete_json(base, f"/api/v1/teams/{team}/automation/rules/{rule_id}", cookie)
        check("delete rule", code == 204, f"{code}")

    finally:
        wipe_team(args, team)
        wipe_all(args)
        wipe_org_user(args, ORG_SLUG, EMAIL)

    passed = sum(1 for _, ok in results if ok)
    total = len(results)
    print(f"\nA1b automation: {passed}/{total} checks passed")
    return 0 if passed == total else 1


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main_async()))
    finally:
        try:
            from e2e_env import restore_environment

            restore_environment()
        except Exception as exc:  # noqa: BLE001 - 清理失败不能掩盖测试结论
            print(f"environment restore failed: {exc}", file=sys.stderr)
