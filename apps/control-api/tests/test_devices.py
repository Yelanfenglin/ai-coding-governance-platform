from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.db import get_session
from app.deps import AuthContext
from app.main import app
from app.routes.devices import (
    PairDevice,
    PairingCodeCreate,
    create_pairing_code,
    pair_device,
    revoke_device,
)
from app.security import token_hash

_NOW = datetime.now(UTC)


class _Result:
    def __init__(self, row: object = None) -> None:
        self._row = row

    def first(self) -> object:
        return self._row


class _Session:
    def __init__(self, results: dict[str, object] | None = None) -> None:
        self.calls: list[tuple[str, object]] = []
        self.results = results or {}

    async def execute(self, statement: object, params: object = None) -> _Result:
        sql = str(statement)
        self.calls.append((sql, params))
        for key, value in self.results.items():
            if key in sql:
                return value if isinstance(value, _Result) else _Result(value)
        return _Result()

    async def commit(self) -> None:
        self.calls.append(("commit", None))


async def _stub_session():
    yield _Session()


def _auth() -> AuthContext:
    return AuthContext(
        session_id=uuid4(), user_id=uuid4(), email="d@example.com",
        display_name="D", csrf_hash=token_hash("c"),
    )


def test_pairing_code_requires_auth() -> None:
    app.dependency_overrides[get_session] = _stub_session
    try:
        client = TestClient(app)
        response = client.post(f"/api/v1/teams/{uuid4()}/devices/pairing-codes", json={})
        assert response.status_code == 401
    finally:
        app.dependency_overrides.clear()


def test_pairing_code_stores_only_hash() -> None:
    session = _Session({"insert into control.pairing_codes": (uuid4(), _NOW)})
    result = asyncio.run(create_pairing_code(uuid4(), PairingCodeCreate(), _auth(), session))
    assert result["code"] and result["ttl_minutes"] == 10
    insert = next((sql, params) for sql, params in session.calls
                  if "insert into control.pairing_codes" in sql)
    assert insert[1]["h"] != result["code"]
    assert insert[1]["h"] == token_hash(str(result["code"]))
    assert "make_interval(mins => :ttl)" in insert[0]


def test_pair_with_unknown_code_is_401() -> None:
    session = _Session()  # 查不到码
    with pytest.raises(HTTPException) as exc:
        asyncio.run(pair_device(
            PairDevice(code="x" * 40, machine_label="m", public_key="pk"), session))
    assert exc.value.status_code == 401


def test_pair_creates_device_credential_and_grant() -> None:
    code_id, team_id, user_id = uuid4(), uuid4(), uuid4()
    session = _Session({
        "select id, team_id, created_by from control.pairing_codes":
            (code_id, team_id, user_id),
        "update control.pairing_codes set consumed_at": (code_id,),
    })
    result = asyncio.run(pair_device(
        PairDevice(code="y" * 40, machine_label="laptop", public_key="pk"), session))
    assert result["team_id"] == str(team_id) and result["credential"]
    device_insert = next(params for sql, params in session.calls
                         if "insert into control.devices" in sql)
    assert device_insert["owner"] == str(user_id)
    assert device_insert["label"] == "laptop"
    cred_insert = next(params for sql, params in session.calls
                       if "insert into control.device_credentials" in sql)
    assert cred_insert["h"] == token_hash(str(result["credential"]))
    assert cred_insert["h"] != result["credential"]
    assert any("insert into control.device_team_grants" in sql for sql, _ in session.calls)
    assert session.calls[-1][0] == "commit"


def test_pair_loses_race_when_code_already_consumed() -> None:
    session = _Session({
        "select id, team_id, created_by from control.pairing_codes":
            (uuid4(), uuid4(), uuid4()),
        "update control.pairing_codes set consumed_at": None,
    })
    with pytest.raises(HTTPException) as exc:
        asyncio.run(pair_device(
            PairDevice(code="z" * 40, machine_label="m", public_key="pk"), session))
    assert exc.value.status_code == 401
    assert not any("insert into control.devices" in sql for sql, _ in session.calls)


def test_revoke_device_from_another_team_is_404() -> None:
    session = _Session()  # device_team_grants 查不到
    with pytest.raises(HTTPException) as exc:
        asyncio.run(revoke_device(uuid4(), uuid4(), _auth(), session))
    assert exc.value.status_code == 404


def test_revoke_device_also_revokes_credentials_and_grant() -> None:
    session = _Session({"select 1 from control.device_team_grants": (1,)})
    result = asyncio.run(revoke_device(uuid4(), uuid4(), _auth(), session))
    assert result["status"] == "revoked"
    assert any("update control.devices set status = 'revoked'" in sql for sql, _ in session.calls)
    assert any("update control.device_credentials set revoked_at" in sql
               for sql, _ in session.calls)
    assert any("update control.device_team_grants" in sql for sql, _ in session.calls)
