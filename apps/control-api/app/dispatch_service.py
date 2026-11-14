"""派工/claim/ack 的服务端语义（D5-3）。

三条容易踩的约束：
1. assignments 有 FORCE RLS，WSS 会话必须先由 device_team_grants 反查 team_id，
   再 set_config('app.team_id', ...)，否则查询恒 0 行；
2. claim 是 CAS（state='OFFERED' AND lease_epoch=:epoch），正常 claim 不改 epoch；
3. 重复 claim 直接回当前状态，不新建 execution lease、不追加重复事件。
"""

from __future__ import annotations

import hashlib
import json
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .crypto import PromptCipherError, decrypt_prompt
from .dispatch_gate import evaluate_dispatch_gate
from .events import append_ticket_event, ensure_stream_cursor

#: execution lease 时长；与 claim 创建租约时的 `interval '1 hour'` 保持一致。
EXECUTION_LEASE_SECONDS = 3600

ACTIVE_STATES = ("OFFERED", "CLAIMED", "RUNNING", "INTERRUPTED", "RECONCILING")
CLAIMED_STATES = ("CLAIMED", "RUNNING")
RETRYABLE_STATES = ("FAILED", "INTERRUPTED")
EXECUTING_STATES = ("CLAIMED", "RUNNING")
TERMINAL_TICKET = ("COMPLETED", "CANCELLED", "FAILED")


async def team_for_device(session: AsyncSession, device_id: UUID | str) -> UUID | None:
    row = (
        await session.execute(
            text(
                "select team_id from control.device_team_grants "
                "where device_id = :d and status = 'active' "
                "order by granted_at limit 1"
            ),
            {"d": str(device_id)},
        )
    ).first()
    return row[0] if row else None


async def bind_team(session: AsyncSession, team_id: UUID | str) -> None:
    await session.execute(
        text("select set_config('app.team_id', :v, true)"), {"v": str(team_id)}
    )


async def claim_assignment(
    session: AsyncSession, *, device_id: UUID | str, assignment_id: UUID | str, lease_epoch: int
) -> dict[str, object]:
    team_id = await team_for_device(session, device_id)
    if team_id is None:
        return {"ok": False, "code": 4403, "detail": "device has no active team grant"}
    await bind_team(session, team_id)

    # §3.4：offer 和 claim 每次都要过同一道恢复门禁，不能只在派工入口检查。
    gate = await evaluate_dispatch_gate(session)
    if not gate.allowed:
        return {"ok": False, "code": 4409,
                "detail": f"dispatch gate closed: {gate.reason}"}

    row = (
        await session.execute(
            text(
                "select ticket_id, state, lease_epoch, attempt_no "
                "from control.assignments "
                "where id = :a and team_id = :t and device_id = :d"
            ),
            {"a": str(assignment_id), "t": str(team_id), "d": str(device_id)},
        )
    ).first()
    if row is None:
        return {"ok": False, "code": 4403, "detail": "assignment not found for this device"}

    ticket_id, state, epoch, attempt_no = row[0], str(row[1]), int(row[2]), int(row[3])
    if state in CLAIMED_STATES:
        # 重复 claim：直接回当前 claim，不新建 lease、不递增 epoch。
        return {
            "ok": True, "already": True, "assignment_id": str(assignment_id),
            "ticket_id": str(ticket_id), "lease_epoch": epoch, "state": state,
        }
    if state != "OFFERED":
        return {"ok": False, "code": 409, "detail": f"assignment is {state}, not OFFERED"}
    if epoch != int(lease_epoch):
        return {"ok": False, "code": 409, "detail": "stale lease epoch"}

    changed = (
        await session.execute(
            text(
                "update control.assignments set state = 'CLAIMED', claimed_at = now() "
                "where id = :a and team_id = :t and device_id = :d "
                "  and state = 'OFFERED' and lease_epoch = :e returning id"
            ),
            {"a": str(assignment_id), "t": str(team_id), "d": str(device_id), "e": epoch},
        )
    ).first()
    if changed is None:
        return {"ok": False, "code": 409, "detail": "claim lost the race"}

    await session.execute(
        text(
            "insert into control.assignment_leases "
            "(assignment_id, lease_kind, owner, lease_epoch, expires_at) "
            "values (:a, 'execution', :o, :e, now() + interval '1 hour') "
            "on conflict (assignment_id, lease_kind) do update "
            "set owner = excluded.owner, lease_epoch = excluded.lease_epoch, "
            "    expires_at = excluded.expires_at, updated_at = now()"
        ),
        {"a": str(assignment_id), "o": str(device_id), "e": epoch},
    )
    await session.execute(
        text(
            "update control.dispatch_commands set state = 'acked', ack_at = now() "
            "where assignment_id = :a and kind = 'offer' and state in ('pending', 'sent')"
        ),
        {"a": str(assignment_id)},
    )
    await ensure_stream_cursor(session, ticket_id)
    sequence = await append_ticket_event(
        session,
        team_id=team_id,
        ticket_id=ticket_id,
        event_type="ticket.assignment_claimed",
        payload={"assignment_id": str(assignment_id), "attempt_no": attempt_no,
                 "lease_epoch": epoch},
        assignment_id=assignment_id,
    )
    await session.commit()
    return {
        "ok": True, "already": False, "assignment_id": str(assignment_id),
        "ticket_id": str(ticket_id), "lease_epoch": epoch, "ticket_sequence": sequence,
    }


