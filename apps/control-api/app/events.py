"""工单事件游标与状态机（§3.2 / §4 T15）。

游标分配必须与事件 INSERT 在**同一事务**内完成，提交成功后才允许发 SSE/Redis 通知。
UPDATE ... RETURNING 用行锁保证并发交错提交时 ticket_sequence 连续无空洞。
"""

from __future__ import annotations

import json
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .kafka.outbox import enqueue_integration_event

#: A0a 最小合法流转表；终态没有出边。方案只约束「非法流转 409」，这里显式白名单。
TICKET_TRANSITIONS: dict[str, frozenset[str]] = {
    "QUEUED": frozenset({"DISPATCHING", "CANCELLING", "BLOCKED", "FAILED"}),
    "DISPATCHING": frozenset({"RUNNING", "CANCELLING", "FAILED", "RECONCILING"}),
    "RUNNING": frozenset({"REVIEW", "INTERRUPTED", "FAILED", "CANCELLING", "RECONCILING"}),
    "REVIEW": frozenset({"COMPLETED", "FAILED", "RUNNING"}),
    "COMPLETED": frozenset(),
    "BLOCKED": frozenset({"QUEUED", "CANCELLING", "FAILED"}),
    "FAILED": frozenset({"QUEUED", "CANCELLING", "RECONCILING"}),
    "CANCELLING": frozenset({"CANCELLED", "INTERRUPTED"}),
    "CANCELLED": frozenset(),
    "INTERRUPTED": frozenset({"RECONCILING", "QUEUED", "FAILED"}),
    "RECONCILING": frozenset({"QUEUED", "FAILED", "COMPLETED"}),
}

#: purged Prompt 禁止这些「派工/执行」类流转（§3.1，返回 410）。
DISPATCH_STATES = frozenset({"DISPATCHING", "RUNNING", "RECONCILING"})


def is_valid_transition(current: str, target: str) -> bool:
    return target in TICKET_TRANSITIONS.get(current, frozenset())


async def ensure_stream_cursor(session: AsyncSession, ticket_id: UUID) -> None:
    """工单创建时插入 cursor 行；幂等，便于重放。"""
    await session.execute(
        text(
            "insert into control.event_stream_cursors (stream_id, next_sequence) "
            "values (:t, 1) on conflict (stream_id) do nothing"
        ),
        {"t": str(ticket_id)},
    )


async def allocate_ticket_sequence(session: AsyncSession, ticket_id: UUID) -> int:
    """同一事务内分配序号；调用方必须紧接着 INSERT ticket_events 再提交。"""
    row = (
        await session.execute(
            text(
                "update control.event_stream_cursors "
                "set next_sequence = next_sequence + 1 "
                "where stream_id = :t returning next_sequence - 1"
            ),
            {"t": str(ticket_id)},
        )
    ).first()
    if row is None:
        raise RuntimeError("event stream cursor is missing")
    return int(row[0])


async def append_ticket_event(
    session: AsyncSession,
    *,
    team_id: UUID,
    ticket_id: UUID,
    event_type: str,
    payload: dict[str, object],
    source_event_id: str | None = None,
    source_sequence: int | None = None,
    assignment_id: UUID | None = None,
    content_class: str = "internal",
) -> int:
    """分配服务端序号并写事件；ticket_events 有 FORCE RLS，调用前必须 set_tenant_context。

    `source_sequence` 是 daemon 侧序号，只用于缺口检测；服务端 `ticket_sequence`
    始终由 event_stream_cursors 在同一事务内分配，两者互不替代。
    """
    # daemon outbox 可能在 ack 丢失后重发同一批事件；先按 source_event_id
    # 查重，避免撞 unique(ticket_id, source_event_id) 并打断 WSS。
    if source_event_id:
        existing = (
            await session.execute(
                text(
                    "select ticket_sequence from control.ticket_events "
                    "where ticket_id = :ticket and source_event_id = :source"
                ),
                {"ticket": str(ticket_id), "source": source_event_id},
            )
        ).first()
        if existing is not None:
            return int(existing[0])

    sequence = await allocate_ticket_sequence(session, ticket_id)
    await session.execute(
        text(
            "insert into control.ticket_events "
            "(team_id, ticket_id, assignment_id, source_event_id, source_sequence, "
            " ticket_sequence, type, payload, content_class, emitted_at) "
            "values (:team, :ticket, :assignment, :source, :source_seq, :seq, "
            "        :type, cast(:payload as jsonb), :content, now())"
        ),
        {
            "team": str(team_id),
            "ticket": str(ticket_id),
            "assignment": str(assignment_id) if assignment_id else None,
            "source": source_event_id,
            "source_seq": source_sequence,
            "seq": sequence,
            "type": event_type,
            "payload": json.dumps(payload, ensure_ascii=False),
            "content": content_class,
        },
    )
    # K1：受支持的工单事件在同一事务里写 domain_events + outbox_events。
    # 去重命中时已在上面提前返回，不会重复入队。
    await enqueue_integration_event(
        session,
        team_id=team_id,
        ticket_id=ticket_id,
        ticket_sequence=sequence,
        event_type=event_type,
        payload=payload,
    )
    return sequence
