from __future__ import annotations

from uuid import uuid4

from fastapi.testclient import TestClient

from app import main as main_module
from app.main import app

_INC = uuid4()


class _Result:
    def __init__(self, row: object = None) -> None:
        self._row = row

    def first(self) -> object:
        return self._row


class _Session:
    async def execute(self, statement: object, params: object = None) -> _Result:
        sql = str(statement)
        if "session_user" in sql:
            return _Result(("control_api_app", False, True))
        if "select incarnation_id, dispatch_enabled" in sql:
            return _Result((str(_INC), True))
        if "select dispatch_enabled, incarnation_id" in sql:
            return _Result((True, _INC))
        return _Result()


class _SessionCM:
    async def __aenter__(self) -> _Session:
        return _Session()

    async def __aexit__(self, *_args: object) -> None:
        return None


def test_live_does_not_touch_database() -> None:
    with TestClient(app) as client:
        response = client.get("/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "control-api"}


def test_ready_exposes_dispatch_gate_state(monkeypatch) -> None:
    """容器可以 ready，但门禁 fail-closed 状态必须可见，不能成为运维盲区。"""

    monkeypatch.setattr(main_module, "SessionLocal", _SessionCM)
    monkeypatch.setattr(main_module.settings, "expected_incarnation", None)
    with TestClient(app) as client:
        response = client.get("/health/ready")
    assert response.status_code == 200
    body = response.json()
    assert body["ready"] is True
    assert body["checks"]["dispatch_gate"] == {
        "allowed": False,
        "reason": "expected_incarnation_missing",
    }