async def renew_execution_leases(
    session: AsyncSession, *, device_id: UUID | str,
    ttl_seconds: int = EXECUTION_LEASE_SECONDS,
) -> int:
    """心跳续租：把该设备的 execution lease 到期时间推到 now()+ttl。

    按 `assignment_leases.owner`（claim 时写入 device_id）续租，**不 join assignments**：
    assignments 有 FORCE RLS，而心跳会话没有租户上下文，join 会被过滤成 0 行。
    assignment_leases 本身无 RLS，按 owner 更新即可；不续租的话长任务会在
    1 小时后被 reconcile 误判失联。
    """
    result = await session.execute(
        text(
            "update control.assignment_leases "
            "set expires_at = now() + make_interval(secs => :ttl), updated_at = now() "
            "where lease_kind = 'execution' and owner = :d"
        ),
        {"ttl": int(ttl_seconds), "d": str(device_id)},
    )
    await session.commit()
    return result.rowcount or 0


async def ack_events(
    session: AsyncSession, *, device_id: UUID | str, assignment_id: UUID | str,
    lease_epoch: int, events: list[dict[str, object]],
) -> dict[str, object]:
    """接受 epoch 匹配的事件上报：活跃 attempt，或**已被本 ticket 取代前**的终态 attempt。

    交付确认与执行状态解耦：事件回传失败、终态却已 ack 时，重连补发必须被接受
    （否则事件永久滞留本地）。但若该 attempt 已被**更高 attempt_no 的重排**取代，
    迟到的旧事件仍拒绝，避免污染新 attempt 的序号。事件按 `source_event_id` 去重，
    重复补发不会产生重复行。
    """
    team_id = await team_for_device(session, device_id)
    if team_id is None:
        return {"ok": False, "code": 4403, "detail": "device has no active team grant"}
    await bind_team(session, team_id)
    row = (
        await session.execute(
            text(
                "select a.ticket_id from control.assignments a "
                "where a.id = :a and a.team_id = :t and a.device_id = :d "
                "  and a.lease_epoch = :e "
                "  and (a.state in ('CLAIMED', 'RUNNING') "
                "       or (a.state in ('FAILED', 'FINISHED', 'CANCELLED', 'INTERRUPTED') "
                "           and not exists ("
                "             select 1 from control.assignments b "
                "             where b.ticket_id = a.ticket_id "
                "               and b.attempt_no > a.attempt_no)))"
            ),
            {"a": str(assignment_id), "t": str(team_id), "d": str(device_id),
             "e": int(lease_epoch)},
        )
    ).first()
    if row is None:
        return {"ok": False, "code": 409,
                "detail": "stale lease epoch or assignment is not active"}
    ticket_id = row[0]

    await session.execute(
        text(
            # 只确认 offer 命令；cancel 命令必须由 cancel_ack 确认，
            # 否则普通事件 ACK 会把取消命令标成 acked，绕过 retry 的「取消未确认」拦截。
            "update control.dispatch_commands set state = 'acked', ack_at = now() "
            "where assignment_id = :a and kind = 'offer' and state in ('pending', 'sent')"
        ),
        {"a": str(assignment_id)},
    )
    await ensure_stream_cursor(session, ticket_id)
    sequences: list[int] = []
    for event in events:
        sequences.append(
            await append_ticket_event(
                session,
                team_id=team_id,
                ticket_id=ticket_id,
                event_type=str(event.get("type") or "ticket.daemon_event"),
                payload=dict(event.get("payload") or {}),
                source_event_id=str(event["event_id"]) if event.get("event_id") else None,
                source_sequence=int(event["sequence"]) if event.get("sequence") is not None else None,
                assignment_id=assignment_id,
            )
        )
    await session.commit()
    return {"ok": True, "ticket_sequences": sequences}


