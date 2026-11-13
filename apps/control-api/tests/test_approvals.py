"""A1a 审批请求模型的最小契约测试。"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.routes.approvals import ApprovalCreate, ApprovalDecision


def test_decision_accepts_only_known_values() -> None:
    assert ApprovalDecision(decision="approved").decision == "approved"
    assert ApprovalDecision(decision="rejected").decision == "rejected"
    with pytest.raises(ValidationError):
        ApprovalDecision(decision="maybe")


def test_create_strips_and_limits_action() -> None:
    body = ApprovalCreate(action="  merge  ", reason="ok")
    assert body.action == "merge"
    with pytest.raises(ValidationError):
        ApprovalCreate(action="x" * 65)