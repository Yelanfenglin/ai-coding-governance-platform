"""K4 真实验证：DLQ 隔离 + 定向重放（真实 PG + Kafka + 常驻消费者）。

覆盖计划 §7 的关键行为：

1. 合约失败的坏消息被**两个组各自**写入本组 DLQ，且死信只带元数据（无原始正文）；
2. 内容冲突（同 event_id 不同正文）死信携带可重放的信封与 hash；
3. 毒消息不阻塞分区：后续消息照常处理；
4. 重放 CLI 默认 dry-run，不向 replay Topic 写任何消息；
5. 只重放统计组 → 统计投影补齐，**活动组不重复接收**；
6. 已成功处理的事件再次重放是 no-op（不重复计数）；
7. 被篡改的死信正文、以及无法通过合约校验的坏消息，重放时被明确拒绝；
8. 消费组订阅了「主 Topic + 本组 replay Topic」，DLQ Topic 为 1 分区 / 14 天保留。

前置：实验栈已启动且 control-api 开着 `CONTROL_KAFKA_EVENTS_ENABLED`。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import http.cookiejar
import json
import subprocess
import time
import uuid
from urllib import error, request

PASSWORD = "Kafka-k4-verify#2026"
COMPOSE_ROOT = "infra/kafka/compose.yaml"
PROJECT = "governance-kafka-lab"
MAIN_TOPIC = "lab.ticket-events.v1"
STATS_DLQ = "lab.ticket-events.stats.dlq.v1"
ACTIVITY_DLQ = "lab.ticket-events.activity.dlq.v1"
STATS_REPLAY = "lab.ticket-events.stats.replay.v1"
STATS_GROUP = "lab-ticket-stats-v1"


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
    line = f"{key}|{payload}" if key else payload
    cmd = ["docker", "exec", "-i", args.kafka_container, "/opt/kafka/bin/kafka-console-producer.sh",
           "--bootstrap-server", "kafka:9092", "--topic", MAIN_TOPIC]
    if key:
        cmd += ["--property", "parse.key=true", "--property", "key.separator=|"]
    return subprocess.run(cmd, input=line + "\n", capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=120)


def _consume_topic(args, topic: str, *, headers: bool = False) -> list[str]:
    cmd = ["docker", "exec", "-i", args.kafka_container,
           "/opt/kafka/bin/kafka-console-consumer.sh",
           "--bootstrap-server", "kafka:9092", "--topic", topic,
           "--from-beginning", "--timeout-ms", "5000"]
    if headers:
        cmd += ["--property", "print.headers=true"]
    result = subprocess.run(cmd, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=180)
    return [line for line in result.stdout.splitlines() if line.strip()]


def _consume_produce(args, topic: str, payload: str, key: str) -> None:
    cmd = ["docker", "exec", "-i", args.kafka_container,
           "/opt/kafka/bin/kafka-console-producer.sh",
           "--bootstrap-server", "kafka:9092", "--topic", topic,
           "--property", "parse.key=true", "--property", "key.separator=|"]
    subprocess.run(cmd, input=f"{key}|{payload}\n", capture_output=True, text=True,
                   encoding="utf-8", errors="replace", timeout=120)


def _dlq_records(args, topic: str) -> list[dict]:
    records = []
    for line in _consume_topic(args, topic):
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return records


def _wait(fn, predicate, timeout: float = 75.0, interval: float = 2.0):
    deadline = time.time() + timeout
    latest = None
    while time.time() < deadline:
        latest = fn()
        if predicate(latest):
            return latest
        time.sleep(interval)
    return latest


async def main_async() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:18090")
    parser.add_argument("--pg-container", default="governance-kafka-lab-postgres-1")
    parser.add_argument("--kafka-container", default="governance-kafka-lab-kafka-1")
    parser.add_argument("--api-container", default="governance-kafka-lab-control-api-1")
    parser.add_argument("--db", default="kafka_lab")
    parser.add_argument("--db-user", default="rag")
    args = parser.parse_args()

    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, ok, detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not ok else ""))

    suffix = uuid.uuid4().hex[:8]
    started = time.strftime("%Y-%m-%d %H:%M:%S%z")
    email = f"kafka-k4-{suffix}@verify.local"
    org, team, user, project, conversation = (str(uuid.uuid4()) for _ in range(5))
    tickets: list[str] = []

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

    def create_ticket() -> str:
        code, created = 0, {}
        for _ in range(3):
            code, created = send_http(
                "POST", f"/api/v1/teams/{team}/projects/{project}/tickets",
                {"conversation_id": conversation,
                 "idempotency_key": "k4-" + uuid.uuid4().hex,
                 "request_hash": uuid.uuid4().hex, "policy_version": "k4",
                 "prompt": "kafka k4 dlq/replay event"})
            if code == 201:
                tickets.append(created["id"])
                return created["id"]
            time.sleep(1)
        raise AssertionError((code, created))

    def stats_total() -> str:
        return _psql(args, (
            "select coalesce(sum(event_count),0) from control_lab.ticket_event_stats "
            f"where team_id='{team}' and event_type='ticket.created'"))

    def activity_rows() -> str:
        return _psql(args, (
            "select count(*) from control_lab.ticket_activity "
            f"where team_id='{team}' and event_type='ticket.created'"))

    def replay_for(failure_id: str) -> dict:
        result = subprocess.run(
            ["docker", "exec", args.api_container, "python", "-m", "app.kafka.replay",
             "--group", "stats", "--failure-id", failure_id, "--execute"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
        try:
            return json.loads(result.stdout.strip().splitlines()[-1])
        except (IndexError, json.JSONDecodeError):
            return {"error": (result.stdout + result.stderr)[-400:], "rejected": 0}

    try:
        _psql(args, (
            f"insert into control.organizations(id,slug,name) "
            f"  values('{org}','k4-{suffix}','K4');"
            f"insert into control.teams(id,org_id,slug,name) "
            f"  values('{team}','{org}','k4-team-{suffix}','K4');"
            f"insert into control.users(id,email,password_hash,display_name) "
            f"  values('{user}','{email}','{password_hash}','k4');"
            f"insert into control.team_memberships(team_id,user_id,role) "
            f"  values('{team}','{user}','admin');"
            f"insert into control.projects(id,team_id,owner_id,slug,name) "
            f"  values('{project}','{team}','{user}','k4-proj-{suffix}','K4');"
            f"insert into control.conversations(id,team_id,project_id,owner_id,title) "
            f"  values('{conversation}','{team}','{project}','{user}','K4');"
        ))
        code, login = await asyncio.to_thread(
            send_http, "POST", "/api/v1/auth/login", {"email": email, "password": PASSWORD})
        assert code == 200, (code, login)
        csrf = login["csrf_token"]

        first = create_ticket()
        create_ticket()

        up = _compose(args, "--profile", "relay", "--profile", "consumers", "up", "-d",
                      "relay", "consumer-stats", "consumer-activity")
        check("services started", up.returncode == 0, (up.stderr or up.stdout)[-400:])
        check("baseline projections reach 2",
              _wait(stats_total, lambda v: v == "2") == "2"
              and _wait(activity_rows, lambda v: v == "2") == "2",
              f"stats={stats_total()} activity={activity_rows()}")

        # ---- 1. 合约失败：坏消息进两组 DLQ，且只带元数据 ----
        bad = f"k4-not-json-{suffix}".encode()
        bad_sha = hashlib.sha256(bad).hexdigest()
        _produce(args, bad.decode(), key=f"{team}:{first}")
        stats_bad = _wait(
            lambda: [r for r in _dlq_records(args, STATS_DLQ) if r.get("record_sha256") == bad_sha],
            lambda v: bool(v))
        activity_bad = _wait(
            lambda: [r for r in _dlq_records(args, ACTIVITY_DLQ)
                     if r.get("record_sha256") == bad_sha],
            lambda v: bool(v))
        check("contract failure dead-lettered by both groups",
              bool(stats_bad) and bool(activity_bad),
              f"stats={len(stats_bad or [])} activity={len(activity_bad or [])}")
        record = (stats_bad or [{}])[0]
        check("contract dead letter keeps metadata only",
              record.get("error_category") == "contract"
              and record.get("event_id") is None
              and "envelope" not in record
              and f"k4-not-json-{suffix}" not in json.dumps(record),
              json.dumps(record, ensure_ascii=False)[:300])
        ledger = _psql(args, (
            "select count(*) from control_lab.consumer_dead_letters "
            f"where payload->>'record_sha256' = '{bad_sha}'"))
        check("dead letter indexed in the DB ledger", ledger == "2", f"rows={ledger}")

        # ---- 2. 内容冲突：死信携带可重放信封 ----
        stored = json.loads(_psql(args, (
            "select payload::text from control.domain_events "
            f"where team_id='{team}' and event_type='ticket.created' "
            "order by created_at limit 1")))
        conflict = dict(stored, ticket_sequence=int(stored["ticket_sequence"]) + 100)
        conflict_raw = json.dumps(conflict, sort_keys=True, separators=(",", ":")).encode()
        conflict_sha = hashlib.sha256(conflict_raw).hexdigest()
        _produce(args, conflict_raw.decode(), key=f"{team}:{first}")
        conflict_dlq = _wait(
            lambda: [r for r in _dlq_records(args, STATS_DLQ) if r.get("record_sha256") == conflict_sha],
            lambda v: bool(v))
        conflict_record = (conflict_dlq or [{}])[0]
        check("conflict dead letter carries a replayable envelope",
              conflict_record.get("error_category") == "conflict"
              and conflict_record.get("envelope_sha256")
              and (conflict_record.get("envelope") or {}).get("event_id") == stored["event_id"],
              json.dumps(conflict_record, ensure_ascii=False)[:300])

        # ---- 2b. 同一 event_id 的第二份冲突副本（不同 offset）必须能共存 ----
        _produce(args, conflict_raw.decode(), key=f"{team}:{first}")
        ledger_copies = _wait(
            lambda: _psql(args, (
                "select count(*) from control_lab.consumer_dead_letters "
                f"where consumer_id='{STATS_GROUP}' "
                f"  and event_id='{stored['event_id']}'")),
            lambda v: v == "2")
        dlq_copies = _wait(
            lambda: [r for r in _dlq_records(args, STATS_DLQ)
                     if r.get("record_sha256") == conflict_sha],
            lambda v: len(v) >= 2)
        check("a second conflict copy at a new offset is kept separate",
              ledger_copies == "2" and len(dlq_copies or []) >= 2,
              f"ledger={ledger_copies} dlq={len(dlq_copies or [])}")

        # ---- 2c. 夹带敏感扩展字段的信封只能留元数据 ----
        smuggled = dict(stored, prompt="k4-leak-canary-" + suffix)
        smuggled_raw = json.dumps(smuggled, sort_keys=True, separators=(",", ":")).encode()
        smuggled_sha = hashlib.sha256(smuggled_raw).hexdigest()
        _produce(args, smuggled_raw.decode(), key=f"{team}:{first}")
        smuggled_dlq = _wait(
            lambda: [r for r in _dlq_records(args, STATS_DLQ)
                     if r.get("record_sha256") == smuggled_sha],
            lambda v: bool(v))
        smuggled_record = (smuggled_dlq or [{}])[0]
        check("envelope with extra sensitive fields keeps metadata only",
              smuggled_record.get("error_category") == "contract"
              and "envelope" not in smuggled_record
              and f"k4-leak-canary-{suffix}" not in json.dumps(smuggled_record),
              json.dumps(smuggled_record, ensure_ascii=False)[:300])

        # ---- 2d. 非法枚举类型（from=[]）必须按合约拒绝，不能抛 TypeError 卡住分区 ----
        bad_enum = dict(stored, event_type="ticket.status_changed",
                        payload={"from": [], "to": "RUNNING"})
        enum_raw = json.dumps(bad_enum, sort_keys=True, separators=(",", ":")).encode()
        enum_sha = hashlib.sha256(enum_raw).hexdigest()
        _produce(args, enum_raw.decode(), key=f"{team}:{first}")
        enum_dlq = _wait(
            lambda: [r for r in _dlq_records(args, STATS_DLQ)
                     if r.get("record_sha256") == enum_sha],
            lambda v: bool(v))
        enum_record = (enum_dlq or [{}])[0]
        check("invalid enum type is dead-lettered, not raised",
              enum_record.get("error_category") == "contract"
              and "envelope" not in enum_record,
              json.dumps(enum_record, ensure_ascii=False)[:300])

        # ---- 3. 毒消息不阻塞分区 ----
        create_ticket()
        blocked = _wait(stats_total, lambda v: v == "3")
        check("poison message does not block the partition", blocked == "3",
              f"stats={blocked}")

        # ---- 4. dry-run 不写 replay Topic ----
        replay_before = len(_consume_topic(args, STATS_REPLAY, headers=True))
        dry = subprocess.run(
            ["docker", "exec", args.api_container, "python", "-m", "app.kafka.replay",
             "--group", "stats"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
        dry_result = json.loads(dry.stdout.strip().splitlines()[-1])
        replay_after = len(_consume_topic(args, STATS_REPLAY, headers=True))
        check("replay dry-run reports without publishing",
              dry_result["executed"] is False and dry_result["published"] == 0
              and dry_result["selected"] >= 2 and replay_after == replay_before,
              json.dumps(dry_result, ensure_ascii=False)[:300])

        # ---- 5. 只重放统计组：模拟该组收件记录/投影丢失后补齐 ----
        event_id = stored["event_id"]
        _wipe(args, [
            "delete from control.processed_events where "
            f"consumer_id='{STATS_GROUP}' and event_id='{event_id}'",
            "update control_lab.ticket_event_stats set event_count = event_count - 1 "
            f"where team_id='{team}' and event_type='ticket.created' and event_count > 0",
        ])
        lost_stats = stats_total()
        activity_before = activity_rows()
        replay_result = replay_for(conflict_record["failure_id"])
        restored = _wait(stats_total, lambda v: v == "3")
        check("targeted replay restores only the stats group",
              lost_stats == "2" and restored == "3"
              and replay_result.get("published") == 1
              and activity_rows() == activity_before,
              f"lost={lost_stats} restored={restored} replay={replay_result} "
              f"activity={activity_before}->{activity_rows()}")

        replay_lines = _consume_topic(args, STATS_REPLAY, headers=True)
        check("replay message carries original position headers",
              any(conflict_record["failure_id"] in line and "replay_id" in line
                  for line in replay_lines),
              "\n".join(replay_lines)[:300])

        # ---- 6. 重复重放是 no-op ----
        again = replay_for(conflict_record["failure_id"])
        time.sleep(4)
        check("replaying an already handled event is a no-op",
              again.get("published") == 1 and stats_total() == "3",
              f"replay={again} stats={stats_total()}")

        # ---- 7. 篡改的死信被拒绝 ----
        forged = dict(conflict_record)
        forged["failure_id"] = str(uuid.uuid4())
        forged["envelope_sha256"] = "0" * 64
        _consume_produce(args, STATS_DLQ, json.dumps(forged, ensure_ascii=False),
                         key=forged["failure_id"])
        forged_run = replay_for(forged["failure_id"])
        check("tampered dead letter body is refused",
              forged_run.get("rejected") == 1 and forged_run.get("published") == 0,
              json.dumps(forged_run, ensure_ascii=False)[:300])

        # ---- 8. 合约不通过的坏消息不会被自动重放 ----
        bad_run = replay_for(record.get("failure_id"))
        check("contract-broken message cannot be auto replayed",
              bad_run.get("rejected") == 1 and bad_run.get("published") == 0,
              json.dumps(bad_run, ensure_ascii=False)[:300])

        # ---- 9. 订阅与 Topic 配置 ----
        groups = subprocess.run(
            ["docker", "exec", args.kafka_container, "/opt/kafka/bin/kafka-consumer-groups.sh",
             "--bootstrap-server", "kafka:9092", "--describe", "--group", STATS_GROUP],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60).stdout
        check("consumer subscribes to its own replay topic",
              "stats.replay.v1" in groups and MAIN_TOPIC in groups, groups[:300])
        describe = subprocess.run(
            ["docker", "exec", args.kafka_container, "/opt/kafka/bin/kafka-topics.sh",
             "--bootstrap-server", "kafka:9092", "--describe", "--topic", STATS_DLQ],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60).stdout
        check("DLQ topic is single-partition with 14-day retention",
              "PartitionCount: 1" in describe and "retention.ms=1209600000" in describe,
              describe[:300])
    finally:
        _compose(args, "--profile", "consumers", "--profile", "relay",
                 "stop", "consumer-stats", "consumer-activity", "relay")
        _wipe(args, [
            f"delete from control_lab.ticket_activity where team_id='{team}'",
            f"delete from control_lab.ticket_event_stats where team_id='{team}'",
        ])
        _wipe(args, [
            "delete from control.processed_events where event_id in "
            f"(select event_id from control.domain_events where team_id='{team}')",
            "delete from control_lab.consumer_dead_letters where created_at >= "
            f"'{started}'",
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

    passed = sum(1 for _, ok, _ in checks if ok)
    print(f"\nK4: {passed}/{len(checks)} checks passed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main_async()))