async def retry_assignment(
    session: AsyncSession, *, team_id: UUID | str, ticket_id: UUID | str
) -> dict[str, object]:
    """重排：只允许 FAILED / INTERRUPTED，且 effect_status 不为 unknown。

    新 attempt 必须同时递增 attempt_no 和 lease_epoch；旧 epoch 的 claim/ack 随旧
    assignment 状态失效而被拒。effect_status='unknown' 表示副作用未确认，禁止自动重派。
    """
    gate = await evaluate_dispatch_gate(session)
    if not gate.allowed:
        return {"ok": False, "code": 409, "detail": f"dispatch gate closed: {gate.reason}"}

    ticket = (
        await session.execute(
            text(
                "select status, prompt_storage, project_id from control.tickets "
                "where id = :id and team_id = :t"
            ),
            {"id": str(ticket_id), "t": str(team_id)},
        )
    ).first()
    if ticket is None:
        return {"ok": False, "code": 404, "detail": "ticket not found"}
    if str(ticket[1]) == "purged":
        return {"ok": False, "code": 410, "detail": "prompt purged"}
    project_id = ticket[2]

    latest = (
        await session.execute(
            text(
                "select id, attempt_no, lease_epoch, state, effect_status, device_id, "
                "       workspace_binding_id, workspace_identity_hash "
                "from control.assignments where team_id = :t and ticket_id = :ticket "
                "order by attempt_no desc limit 1"
            ),
            {"t": str(team_id), "ticket": str(ticket_id)},
        )
    ).first()
    if latest is None:
        return {"ok": False, "code": 409, "detail": "no previous attempt to retry"}
    state, effect = str(latest[3]), str(latest[4])
    if state not in RETRYABLE_STATES:
        return {"ok": False, "code": 409, "detail": f"attempt is {state}, not retryable"}
    if effect == "unknown":
        return {"ok": False, "code": 409,
                "detail": "effect status unknown; manual reconcile required"}

    attempt_no = int(latest[1]) + 1
    lease_epoch = int(latest[2]) + 1
    device_id, binding_id, identity_hash = latest[5], latest[6], latest[7]

    # INTERRUPTED 可能是「已发取消、等 daemon 确认停止」。此时 daemon 可能仍在执行，
    # 直接结束旧 attempt 会提前释放工作区，新任务就能在同一 workspace 上跑（双执行）。
    # 必须等取消 ack 收口后再允许重排。
    if state == "INTERRUPTED":
        pending_cancel = (
            await session.execute(
                text(
                    "select 1 from control.dispatch_commands "
                    "where assignment_id = :a and kind = 'cancel' "
                    "  and state in ('pending', 'sent') limit 1"
                ),
                {"a": str(latest[0])},
            )
        ).first()
        if pending_cancel is not None:
            return {"ok": False, "code": 409,
                    "detail": "cancel in progress; wait for daemon stop confirmation before retry"}

    # 旧 attempt 若仍是 INTERRUPTED，它仍在活跃部分唯一索引里；不先结束旧 attempt，
    # 新 OFFERED 会撞 assignments_active_binding_uniq（此前直接 500）。
    # 语义上旧 attempt 已被本次重排取代，置 FAILED 并从活跃集合移除。
    if state == "INTERRUPTED":
        await session.execute(
            text(
                "update control.assignments set state = 'FAILED', finished_at = now() "
                "where id = :a and state = 'INTERRUPTED' returning id"
            ),
            {"a": str(latest[0])},
        )

    event_id = uuid4()
    await session.execute(
        text(
            "insert into control.domain_events "
            "(event_id, team_id, event_type, aggregate_type, aggregate_id, payload) "
            "values (:e, :t, 'ticket.assignment_retry_requested', 'ticket', :a, "
            "        cast(:p as jsonb))"
        ),
        {
            "e": str(event_id), "t": str(team_id), "a": str(ticket_id),
            "p": json.dumps({"ticket_id": str(ticket_id), "attempt_no": attempt_no,
                             "lease_epoch": lease_epoch, "previous_state": state}),
        },
    )
    assignment_id = uuid4()
    try:
        await session.execute(
            text(
                "insert into control.assignments "
                "(id, team_id, ticket_id, project_id, device_id, workspace_binding_id, "
                " workspace_identity_hash, attempt_no, state, lease_epoch) "
                "values (:id, :t, :ticket, :project, :device, :wb, :hash, :attempt, "
                "        'OFFERED', :epoch)"
            ),
            {
                "id": str(assignment_id), "t": str(team_id), "ticket": str(ticket_id),
                "project": str(project_id), "device": str(device_id),
                "wb": str(binding_id), "hash": identity_hash,
                "attempt": attempt_no, "epoch": lease_epoch,
            },
        )
    except IntegrityError:
        # 同一 device+workspace 仍有别的活跃 attempt（并发/未收敛）：保留工作区互斥，
        # 整笔重排回滚（含此前写入的 domain_event），返回可重试的 409。
        await session.rollback()
        return {"ok": False, "code": 409,
                "detail": "workspace still occupied by another active attempt"}
    command_key = hashlib.sha256(f"{event_id}:offer".encode()).hexdigest()
    await session.execute(
        text(
            "insert into control.dispatch_commands "
            "(team_id, assignment_id, device_id, command_key, source_event_id, kind, state, "
            " expires_at) "
            "values (:t, :a, :d, :k, :e, 'offer', 'pending', now() + interval '5 minutes')"
        ),
        {"t": str(team_id), "a": str(assignment_id), "d": str(device_id),
         "k": command_key, "e": str(event_id)},
    )
    await session.execute(
        text(
            "update control.tickets set status = 'DISPATCHING', updated_at = now() "
            "where id = :id and team_id = :t"
        ),
        {"id": str(ticket_id), "t": str(team_id)},
    )
    await ensure_stream_cursor(session, ticket_id)
    sequence = await append_ticket_event(
        session,
        team_id=team_id,
        ticket_id=ticket_id,
        event_type="ticket.assignment_retried",
        payload={"assignment_id": str(assignment_id), "attempt_no": attempt_no,
                 "lease_epoch": lease_epoch, "previous_state": state},
        assignment_id=assignment_id,
    )
    await session.commit()
    return {
        "ok": True, "assignment_id": str(assignment_id), "attempt_no": attempt_no,
        "lease_epoch": lease_epoch, "ticket_sequence": sequence,
        "device_id": str(device_id),
    }


