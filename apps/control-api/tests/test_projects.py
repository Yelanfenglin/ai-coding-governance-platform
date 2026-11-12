from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

from fastapi import Response
from fastapi.testclient import TestClient

from app.db import get_session
from app.deps import AuthContext
from app.main import app
from app.routes.projects import ProjectCreate, create_project, list_projects
from app.security import token_hash


class _Result:
    def __init__(self, row: object = None, rows: list[object] | None = None) -> None:
        self._row = row
        self._rows = rows or []

    def first(self) -> object:
        return self._row

    def all(self) -> list[object]:
        return self._rows


class _Session:
    def __init__(self, *, existing: object = None, created: object = None,
                 rows: list[object] | None = None) -> None:
        self.calls: list[tuple[str, object]] = []
        self._selects = 0
        self._existing = existing
        self._created = created
        self._rows = rows or []

    async def execute(self, statement: object, params: object = None) -> _Result:
        sql = str(statement)
        self.calls.append((sql, params))
        if "insert into control.projects" in sql:
            return _Result()
        if "set_config" in sql:
            return _Result()
        if "order by created_at" in sql:
            return _Result(rows=self._rows)
        self._selects += 1
        row = self._existing if self._selects == 1 else self._created
        return _Result(row=row)

    async def commit(self) -> None:
        self.calls.append(("commit", None))


async def _stub_session():
    yield _Session()


def _auth() -> AuthContext:
    return AuthContext(
        session_id=uuid4(), user_id=uuid4(), email="p@example.com",
        display_name="P", csrf_hash=token_hash("c"),
    )


def _row(slug: str = "alpha") -> tuple:
    return (uuid4(), slug, "Alpha", "none", None, datetime.now(UTC))


def test_create_requires_authentication() -> None:
    app.dependency_overrides[get_session] = _stub_session
    try:
        client = TestClient(app)
        response = client.post(
            f"/api/v1/teams/{uuid4()}/projects",
            json={"slug": "alpha", "name": "Alpha"},
        )
        assert response.status_code == 401
    finally:
        app.dependency_overrides.clear()


def test_create_is_idempotent_on_team_slug() -> None:
    existing = _row()
    session = _Session(existing=existing)
    # FastAPI 的 status_code=201 在请求处理阶段注入，直接调函数时需显式模拟。
    response = Response(status_code=201)
    result = asyncio.run(create_project(uuid4(), ProjectCreate(slug="alpha", name="Alpha"),
                                        response, _auth(), session))
    assert response.status_code == 200
    assert result["id"] == str(existing[0])
    assert not any("insert into" in sql for sql, _ in session.calls)


def test_create_insert_binds_team_and_owner() -> None:
    auth = _auth()
    team_id = uuid4()
    created = _row()
    session = _Session(created=created)
    response = Response(status_code=201)
    result = asyncio.run(create_project(team_id, ProjectCreate(slug="alpha", name="Alpha"),
                                        response, auth, session))
    assert response.status_code == 201
    assert result["slug"] == "alpha"
    insert = next((sql, params) for sql, params in session.calls
                  if "insert into control.projects" in sql)
    assert insert[1]["t"] == str(team_id)
    assert insert[1]["u"] == str(auth.user_id)


def test_list_is_always_team_scoped() -> None:
    team_id = uuid4()
    session = _Session(rows=[_row("a"), _row("b")])
    result = asyncio.run(list_projects(team_id, _auth(), session))
    assert len(result["projects"]) == 2
    selects = [(sql, params) for sql, params in session.calls
               if sql.startswith("select") and "set_config" not in sql]
    assert selects
    for sql, params in selects:
        assert "team_id = :t" in sql, "projects 没有 RLS，必须显式按 team_id 过滤"
        assert params == {"t": str(team_id)}
