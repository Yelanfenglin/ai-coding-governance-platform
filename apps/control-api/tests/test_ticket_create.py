from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from fastapi import HTTPException, Response
from fastapi.testclient import TestClient

from app import crypto
from app.db import get_session
from app.deps import AuthContext
from app.main import app
from app.routes.tickets import TicketCreate, create_ticket
from app.security import token_hash

#: 本地占位密钥（base64url 32B），仅让单测能跑真实 AES-GCM。
_TEST_KEY = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"


class _Result:
    def __init__(self, row: object = None) -> None:
        self._row = row

    def first(self) -> object:
        return self._row

    def scalar(self) -> object:
        return self._row[0] if self._row else None


class _Session:
    def __init__(self, results: dict[str, object] | None = None) -> None:
        self.calls: list[tuple[str, object]] = []
        self.results = results or {}
        self._seq = 0

    async def execute(self, statement: object, params: object = None) -> _Result:
        sql = str(statement)
        self.calls.append((sql, params))
        if "returning next_sequence - 1" in sql:
            self._seq += 1
            return _Result((self._seq,))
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
        session_id=uuid4(), user_id=uuid4(), email="t@example.com",
        display_name="T", csrf_hash=token_hash("c"),
    )


def _body(**kwargs: object) -> TicketCreate:
    values = {
        "conversation_id": uuid4(),
        "idempotency_key": "idem-1",
        "request_hash": "req-1",
        "policy_version": "v1",
        "prompt": "你好，Agent",
    }
    values.update(kwargs)
    return TicketCreate(**values)


def _run(body: TicketCreate, session: _Session, auth: AuthContext | None = None,
         response: Response | None = None) -> dict[str, object]:
    return asyncio.run(create_ticket(
        uuid4(), uuid4(), body, response or Response(status_code=201),
        auth or _auth(), session,
    ))


def test_create_requires_authentication() -> None:
    app.dependency_overrides[get_session] = _stub_session
    try:
        client = TestClient(app)
        response = client.post(
            f"/api/v1/teams/{uuid4()}/projects/{uuid4()}/tickets",
            json={"conversation_id": str(uuid4()), "idempotency_key": "k",
                  "request_hash": "r", "policy_version": "v1", "prompt": "x"},
        )
        assert response.status_code == 401
    finally:
        app.dependency_overrides.clear()


def test_inline_encrypts_and_never_stores_plaintext(monkeypatch) -> None:
    monkeypatch.setattr(crypto.settings, "prompt_key", _TEST_KEY)
    session = _Session({"select id from control.conversations": (uuid4(),)})
    result = _run(_body(), session)
    assert result["status"] == "QUEUED" and result["prompt_storage"] == "inline"
    insert = next((sql, params) for sql, params in session.calls
                  if "insert into control.tickets" in sql)
    assert insert[1]["ct"] and bytes(insert[1]["ct"]) != "你好，Agent".encode()
    assert len(insert[1]["nonce"]) == 12
    assert insert[1]["kver"] == 1
    assert insert[1]["ref"] is None
    assert result["ticket_sequence"] == 1
    assert any("event_stream_cursors" in sql for sql, _ in session.calls)


def test_idempotent_replay_returns_same_id_without_insert() -> None:
    existing_id = uuid4()
    session = _Session({
        "select id, request_hash from control.tickets": (existing_id, "req-1"),
    })
    response = Response(status_code=201)
    result = _run(_body(), session, response=response)
    assert response.status_code == 200
    assert result["id"] == str(existing_id) and result["idempotent"] is True
    assert not any("insert into control.tickets" in sql for sql, _ in session.calls)


def test_idempotency_key_reuse_with_different_request_is_409() -> None:
    session = _Session({
        "select id, request_hash from control.tickets": (uuid4(), "different"),
    })
    with pytest.raises(HTTPException) as exc:
        _run(_body(), session)
    assert exc.value.status_code == 409


def test_conversation_of_another_project_is_404(monkeypatch) -> None:
    monkeypatch.setattr(crypto.settings, "prompt_key", _TEST_KEY)
    session = _Session()  # conversation 查询返回 None
    with pytest.raises(HTTPException) as exc:
        _run(_body(), session)
    assert exc.value.status_code == 404


def test_missing_key_fails_closed(monkeypatch) -> None:
    monkeypatch.setattr(crypto.settings, "prompt_key", None)
    session = _Session({"select id from control.conversations": (uuid4(),)})
    with pytest.raises(HTTPException) as exc:
        _run(_body(), session)
    assert exc.value.status_code == 503
    assert not any("insert into control.tickets" in sql for sql, _ in session.calls)


def test_staging_artifact_cannot_create_ticket(monkeypatch) -> None:
    monkeypatch.setattr(crypto.settings, "prompt_key", _TEST_KEY)
    session = _Session({
        "select id from control.conversations": (uuid4(),),
        "select state from control.artifacts": ("staging",),
    })
    body = _body(prompt=None, mode="artifact",
                 prompt_artifact_ref=uuid4(), prompt_hash="a" * 64)
    with pytest.raises(HTTPException) as exc:
        _run(body, session)
    assert exc.value.status_code == 409


def test_active_artifact_creates_ticket(monkeypatch) -> None:
    monkeypatch.setattr(crypto.settings, "prompt_key", _TEST_KEY)
    session = _Session({
        "select id from control.conversations": (uuid4(),),
        "select state from control.artifacts": ("active",),
    })
    ref = uuid4()
    result = _run(_body(prompt=None, mode="artifact",
                        prompt_artifact_ref=ref, prompt_hash="a" * 64), session)
    assert result["prompt_storage"] == "artifact" and result["ticket_sequence"] == 1
    insert = next((sql, params) for sql, params in session.calls
                  if "insert into control.tickets" in sql)
    assert insert[1]["ref"] == str(ref)
    assert insert[1]["ct"] is None