async def cancel_ticket(
    session: AsyncSession, *, team_id: UUID | str, ticket_id: UUID | str, reason: str = ""
) -> dict[str, object]:
    """取消工单。

    - 无活跃 attempt：ticket 直接 CANCELLED；
    - attempt 还未 claim（OFFERED 等）：assignment + ticket 一起 CANCELLED，不发命令；
    - 已 CLAIMED/RUNNING：assignment 置 INTERRUPTED、发 cancel 命令、ticket CANCELLING，
      等 daemon cancel_ack 再收口（避免服务端单方面宣告已停）。
    """
    ticket = (
        await session.execute(
            text(
                "select status, prompt_storage from control.tickets "
                "where id = :id and team_id = :t"
            ),
            {"id": str(ticket_id), "t": str(team_id)},
        )
    ).first()
    if ticket is None:
        return {"ok": False, "code": 404, "detail": "ticket not found"}
    status = str(ticket[0])
    if status in TERMINAL_TICKET:
        return {"ok": False, "code": 409, "detail": f"ticket is already {status}"}

    latest = (
        await session.execute(
            text(
                "select id, state, lease_epoch, device_id from control.assignments "
                "where team_id = :t and ticket_id = :ticket "
                "  and state in ('OFFERED','CLAIMED','RUNNING','INTERRUPTED','RECONCILING') "
                "order by attempt_no desc limit 1"
            ),
            {"t": str(team_id), "ticket": str(ticket_id)},
        )
    ).first()

    if latest is None:
        await session.execute(
            text(
                "update control.tickets set status = 'CANCELLED', updated_at = now() "
                "where id = :id and team_id = :t and status in ('QUEUED', 'BLOCKED')"
            ),
            {"id": str(ticket_id), "t": str(team_id)},
        )
        await ensure_stream_cursor(session, ticket_id)
        await append_ticket_event(
            session, team_id=team_id, ticket_id=ticket_id,
            event_type="ticket.cancelled", payload={"reason": reason or "cancelled"},
        )
        await session.commit()
        return {"ok": True, "cancelled": True, "command": None,
                "ticket_status": "CANCELLED"}

    assignment_id, state, epoch, device_id = latest[0], str(latest[1]), int(latest[2]), latest[3]

    if state in EXECUTING_STATES:
        changed = (
            await session.execute(
                text(
                    # assignments 没有 updated_at 列（只有 created_at/claimed_at/finished_at）
                    "update control.assignments set state = 'INTERRUPTED' "
                    "where id = :a and state in ('CLAIMED', 'RUNNING') returning id"
                ),
                {"a": str(assignment_id)},
            )
        ).first()
        if changed is None:
            return {"ok": False, "code": 409, "detail": "assignment state changed concurrently"}

        event_id = uuid4()
        await session.execute(
            text(
                "insert into control.domain_events "
                "(event_id, team_id, event_type, aggregate_type, aggregate_id, payload) "
                "values (:e, :t, 'ticket.cancel_requested', 'ticket', :a, cast(:p as jsonb))"
            ),
            {"e": str(event_id), "t": str(team_id), "a": str(ticket_id),
             "p": json.dumps({"ticket_id": str(ticket_id), "assignment_id": str(assignment_id),
                              "reason": reason or "cancelled"})},
        )
        command_key = hashlib.sha256(f"{event_id}:cancel".encode()).hexdigest()
        await session.execute(
            text(
                "insert into control.dispatch_commands "
                "(team_id, assignment_id, device_id, command_key, source_event_id, kind, state, "
                " expires_at) "
                "values (:t, :a, :d, :k, :e, :kind, 'pending', now() + interval '5 minutes')"
            ),
            {"t": str(team_id), "a": str(assignment_id), "d": str(device_id),
             "k": command_key, "e": str(event_id), "kind": "cancel"},
        )
        await session.execute(
            text(
                "update control.tickets set status = 'CANCELLING', updated_at = now() "
                "where id = :id and team_id = :t"
            ),
            {"id": str(ticket_id), "t": str(team_id)},
        )
        await ensure_stream_cursor(session, ticket_id)
        await append_ticket_event(
            session, team_id=team_id, ticket_id=ticket_id,
            event_type="ticket.cancel_requested",
            payload={"assignment_id": str(assignment_id), "lease_epoch": epoch,
                     "reason": reason or "cancelled"},
            assignment_id=assignment_id,
        )
        await session.commit()
        return {"ok": True, "cancelled": False, "command": "cancel",
                "ticket_status": "CANCELLING", "assignment_id": str(assignment_id),
                "device_id": str(device_id), "lease_epoch": epoch}

    if state in ("INTERRUPTED", "RECONCILING"):
        # 已在等待 daemon 确认停止：绝不能再把 assignment 置 CANCELLED 提前释放工作区，
        # 否则同一 workspace 可被新派工占用，而本地任务可能仍在执行。
        # 复用已有 cancel 命令；若没有（中断来自 reconcile/租约过期），补发一条。
        existing_cmd = (
            await session.execute(
                text(
                    "select 1 from control.dispatch_commands "
                    "where assignment_id = :a and kind = 'cancel' "
                    "  and state in ('pending', 'sent') limit 1"
                ),
                {"a": str(assignment_id)},
            )
        ).first()
        if existing_cmd is None:
            event_id = uuid4()
            await session.execute(
                text(
                    "insert into control.domain_events "
                    "(event_id, team_id, event_type, aggregate_type, aggregate_id, payload) "
                    "values (:e, :t, 'ticket.cancel_requested', 'ticket', :a, cast(:p as jsonb))"
                ),
                {"e": str(event_id), "t": str(team_id), "a": str(ticket_id),
                 "p": json.dumps({"ticket_id": str(ticket_id),
                                  "assignment_id": str(assignment_id),
                                  "reason": reason or "cancelled"})},
            )
            command_key = hashlib.sha256(f"{event_id}:cancel".encode()).hexdigest()
            await session.execute(
                text(
                    "insert into control.dispatch_commands "
                    "(team_id, assignment_id, device_id, command_key, source_event_id, kind, state, "
                    " expires_at) "
                    "values (:t, :a, :d, :k, :e, 'cancel', 'pending', now() + interval '5 minutes')"
                ),
                {"t": str(team_id), "a": str(assignment_id), "d": str(device_id),
                 "k": command_key, "e": str(event_id)},
            )
            await append_ticket_event(
                session, team_id=team_id, ticket_id=ticket_id,
                event_type="ticket.cancel_requested",
                payload={"assignment_id": str(assignment_id), "lease_epoch": epoch,
                         "reason": reason or "cancelled", "retry": True},
                assignment_id=assignment_id,
            )
        await session.execute(
            text(
                "update control.tickets set status = 'CANCELLING', updated_at = now() "
                "where id = :id and team_id = :t "
                "  and status not in ('CANCELLED', 'COMPLETED', 'FAILED')"
            ),
            {"id": str(ticket_id), "t": str(team_id)},
        )
        await session.commit()
        return {"ok": True, "cancelled": False, "command": "cancel",
                "ticket_status": "CANCELLING", "assignment_id": str(assignment_id),
                "device_id": str(device_id), "lease_epoch": epoch, "pending": True}

    # OFFERED：daemon 还没 claim，直接收口是安全的。
    changed = (
        await session.execute(
            text(
                "update control.assignments set state = 'CANCELLED', finished_at = now() "
                "where id = :a and state = 'OFFERED' returning id"
            ),
            {"a": str(assignment_id)},
        )
    ).first()
    if changed is None:
        return {"ok": False, "code": 409, "detail": "assignment state changed concurrently"}
    await session.execute(
        text(
            "update control.tickets set status = 'CANCELLED', updated_at = now() "
            "where id = :id and team_id = :t"
        ),
        {"id": str(ticket_id), "t": str(team_id)},
    )
    await ensure_stream_cursor(session, ticket_id)
    await append_ticket_event(
        session, team_id=team_id, ticket_id=ticket_id,
        event_type="ticket.cancelled",
        payload={"assignment_id": str(assignment_id), "reason": reason or "cancelled"},
        assignment_id=assignment_id,
    )
    await session.commit()
    return {"ok": True, "cancelled": True, "command": None, "ticket_status": "CANCELLED"}


