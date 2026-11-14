"""K1：集成事件合约（确定性 ID、白名单、必填字段、大小上限）。"""

from __future__ import annotations

from uuid import uuid4

import pytest

from app.kafka import contracts
from app.kafka.contracts import (
    ContractError,
    build_envelope,
    canonical_json,
    content_hash,
    event_id_for,
)


def _build(**overrides):
    base = dict(
        team_id=uuid4(),
        ticket_id=uuid4(),
        ticket_sequence=7,
        event_type="ticket.dispatched",
        payload={"assignment_id": str(uuid4()), "lease_epoch": 2},
    )
    base.update(overrides)
    return build_envelope(**base)


def test_event_id_is_deterministic_and_scoped() -> None:
    team, ticket = uuid4(), uuid4()
    a = event_id_for(team_id=team, ticket_id=ticket, ticket_sequence=1,
                     event_type="ticket.created")
    b = event_id_for(team_id=team, ticket_id=ticket, ticket_sequence=1,
                     event_type="ticket.created")
    assert a == b
    assert a != event_id_for(team_id=uuid4(), ticket_id=ticket, ticket_sequence=1,
                             event_type="ticket.created")
    assert a != event_id_for(team_id=team, ticket_id=ticket, ticket_sequence=2,
                             event_type="ticket.created")
    assert a != event_id_for(team_id=team, ticket_id=ticket, ticket_sequence=1,
                             event_type="ticket.cancelled")


def test_envelope_shape_and_allowlist() -> None:
    assignment = str(uuid4())
    env = _build(payload={
        "assignment_id": assignment,
        "lease_epoch": 3,
        "attempt_no": 2,
        # 以下都不允许进入消息
        "prompt": "secret prompt",
        "diff": "--- a/secret",
        "reason": "user typed secret",
        "summary": {"text": "tool output"},
        "path": "/home/user/secret.py",
    })
    assert set(env) == {
        "event_id", "schema_version", "event_type", "occurred_at", "team_id",
        "aggregate_type", "aggregate_id", "ticket_sequence", "payload",
    }
    assert env["schema_version"] == 1
    assert env["aggregate_type"] == "ticket"
    assert env["ticket_sequence"] == 7
    assert env["payload"] == {
        "assignment_id": assignment, "lease_epoch": 3, "attempt_no": 2,
    }
    assert env["occurred_at"].endswith("Z")


def test_ticket_cancelled_without_assignment_is_allowed() -> None:
    """未派工的 QUEUED 工单取消没有 assignment_id，必须允许。"""
    env = _build(event_type="ticket.cancelled", payload={"reason": "user cancelled"})
    assert env["payload"] == {}


def test_uuid_fields_reject_paths() -> None:
    with pytest.raises(ContractError):
        _build(payload={"assignment_id": "/home/review/private.key", "lease_epoch": 1})


def test_status_fields_reject_unknown_values() -> None:
    with pytest.raises(ContractError):
        _build(event_type="ticket.status_changed",
               payload={"from": "QUEUED", "to": "NOT_A_STATE"})


def test_ticket_states_match_transition_table() -> None:
    from app.events import TICKET_TRANSITIONS
    from app.kafka.contracts import TICKET_STATES

    assert TICKET_STATES == frozenset(TICKET_TRANSITIONS)


def test_unsupported_type_rejected() -> None:
    with pytest.raises(ContractError):
        _build(event_type="ticket.prompt_purged")
    with pytest.raises(ContractError):
        _build(event_type="ticket.daemon_event")


def test_missing_required_field_rejected() -> None:
    with pytest.raises(ContractError):
        _build(event_type="ticket.dispatched", payload={"lease_epoch": 1})
    with pytest.raises(ContractError):
        _build(event_type="ticket.status_changed", payload={"from": "QUEUED"})


def test_oversized_envelope_rejected(monkeypatch) -> None:
    monkeypatch.setattr(contracts, "MAX_ENVELOPE_BYTES", 10)
    with pytest.raises(ContractError):
        _build()


def test_canonical_json_and_hash_stable() -> None:
    env = _build()
    assert canonical_json(env) == canonical_json(dict(reversed(list(env.items()))))
    assert content_hash(env) == content_hash(dict(env))


@pytest.mark.parametrize(
    "field,value",
    [("from", []), ("to", {}), ("previous_state", []), ("prompt_storage", [])],
)
def test_unhashable_enum_values_are_contract_errors(field: str, value: object) -> None:
    """`from=[]` 这类不可哈希值不能被集合判断抛 TypeError（会绕过 DLQ 路径卡死分区）。"""
    payload: dict[str, object] = {"from": "RUNNING", "to": "RUNNING"}
    payload[field] = value
    with pytest.raises(ContractError, match=field):
        build_envelope(
            team_id=uuid4(), ticket_id=uuid4(), ticket_sequence=1,
            event_type="ticket.status_changed", payload=payload,
        )


def test_consumer_side_validation_rejects_unknown_fields() -> None:
    envelope = _build()
    envelope_with_extra = dict(envelope, prompt="secret")
    with pytest.raises(ContractError, match="unknown fields"):
        contracts.validate_envelope(envelope_with_extra)
    with pytest.raises(ContractError, match="unknown fields"):
        contracts.validate_envelope(dict(envelope, payload={"prompt": "secret"}))
