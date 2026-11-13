from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.db import get_session
from app.deps import AuthContext, require_team_role
from app.main import app
from app.security import token_hash


class _Result:
    def __init__(self, row: object = None, scalar_value: object = None) -> None:
        self._row = row
        self._scalar = scalar_value

    def first(self) -> object:
        return self._row

    def scalar(self) -> object:
        return self._scalar

    def all(self) -> list[object]:
        return []


class _Session:
    def __init__(self, membership: object = None) -> None:
        self.membership = membership

    async def execute(self, statement: object, params: object = None) -> _Result:
        sql = str(statement)
        if "team_memberships m" in sql and "where m.team_id" in sql:
            return _Result(row=self.membership)
        if "current_setting" in sql:
            return _Result(scalar_value="ctx")
        if "count(*)" in sql:
            return _Result(scalar_value=0)
        return _Result()

    async def commit(self) -> None:
        return None


def _auth() -> AuthContext:
    return AuthContext(
        session_id=uuid4(),
        user_id=uuid4(),
        email="x@example.com",
        display_name="X",
        csrf_hash=token_hash("csrf"),
    )


async def _stub_session():
    yield _Session()


def _run(required: str, membership: object) -> AuthContext:
    check = require_team_role(required)
    return asyncio.run(check(
        request=SimpleNamespace(method="GET"),
        team_id=uuid4(),
        auth=_auth(),
        x_csrf_token=None,
        control_csrf=None,
        session=_Session(membership),
    ))


def test_overview_requires_authentication() -> None:
    app.dependency_overrides[get_session] = _stub_session
    try:
        client = TestClient(app)
        response = client.get(f"/api/v1/teams/{uuid4()}/overview")
        assert response.status_code == 401
    finally:
        app.dependency_overrides.clear()


def test_require_team_role_hides_teams_the_user_is_not_in() -> None:
    with pytest.raises(HTTPException) as exc:
        _run("member", None)
    assert exc.value.status_code == 404


def test_require_team_role_rejects_insufficient_role() -> None:
    with pytest.raises(HTTPException) as exc:
        _run("member", ("viewer",))
    assert exc.value.status_code == 403


def test_require_team_role_accepts_member_and_admin() -> None:
    assert isinstance(_run("member", ("member",)), AuthContext)
    assert isinstance(_run("member", ("admin",)), AuthContext)
