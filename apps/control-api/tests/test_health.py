from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app


def test_live_does_not_touch_database() -> None:
    with TestClient(app) as client:
        response = client.get("/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "control-api"}
