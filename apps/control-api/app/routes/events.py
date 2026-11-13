"""工单 SSE 事件流（A0a 展示层实时通道）。

协议：
    GET /api/v1/teams/{team_id}/tickets/{ticket_id}/events
    Accept: text/event-stream
    Last-Event-ID: <ticket_sequence>       # EventSource 自动重连时会带

- `id` 直接复用 `ticket_events.ticket_sequence`（每工单单调、DB 唯一），
  因此断线重连只需 `ticket_sequence > Last-Event-ID`，不丢也不重；
- 首连（无 Last-Event-ID）回放全部历史，再持续推送新事件；
- 无新事件时发 SSE 注释心跳（`: keep-alive`），不占用事件 id；
- 每个轮询周期新开 session 并重设租户上下文：不开长事务、连接池不串租户，
  且 READ COMMITTED 下每轮都能看到刚提交的事件。

`ticket_events` 有 FORCE RLS，流内查询同样走最小权限角色 + set_tenant_context。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import SessionLocal, get_session, set_app_role, set_tenant_context
from ..deps import AuthContext, require_team_role

router = APIRouter(prefix="/api/v1/teams/{team_id}/tickets", tags=["events"])

POLL_SECONDS = 1.0
BATCH_SIZE = 100

EVENTS_SINCE = text(
    """
select ticket_sequence, type, payload, emitted_at, assignment_id, source_sequence
from control.ticket_events
where ticket_id = :id and team_id = :t and ticket_sequence > :after
order by ticket_sequence
limit :limit
"""
)


def parse_last_event_id(request: Request, query_value: int | None) -> int:
    """query 参数优先，其次 `Last-Event-ID` 头；非法值按 0（回放全部）处理。"""
    if query_value is not None:
        return max(0, int(query_value))
    raw = request.headers.get("last-event-id")
    if raw is None:
        return 0
    try:
        return max(0, int(raw.strip()))
    except (TypeError, ValueError):
        # 宁可重放（客户端按 id 去重），也不能因为坏头丢事件。
        return 0


def format_sse_event(row: Any) -> str:
    """把一行 ticket_events 编码为 SSE 帧；data 里的换行由 json.dumps 转义。"""
    sequence = int(row[0])
    event_type = str(row[1]).replace("\r", " ").replace("\n", " ")
    payload = row[2]
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            payload = {"raw": payload}
    emitted = row[3]
    stamp = emitted.isoformat() if hasattr(emitted, "isoformat") else str(emitted)
    data = {
        "ticket_sequence": sequence,
        "type": event_type,
        "payload": payload,
        "emitted_at": stamp,
        "assignment_id": str(row[4]) if row[4] is not None else None,
        "source_sequence": int(row[5]) if row[5] is not None else None,
    }
    body = json.dumps(data, ensure_ascii=False, default=str)
    return f"id: {sequence}\nevent: {event_type}\ndata: {body}\n\n"


async def fetch_events_since(
    session: AsyncSession,
    *,
    ticket_id: UUID,
    team_id: UUID,
    after_sequence: int,
    limit: int = BATCH_SIZE,
) -> list[Any]:
    result = await session.execute(
        EVENTS_SINCE,
        {"id": str(ticket_id), "t": str(team_id),
         "after": int(after_sequence), "limit": int(limit)},
    )
    return list(result.all())


async def event_stream(
    team_id: UUID,
    ticket_id: UUID,
    user_id: UUID,
    *,
    last_event_id: int = 0,
    poll_seconds: float = POLL_SECONDS,
    max_batches: int | None = None,
) -> AsyncIterator[str]:
    """可注入 `max_batches` / `poll_seconds` 便于单测；生产为无限流。"""
    cursor = last_event_id
    batches = 0
    try:
        while max_batches is None or batches < max_batches:
            batches += 1
            async with SessionLocal() as session:
                await set_app_role(session)
                await set_tenant_context(session, team_id, user_id)
                rows = await fetch_events_since(
                    session, ticket_id=ticket_id, team_id=team_id,
                    after_sequence=cursor,
                )
            if rows:
                for row in rows:
                    sequence = int(row[0])
                    if sequence <= cursor:
                        continue  # 防御性去重：绝不重发已交付的事件
                    yield format_sse_event(row)
                    cursor = sequence
            else:
                yield ": keep-alive\n\n"
            if max_batches is not None and batches >= max_batches:
                break
            await asyncio.sleep(poll_seconds)
    except asyncio.CancelledError:
        # 客户端断开 / EventSource 关闭：Starlette 会取消 generator。
        return
    if max_batches is not None:
        yield 'event: stream_end\ndata: {}\n\n'


@router.get("/{ticket_id}/events")
async def ticket_events_stream(
    team_id: UUID,
    ticket_id: UUID,
    request: Request,
    last_event_id: int | None = Query(default=None, ge=0),
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> StreamingResponse:
    """SSE 流。跨团队/跨工单一律 404，不泄露是否存在该工单。"""
    await set_tenant_context(session, team_id, auth.user_id)
    ticket = (
        await session.execute(
            text("select id from control.tickets where id = :id and team_id = :t"),
            {"id": str(ticket_id), "t": str(team_id)},
        )
    ).first()
    if ticket is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="ticket not found")

    cursor = parse_last_event_id(request, last_event_id)
    return StreamingResponse(
        event_stream(team_id, ticket_id, auth.user_id, last_event_id=cursor),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )
