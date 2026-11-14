"""Kafka 集成事件合约（K1）。

设计约束（对应计划 §4.2 / §5.1）：

- 只发送**白名单字段**：Prompt、Diff、工具输出、`reason` 自由文本、绝对路径一律不进入消息；
- `event_id` 由 `(team_id, ticket_id, ticket_sequence, event_type, schema_version)` 确定性生成
  （UUIDv5）。ack 重投/人工重放得到同一个 ID，配合 `ON CONFLICT` 让重复入队幂等；
- 信封 JSON 规范化（sort_keys + 紧凑分隔符），便于消费者计算内容哈希做冲突检测；
- 信封大小上限 32 KiB；超限视为合约错误。

`ticket.daemon_event`、`ticket.prompt_purged` 明确不在支持清单内。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Any

SCHEMA_VERSION = 1
MAX_ENVELOPE_BYTES = 32 * 1024

#: 固定命名空间；改变它会导致同一事件产生不同 event_id，不可随意修改。
_NAMESPACE = uuid.UUID("6f1c2a52-7b8e-5f4a-9c3d-1e2b3c4d5e6f")

SUPPORTED_EVENT_TYPES = frozenset(
    {
        "ticket.created",
        "ticket.dispatched",
        "ticket.assignment_claimed",
        "ticket.assignment_retried",
        "ticket.cancel_requested",
        "ticket.cancelled",
        "ticket.completed",
        "ticket.failed",
        "ticket.assignment_interrupted",
        "ticket.offer_expired",
        "ticket.status_changed",
    }
)

#: 只允许 UUID/序号/状态/布尔/固定短串；`reason` 等自由文本显式排除。
_ALLOWED_KEYS = frozenset(
    {
        "assignment_id",
        "ticket_id",
        "project_id",
        "device_id",
        "lease_epoch",
        "attempt_no",
        "exit_code",
        "from",
        "to",
        "previous_state",
        "prompt_storage",
        "auto_created",
    }
)
_UUID_KEYS = frozenset({"assignment_id", "ticket_id", "project_id", "device_id"})
_INT_KEYS = frozenset({"lease_epoch", "attempt_no", "exit_code"})
_MAX_STRING = 64

#: 工单状态枚举；与 events.TICKET_TRANSITIONS 的键保持一致（有测试守护）。
TICKET_STATES = frozenset(
    {
        "QUEUED", "DISPATCHING", "RUNNING", "REVIEW", "COMPLETED", "BLOCKED",
        "FAILED", "CANCELLING", "CANCELLED", "INTERRUPTED", "RECONCILING",
    }
)
#: assignment 状态枚举。
ASSIGNMENT_STATES = frozenset(
    {
        "OFFERED", "CLAIMED", "RUNNING", "INTERRUPTED", "RECONCILING",
        "FAILED", "FINISHED", "CANCELLED",
    }
)
PROMPT_STORAGE_VALUES = frozenset({"inline", "artifact", "purged"})

#: 事件类型 -> 最小必填字段（缺字段直接判合约错误，避免消费端空投影）。
#: `ticket.cancelled` 允许缺 `assignment_id`：未派工的 QUEUED 工单直接取消时没有 assignment。
REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "ticket.dispatched": ("assignment_id",),
    "ticket.assignment_claimed": ("assignment_id",),
    "ticket.assignment_retried": ("assignment_id", "attempt_no"),
    "ticket.cancel_requested": ("assignment_id",),
    "ticket.completed": ("assignment_id",),
    "ticket.failed": ("assignment_id",),
    "ticket.assignment_interrupted": ("assignment_id",),
    "ticket.offer_expired": ("assignment_id",),
    "ticket.status_changed": ("from", "to"),
}


class ContractError(ValueError):
    """消息合约不满足；调用方应视为编程错误（测试中直接失败）。"""


def canonical_json(value: Any) -> str:
    """稳定 JSON：键排序 + 紧凑分隔符；用于哈希与幂等比较。"""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def event_id_for(
    *,
    team_id: object,
    ticket_id: object,
    ticket_sequence: int,
    event_type: str,
    schema_version: int = SCHEMA_VERSION,
) -> uuid.UUID:
    name = (
        f"{team_id}:{ticket_id}:{int(ticket_sequence)}:"
        f"{event_type}:v{int(schema_version)}"
    )
    return uuid.uuid5(_NAMESPACE, name)


def _filter_payload(event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    filtered: dict[str, Any] = {}
    for key in _ALLOWED_KEYS:
        if key not in payload:
            continue
        value = payload[key]
        if value is None:
            continue
        if key in _UUID_KEYS:
            if not isinstance(value, str) or len(value) > _MAX_STRING:
                raise ContractError(f"{event_type}.{key} must be a UUID string")
            try:
                uuid.UUID(value)
            except ValueError as exc:
                raise ContractError(f"{event_type}.{key} must be a UUID") from exc
        elif key in ("from", "to"):
            # 先判类型再查枚举：`[]` 之类不可哈希值在集合判断里会抛 TypeError，
            # 绕过 ContractError → DLQ 的路径，把分区卡死。
            if not isinstance(value, str) or value not in TICKET_STATES:
                raise ContractError(f"{event_type}.{key} must be a ticket state")
        elif key == "previous_state":
            if not isinstance(value, str) or value not in ASSIGNMENT_STATES:
                raise ContractError(f"{event_type}.{key} must be an assignment state")
        elif key == "prompt_storage":
            if not isinstance(value, str) or value not in PROMPT_STORAGE_VALUES:
                raise ContractError(f"{event_type}.{key} has an invalid value")
        elif key == "auto_created":
            if not isinstance(value, bool):
                raise ContractError(f"{event_type}.{key} must be bool")
        elif key in _INT_KEYS:
            if isinstance(value, bool) or not isinstance(value, int):
                raise ContractError(f"{event_type}.{key} must be int")
        else:
            if not isinstance(value, str) or len(value) > _MAX_STRING:
                raise ContractError(f"{event_type}.{key} must be a short string")
        filtered[key] = value

    for required in REQUIRED_FIELDS.get(event_type, ()):
        if required not in filtered:
            raise ContractError(f"{event_type} missing required field {required}")
    return filtered


#: 信封允许的根字段（消费侧严格校验：多一个字段就拒绝，避免敏感扩展进入死信）。
_ENVELOPE_KEYS = frozenset(
    {
        "event_id",
        "schema_version",
        "event_type",
        "occurred_at",
        "team_id",
        "aggregate_type",
        "aggregate_id",
        "ticket_sequence",
        "payload",
    }
)


def validate_payload(event_type: str, payload: Any) -> dict[str, Any]:
    """消费侧严格校验业务字段：未知字段直接拒绝（生产侧是丢弃）。"""
    if not isinstance(payload, dict):
        raise ContractError(f"{event_type}.payload must be an object")
    unknown = sorted(set(payload) - _ALLOWED_KEYS)
    if unknown:
        raise ContractError(f"{event_type}.payload has unknown fields: {','.join(unknown)}")
    return _filter_payload(event_type, payload)


def validate_envelope(envelope: Any) -> dict[str, Any]:
    """校验从 Kafka 读回的信封；任何未约定字段/类型都判合约错误。

    消费端不"尽量接受"：未知根字段或未知 payload 字段都可能是把 Prompt/Diff
    之类的正文夹带进死信，直接拒绝并只保留失败元数据。
    """
    if not isinstance(envelope, dict):
        raise ContractError("envelope must be a JSON object")
    unknown = sorted(set(envelope) - _ENVELOPE_KEYS)
    if unknown:
        raise ContractError(f"envelope has unknown fields: {','.join(unknown)}")
    for name in ("event_id", "event_type", "occurred_at", "team_id",
                 "aggregate_type", "aggregate_id"):
        value = envelope.get(name)
        if not isinstance(value, str) or not value:
            raise ContractError(f"envelope.{name} must be a non-empty string")
    if envelope["aggregate_type"] != "ticket":
        raise ContractError(f"unsupported aggregate_type {envelope['aggregate_type']}")

    version = envelope.get("schema_version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise ContractError("envelope.schema_version must be an integer")
    if version != SCHEMA_VERSION:
        raise ContractError(f"unsupported schema_version {version}")
    if envelope["event_type"] not in SUPPORTED_EVENT_TYPES:
        raise ContractError(f"unsupported event_type {envelope['event_type']}")

    for name in ("event_id", "team_id", "aggregate_id"):
        try:
            uuid.UUID(envelope[name])
        except ValueError as exc:
            raise ContractError(f"envelope.{name} must be a UUID") from exc

    sequence = envelope.get("ticket_sequence")
    if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
        raise ContractError("envelope.ticket_sequence must be a non-negative integer")

    try:
        datetime.fromisoformat(envelope["occurred_at"].replace("Z", "+00:00"))
    except ValueError as exc:
        raise ContractError("envelope.occurred_at must be ISO-8601") from exc

    validate_payload(envelope["event_type"], envelope.get("payload"))
    return envelope


def build_envelope(
    *,
    team_id: object,
    ticket_id: object,
    ticket_sequence: int,
    event_type: str,
    payload: dict[str, Any] | None,
    occurred_at: datetime | None = None,
) -> dict[str, Any]:
    """构造集成事件信封；不支持的类型/超限/缺字段一律抛 ContractError。"""
    if event_type not in SUPPORTED_EVENT_TYPES:
        raise ContractError(f"unsupported event type: {event_type}")
    moment = occurred_at or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)

    envelope: dict[str, Any] = {
        "event_id": str(
            event_id_for(
                team_id=team_id,
                ticket_id=ticket_id,
                ticket_sequence=ticket_sequence,
                event_type=event_type,
            )
        ),
        "schema_version": SCHEMA_VERSION,
        "event_type": event_type,
        "occurred_at": moment.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "team_id": str(team_id),
        "aggregate_type": "ticket",
        "aggregate_id": str(ticket_id),
        "ticket_sequence": int(ticket_sequence),
        "payload": _filter_payload(event_type, payload or {}),
    }
    if len(canonical_json(envelope).encode("utf-8")) > MAX_ENVELOPE_BYTES:
        raise ContractError("envelope exceeds size cap")
    return envelope


def content_hash(envelope: dict[str, Any]) -> str:
    """消费者用于「同 event_id 不同内容」冲突检测的稳定哈希。"""
    return hashlib.sha256(canonical_json(envelope).encode("utf-8")).hexdigest()
