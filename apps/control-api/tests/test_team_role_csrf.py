from __future__ import annotations

from uuid import UUID, uuid4

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.db import get_session
from app.deps import AuthContext, current_auth, require_team_role
from app.security import token_hash

TOKEN = "csrf-token-for-tests"


class _RoleResult:
    def first(self) -> tuple[str]:
        return ("admin",)


class _StubSession:
    async def execute(self, *_args, **_kwargs) -> _RoleResult:
        return _RoleResult()


async def _stub_session():
    yield _StubSession()


def _auth() -> AuthContext:
    return AuthContext(
        session_id=uuid4(),
        user_id=uuid4(),
        email="admin@example.com",
        display_name="Admin",
        csrf_hash=token_hash(TOKEN),
    )


def _client() -> TestClient:
    app = FastAPI()

    @app.post("/teams/{team_id}/write")
    async def write(
        team_id: UUID,
        auth: AuthContext = Depends(require_team_role("member")),
    ) -> dict[str, str]:
        return {"ok": "true", "user": auth.email}

    @app.get("/teams/{team_id}/read")
    async def read(
        team_id: UUID,
        auth: AuthContext = Depends(require_team_role("member")),
    ) -> dict[str, str]:
        return {"ok": "true", "user": auth.email}

    app.dependency_overrides[current_auth] = _auth
    app.dependency_overrides[get_session] = _stub_session
    return TestClient(app)


def test_state_changing_request_requires_csrf_header() -> None:
    client = _client()
    client.cookies.set("control_csrf", TOKEN)
    response = client.post(f"/teams/{uuid4()}/write")
    assert response.status_code == 403


def test_state_changing_request_rejects_wrong_csrf_header() -> None:
    client = _client()
    client.cookies.set("control_csrf", TOKEN)
    response = client.post(
        f"/teams/{uuid4()}/write", headers={"X-CSRF-Token": "wrong-token"}
    )
    assert response.status_code == 403


def test_state_changing_request_accepts_matching_csrf_header() -> None:
    client = _client()
    client.cookies.set("control_csrf", TOKEN)
    response = client.post(
        f"/teams/{uuid4()}/write", headers={"X-CSRF-Token": TOKEN}
    )
    assert response.status_code == 200
    assert response.json()["ok"] == "true"


def test_read_request_does_not_require_csrf_header() -> None:
    client = _client()
    response = client.get(f"/teams/{uuid4()}/read")
    assert response.status_code == 200
