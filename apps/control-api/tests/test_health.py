from __future__ import annotations

from uuid import uuid4

import pytest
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
    role_row = ("control_api_app", False, True)
    cluster_row = (str(_INC), True, False)

    async def execute(self, statement: object, params: object = None) -> _Result:
        sql = str(statement)
        if "session_user" in sql:
            return _Result(self.role_row)
        if "select incarnation_id, dispatch_enabled" in sql:
            return _Result(self.cluster_row)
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


@pytest.mark.parametrize(
    ("role_row", "cluster_row", "expected", "reason"),
    [
        (("unsafe", True, True), (str(_INC), True, False), None, "rls_bypass_risk"),
        (("outsider", False, False), (str(_INC), True, False), None, "rls_bypass_risk"),
        (("control_api_app", False, True), (str(_INC), True, True), None, "draining"),
        (("control_api_app", False, True), (str(_INC), True, False), str(uuid4()), "incarnation_mismatch"),
    ],
)
def test_unready_returns_503(monkeypatch, role_row, cluster_row, expected, reason) -> None:
    monkeypatch.setattr(main_module, "SessionLocal", _SessionCM)
    monkeypatch.setattr(_Session, "role_row", role_row)
    monkeypatch.setattr(_Session, "cluster_row", cluster_row)
    monkeypatch.setattr(main_module.settings, "expected_incarnation", expected)
    with TestClient(app) as client:
        response = client.get("/health/ready")
    assert response.status_code == 503
    assert response.json()["ready"] is False
    assert response.json()["reason"] == reason


def test_database_failure_affects_readiness_but_not_liveness(monkeypatch) -> None:
    async def unavailable(*_args, **_kwargs):
        raise ConnectionError("database unavailable")

    monkeypatch.setattr(main_module, "SessionLocal", _SessionCM)
    monkeypatch.setattr(_Session, "execute", unavailable)
    with TestClient(app) as client:
        assert client.get("/health/live").status_code == 200
        response = client.get("/health/ready")
    assert response.status_code == 503
    assert response.json()["reason"] == "ConnectionError"


def test_process_drain_removes_readiness_without_touching_database(monkeypatch) -> None:
    async def unexpected(*_args):
        raise AssertionError("draining readiness must not query database")

    monkeypatch.setattr(_Session, "execute", unexpected)
    monkeypatch.setattr(main_module, "SessionLocal", _SessionCM)
    with TestClient(app) as client:
        main_module.registry.draining = True
        assert client.get("/health/live").status_code == 200
        response = client.get("/health/ready")
    assert response.status_code == 503
    assert response.json()["reason"] == "server_draining"
