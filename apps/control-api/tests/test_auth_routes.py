from __future__ import annotations

from fastapi.testclient import TestClient

from app.db import get_session
from app.main import app


class _EmptyResult:
    def first(self):
        return None


class _StubSession:
    async def execute(self, *_args, **_kwargs):
        return _EmptyResult()

    async def commit(self) -> None:
        return None


async def _stub_session():
    yield _StubSession()


def test_login_rejects_unknown_user() -> None:
    app.dependency_overrides[get_session] = _stub_session
    try:
        client = TestClient(app)
        response = client.post(
            "/api/v1/auth/login",
            json={"email": "nobody@example.com", "password": "x"},
        )
        assert response.status_code == 401
        assert response.json()["detail"] == "invalid credentials"
    finally:
        app.dependency_overrides.clear()


def test_me_requires_authentication() -> None:
    app.dependency_overrides[get_session] = _stub_session
    try:
        client = TestClient(app)
        response = client.get("/api/v1/auth/me")
        assert response.status_code == 401
    finally:
        app.dependency_overrides.clear()