async def cancel_ack(
    session: AsyncSession, *, device_id: UUID | str, assignment_id: UUID | str,
    lease_epoch: int,
) -> dict[str, object]:
    """daemon 确认已停止：assignment/ticket 收口为 CANCELLED，cancel 命令置 acked。"""
    team_id = await team_for_device(session, device_id)
    if team_id is None:
        return {"ok": False, "code": 4403, "detail": "device has no active team grant"}
    await bind_team(session, team_id)
    row = (
        await session.execute(
            text(
                "select ticket_id, state, lease_epoch from control.assignments "
                "where id = :a and team_id = :t and device_id = :d and lease_epoch = :e "
                "  and state in ('INTERRUPTED', 'RUNNING', 'CLAIMED', 'CANCELLED')"
            ),
            {"a": str(assignment_id), "t": str(team_id), "d": str(device_id),
             "e": int(lease_epoch)},
        )
    ).first()
    if row is None:
        return {"ok": False, "code": 409, "detail": "stale lease epoch or nothing to cancel"}
    ticket_id, state = row[0], str(row[1])
    if state == "CANCELLED":
        # 终态 outbox 在 ack 丢失后会重发；服务端必须幂等确认，不能回 409。
        return {"ok": True, "already": True, "ticket_id": str(ticket_id)}

    changed = (
        await session.execute(
            text(
                "update control.assignments set state = 'CANCELLED', finished_at = now() "
                "where id = :a and state in ('INTERRUPTED', 'RUNNING', 'CLAIMED') returning id"
            ),
            {"a": str(assignment_id)},
        )
    ).first()
    if changed is None:
        return {"ok": False, "code": 409, "detail": "assignment state changed concurrently"}
    await session.execute(
        text(
            "update control.tickets set status = 'CANCELLED', updated_at = now() "
            "where id = :id and team_id = :t"
        ),
        {"id": str(ticket_id), "t": str(team_id)},
    )
    await session.execute(
        text(
            "update control.dispatch_commands set state = 'acked', ack_at = now() "
            "where assignment_id = :a and kind = 'cancel' and state in ('pending', 'sent')"
        ),
        {"a": str(assignment_id)},
    )
    await ensure_stream_cursor(session, ticket_id)
    sequence = await append_ticket_event(
        session, team_id=team_id, ticket_id=ticket_id,
        event_type="ticket.cancelled",
        payload={"assignment_id": str(assignment_id), "lease_epoch": int(lease_epoch)},
        assignment_id=assignment_id,
    )
    await session.commit()
    return {"ok": True, "ticket_id": str(ticket_id), "ticket_sequence": sequence}


