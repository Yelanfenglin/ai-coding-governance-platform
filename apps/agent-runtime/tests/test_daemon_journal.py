from __future__ import annotations

from pathlib import Path

import pytest

from app.daemon.journal import Journal


def _offer(**overrides: object) -> dict:
    offer = {
        "assignment_id": "a-1",
        "ticket_id": "t-1",
        "project_id": "p-1",
        "workspace_binding_id": "w-1",
        "lease_epoch": 2,
        "attempt_no": 3,
        "command_key": "ck-1",
        "prompt_hash": "hash-1",
        # 这两个字段绝不能被落盘
        "prompt": "SECRET-PROMPT-PLAINTEXT",
        "prompt_ciphertext": "CIPHERTEXT-BLOB",
    }
    offer.update(overrides)
    return offer


def test_record_offer_is_idempotent(tmp_path: Path) -> None:
    journal = Journal(tmp_path)
    assert journal.record_offer(_offer()) is True
    assert journal.record_offer(_offer()) is False


def test_journal_never_stores_prompt_plaintext(tmp_path: Path) -> None:
    journal = Journal(tmp_path)
    journal.record_offer(_offer())
    raw = (tmp_path / "assignments" / "a-1.json").read_text(encoding="utf-8")
    assert "SECRET-PROMPT-PLAINTEXT" not in raw
    assert "CIPHERTEXT-BLOB" not in raw
    assert "hash-1" in raw


def test_mark_updates_state_and_pending_clears_on_finish(tmp_path: Path) -> None:
    journal = Journal(tmp_path)
    journal.record_offer(_offer())
    journal.mark("a-1", "running")
    assert journal.load("a-1")["state"] == "running"
    assert [r["assignment_id"] for r in journal.pending()] == ["a-1"]
    journal.mark("a-1", "finished", exit_code=0)
    assert journal.pending() == []
    assert journal.load("a-1")["exit_code"] == 0


def test_outbox_orders_events_and_ack_removes_them(tmp_path: Path) -> None:
    journal = Journal(tmp_path)
    journal.enqueue_event("a-1", {"source_sequence": 2, "type": "daemon.step"})
    journal.enqueue_event("a-1", {"source_sequence": 1, "type": "daemon.step"})
    assert [e["source_sequence"] for e in journal.pending_events("a-1")] == [1, 2]
    journal.ack_event("a-1", 1)
    assert [e["source_sequence"] for e in journal.pending_events("a-1")] == [2]


def test_reopening_journal_keeps_records(tmp_path: Path) -> None:
    Journal(tmp_path).record_offer(_offer())
    reopened = Journal(tmp_path)
    assert reopened.load("a-1")["state"] == "received"
    assert reopened.record_offer(_offer()) is False


def test_mark_unknown_assignment_raises(tmp_path: Path) -> None:
    with pytest.raises(KeyError):
        Journal(tmp_path).mark("missing", "running")


def test_retried_offer_updates_lease_epoch(tmp_path: Path) -> None:
    journal = Journal(tmp_path)
    assert journal.record_offer(_offer()) is True
    assert journal.record_offer(_offer(lease_epoch=9, attempt_no=4)) is False
    record = journal.load("a-1")
    assert record["lease_epoch"] == 9
    assert record["attempt_no"] == 4
    assert record["state"] == "received"


def test_control_outbox_is_stable_and_never_stores_prompt(tmp_path: Path) -> None:
    journal = Journal(tmp_path)
    frame = {
        "type": "assignment.final",
        "assignment_id": "a-1",
        "lease_epoch": 2,
        "succeeded": True,
        "prompt": "SECRET-PROMPT-PLAINTEXT",
    }
    journal.enqueue_control("a-1", "final", frame)
    raw = (tmp_path / "control_outbox" / "a-1" / "final.json").read_text(encoding="utf-8")
    assert "SECRET-PROMPT-PLAINTEXT" not in raw
    pending = journal.pending_controls()
    assert [(assignment, kind) for assignment, kind, _ in pending] == [("a-1", "final")]
    journal.ack_control("a-1", "final")
    assert journal.pending_controls() == []
