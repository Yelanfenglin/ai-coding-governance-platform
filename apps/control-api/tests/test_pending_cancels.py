"""P2 补：离线取消在重连时补发（cancel.request）。"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import app.dispatch_service as dispatch_service
from app.dispatch_service import pending_cancels


class _Result:
    def __init__(self, rows: list[tuple] | None = None) -> None:
        self._rows = rows or []

    def all(self) -> list[tuple]:
        return self._rows


class _Session:
    def __init__(self, rows: list[tuple]) -> None:
        self.rows = rows

    async def execute(self, statement: object, params: object = None) -> _Result:
        return _Result(self.rows)


def test_pending_cancels_builds_request_frames(monkeypatch) -> None:
    assignment = uuid4()

    async def _team(_session, _device):
        return uuid4()

    async def _bind(_session, _team):
        return None

    monkeypatch.setattr(dispatch_service, "team_for_device", _team)
    monkeypatch.setattr(dispatch_service, "bind_team", _bind)

    frames = asyncio.run(pending_cancels(_Session([(assignment, 5)]), device_id=uuid4()))
    assert frames == [
        {
            "type": "cancel.request",
            "assignment_id": str(assignment),
            "lease_epoch": 5,
            "reason": "cancelled",
        }
    ]


def test_pending_cancels_empty_without_team(monkeypatch) -> None:
    async def _no_team(_session, _device):
        return None

    monkeypatch.setattr(dispatch_service, "team_for_device", _no_team)
    assert asyncio.run(pending_cancels(_Session([(uuid4(), 1)]), device_id=uuid4())) == []