async def finalize_assignment(
    session: AsyncSession, *, device_id: UUID | str, assignment_id: UUID | str,
    lease_epoch: int, succeeded: bool, summary: dict[str, object] | None = None,
) -> dict[str, object]:
    """daemon 执行结束：assignment → FINISHED/FAILED，ticket → COMPLETED/FAILED。

    只接受当前活跃 attempt + 匹配 epoch；旧 attempt 的 final 必须被拒。
    """
    team_id = await team_for_device(session, device_id)
    if team_id is None:
        return {"ok": False, "code": 4403, "detail": "device has no active team grant"}
    await bind_team(session, team_id)
    row = (
        await session.execute(
            text(
                "select ticket_id, state, lease_epoch from control.assignments "
                "where id = :a and team_id = :t and device_id = :d and lease_epoch = :e "
                "  and state in ('CLAIMED', 'RUNNING', 'FINISHED', 'FAILED')"
            ),
            {"a": str(assignment_id), "t": str(team_id), "d": str(device_id),
             "e": int(lease_epoch)},
        )
    ).first()
    if row is None:
        return {"ok": False, "code": 409,
                "detail": "stale lease epoch or assignment is not active"}
    ticket_id, state = row[0], str(row[1])
    if state in ("FINISHED", "FAILED"):
        # 终态 outbox 在 ack 丢失后会重发；同 epoch 的重复 final 必须幂等确认。
        return {"ok": True, "already": True, "ticket_id": str(ticket_id),
                "status": "COMPLETED" if state == "FINISHED" else "FAILED"}

    next_assignment = "FINISHED" if succeeded else "FAILED"
    next_ticket = "COMPLETED" if succeeded else "FAILED"
    changed = (
        await session.execute(
            text(
                "update control.assignments set state = :s, finished_at = now() "
                "where id = :a and state in ('CLAIMED', 'RUNNING') returning id"
            ),
            {"s": next_assignment, "a": str(assignment_id)},
        )
    ).first()
    if changed is None:
        return {"ok": False, "code": 409, "detail": "assignment state changed concurrently"}

    await session.execute(
        text(
            "update control.tickets set status = :s, updated_at = now() "
            "where id = :id and team_id = :t"
        ),
        {"s": next_ticket, "id": str(ticket_id), "t": str(team_id)},
    )
    await session.execute(
        text(
            "update control.dispatch_commands set state = 'acked', ack_at = now() "
            "where assignment_id = :a and state in ('pending', 'sent')"
        ),
        {"a": str(assignment_id)},
    )
    await ensure_stream_cursor(session, ticket_id)
    sequence = await append_ticket_event(
        session,
        team_id=team_id,
        ticket_id=ticket_id,
        event_type="ticket.completed" if succeeded else "ticket.failed",
        payload={"assignment_id": str(assignment_id), "lease_epoch": int(lease_epoch),
                 "summary": summary or {}},
        assignment_id=assignment_id,
    )
    await session.commit()
    return {"ok": True, "ticket_id": str(ticket_id), "status": next_ticket,
            "ticket_sequence": sequence}


