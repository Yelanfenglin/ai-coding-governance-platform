"""同事务写入 Kafka 集成事件与 Outbox（K1）。

调用方必须已经开启事务；本模块**不 commit、不碰网络**。任何一步失败都让整个业务
事务回滚（工单状态、ticket_events、domain_events、outbox_events 同生共死）。

持久化协议（K2 Relay 的唯一依据）：`domain_events.payload` 保存**完整信封**
（canonical JSON，与消息正文逐字节一致）；`occurred_at` 在入队时由应用以 UTC 固定。
Relay 必须原样发送该信封，重试时不得重建 event_id、时间或正文。
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..settings import settings
from .contracts import SUPPORTED_EVENT_TYPES, build_envelope, canonical_json


async def enqueue_integration_event(
    session: AsyncSession,
    *,
    team_id: UUID,
    ticket_id: UUID,
    ticket_sequence: int,
    event_type: str,
    payload: dict[str, Any],
) -> str | None:
    """受支持类型 -> 写 domain_events + outbox_events；返回 event_id，跳过时返回 None。

    幂等：event_id 是 UUIDv5（team+ticket+sequence+type），两张表都 `on conflict do
    nothing`；ack 重投/人工重放不会产生第二份事件或第二行 Outbox。
    """
    if not settings.kafka_events_enabled:
        return None
    if event_type not in SUPPORTED_EVENT_TYPES:
        return None

    envelope = build_envelope(
        team_id=team_id,
        ticket_id=ticket_id,
        ticket_sequence=ticket_sequence,
        event_type=event_type,
        payload=payload,
    )
    event_id = envelope["event_id"]
    body = canonical_json(envelope)  # 稳定紧凑 JSON，Relay 原样发送

    await session.execute(
        text(
            "insert into control.domain_events "
            "(event_id, team_id, event_type, schema_version, aggregate_type, "
            " aggregate_id, payload, content_class) "
            "values (:e, :t, :type, :ver, 'ticket', :agg, cast(:payload as jsonb), 'internal') "
            "on conflict (event_id) do nothing"
        ),
        {
            "e": event_id,
            "t": str(team_id),
            "type": event_type,
            "ver": int(envelope["schema_version"]),
            "agg": str(ticket_id),
            "payload": body,
        },
    )
    await session.execute(
        text(
            "insert into control.outbox_events "
            "(team_id, event_id, destination, state) "
            "values (:t, :e, :dest, 'pending') "
            "on conflict (event_id, destination) do nothing"
        ),
        {"t": str(team_id), "e": event_id, "dest": settings.kafka_destination},
    )
    return event_id