async def pending_offers(session: AsyncSession, *, device_id: UUID | str) -> list[dict[str, object]]:
    """重连补偿 + 在线推送共用的 offer 构造。

    Prompt 在这里解密后随帧下发（TLS 传输）。**解密失败一律不发**：宁可让 daemon
    重连重试，也不能把半成品 offer 发出去。journal 只记 prompt_hash，不落正文。
    artifact 存储的工单暂不下发正文，因此这里只挑 inline。
    """
    team_id = await team_for_device(session, device_id)
    if team_id is None:
        return []
    await bind_team(session, team_id)
    rows = (
        await session.execute(
            text(
                "select c.assignment_id, c.command_key, c.expires_at, "
                "       a.ticket_id, a.project_id, a.workspace_binding_id, "
                "       a.lease_epoch, a.attempt_no, "
                "       t.prompt_ciphertext, t.prompt_nonce, t.prompt_key_version, "
                "       t.prompt_hash, a.workspace_identity_hash "
                "from control.dispatch_commands c "
                "join control.assignments a on a.id = c.assignment_id "
                "join control.tickets t on t.id = a.ticket_id "
                "where c.device_id = :d and c.team_id = :t and c.kind = 'offer' "
                "  and c.state in ('pending', 'sent') and c.expires_at > now() "
                "  and a.state = 'OFFERED' "
                "  and t.prompt_storage = 'inline' and t.prompt_expires_at > now() "
                "order by c.created_at"
            ),
            {"d": str(device_id), "t": str(team_id)},
        )
    ).all()

    offers: list[dict[str, object]] = []
    for r in rows:
        try:
            prompt = decrypt_prompt(r[8], r[9], int(r[10]))
        except PromptCipherError:
            continue
        offers.append(
            {
                "type": "offer",
                "assignment_id": str(r[0]),
                "command_key": r[1],
                "expires_at": r[2].isoformat() if hasattr(r[2], "isoformat") else str(r[2]),
                "ticket_id": str(r[3]),
                "project_id": str(r[4]),
                "workspace_binding_id": str(r[5]),
                "lease_epoch": int(r[6]),
                "attempt_no": int(r[7]),
                "prompt": prompt,
                "prompt_hash": r[11],
                # A0b canonical 工作区身份锁：daemon 必须用它核对本地 realpath。
                # 老 stub 只有 12 列，len 保护让缺列时下发 None（daemon 会拒绝执行）。
                "workspace_identity_hash": (
                    str(r[12]) if len(r) > 12 and r[12] is not None else None
                ),
            }
        )
    return offers


async def pending_cancels(
    session: AsyncSession, *, device_id: UUID | str
) -> list[dict[str, object]]:
    """重连补偿：把仍未确认的 cancel 命令重新下发给设备。

    离线取消只入库、不在线；握手后若只补 offer，取消永远到不了 daemon，ticket 会停在
    CANCELLING。cancel 由 daemon 回 `cancel_ack` 收口，必须能补发。
    """
    team_id = await team_for_device(session, device_id)
    if team_id is None:
        return []
    await bind_team(session, team_id)
    rows = (
        await session.execute(
            text(
                "select c.assignment_id, a.lease_epoch "
                "from control.dispatch_commands c "
                "join control.assignments a on a.id = c.assignment_id "
                "where c.device_id = :d and c.team_id = :t and c.kind = 'cancel' "
                "  and c.state in ('pending', 'sent') and c.expires_at > now() "
                "  and a.state in ('INTERRUPTED', 'RECONCILING', 'CLAIMED', 'RUNNING') "
                "order by c.created_at"
            ),
            {"d": str(device_id), "t": str(team_id)},
        )
    ).all()
    return [
        {
            "type": "cancel.request",
            "assignment_id": str(r[0]),
            "lease_epoch": int(r[1]),
            "reason": "cancelled",
        }
        for r in rows
    ]
