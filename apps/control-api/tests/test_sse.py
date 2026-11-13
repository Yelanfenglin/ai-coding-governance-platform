"""SSE 事件流：帧格式、游标推进、不丢不重与路由注册。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from starlette.requests import Request

import app.routes.events as events_module
from app.main import app
from app.routes.events import (
    event_stream,
    fetch_events_since,
    format_sse_event,
    parse_last_event_id,
)

TEAM = uuid4()
TICKET = uuid4()
USER = uuid4()
NOW = datetime.now(UTC)


def _row(sequence: int, event_type: str = "ticket.created") -> tuple:
    return (sequence, event_type, {"step": sequence}, NOW, None, None)


class _Result:
    def __init__(self, rows: list[tuple] | None = None) -> None:
        self._rows = rows or []

    def all(self) -> list[tuple]:
        return self._rows

    def first(self) -> tuple | None:
        return self._rows[0] if self._rows else None


class _Session:
    def __init__(self, batches: list[list[tuple]] | None = None) -> None:
        self.batches = list(batches or [])
        self.calls: list[tuple[str, object]] = []

    async def execute(self, statement: object, params: object = None) -> _Result:
        self.calls.append((str(statement), params))
        rows = self.batches.pop(0) if self.batches else []
        return _Result(rows)

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None


def _request(headers: dict[str, str] | None = None) -> Request:
    raw = [(key.lower().encode(), value.encode()) for key, value in (headers or {}).items()]
    scope = {"type": "http", "method": "GET", "path": "/", "headers": raw,
             "query_string": b"", "scheme": "http", "server": ("test", 80)}
    return Request(scope)


def test_route_is_registered() -> None:
    # 新版 FastAPI 把 include_router 的路由包在 _IncludedRouter 里，
    # app.routes[*].path 不再平铺；用 OpenAPI 契约断言更稳。
    paths = app.openapi()["paths"]
    assert "/api/v1/teams/{team_id}/tickets/{ticket_id}/events" in paths


def test_format_sse_event_carries_id_event_and_json_data() -> None:
    frame = format_sse_event(_row(7, "ticket.completed"))
    assert frame.startswith("id: 7\nevent: ticket.completed\ndata: ")
    assert frame.endswith("\n\n")
    data_line = next(line for line in frame.splitlines() if line.startswith("data: "))
    assert '"ticket_sequence": 7' in data_line
    assert "\n" not in data_line[6:]  # JSON 内的换行必须被转义


def test_format_sse_event_sanitizes_event_name() -> None:
    frame = format_sse_event(_row(1, "bad\nname"))
    assert "event: bad name" in frame
    assert "event: bad\n" not in frame


def test_parse_last_event_id_prefers_query_then_header() -> None:
    assert parse_last_event_id(_request({"Last-Event-ID": "5"}), None) == 5
    assert parse_last_event_id(_request({"Last-Event-ID": "5"}), 2) == 2
    assert parse_last_event_id(_request(), None) == 0
    assert parse_last_event_id(_request({"Last-Event-ID": "not-a-number"}), None) == 0
    assert parse_last_event_id(_request({"Last-Event-ID": "-3"}), None) == 0


def test_fetch_events_since_passes_cursor_and_limit() -> None:
    session = _Session([[_row(4)]])
    rows = asyncio.run(fetch_events_since(
        session, ticket_id=TICKET, team_id=TEAM, after_sequence=3, limit=50
    ))
    assert len(rows) == 1
    _, params = session.calls[0]
    assert params["after"] == 3 and params["limit"] == 50
    assert params["id"] == str(TICKET) and params["t"] == str(TEAM)
    assert "ticket_sequence > :after" in session.calls[0][0]


def test_event_stream_advances_cursor_without_gap_or_duplicate(monkeypatch) -> None:
    """批 1 给 1/2/3，批 2 空（心跳），批 3 给新事件 4：不能重发也不能漏。"""
    session = _Session([[_row(1), _row(2), _row(3)], [], [_row(4)]])
    monkeypatch.setattr(events_module, "SessionLocal", lambda: session)

    async def noop(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(events_module, "set_app_role", noop)
    monkeypatch.setattr(events_module, "set_tenant_context", noop)

    frames = asyncio.run(_collect(event_stream(
        TEAM, TICKET, USER, poll_seconds=0, max_batches=3
    )))
    ids = _ids(frames)
    assert ids == [1, 2, 3, 4]
    assert any(chunk.startswith(": keep-alive") for chunk in frames)
    assert any("stream_end" in chunk for chunk in frames)
    # 第三批查询用的游标必须是 3（已交付的最大 id）
    after_values = [params["after"] for _, params in session.calls
                    if isinstance(params, dict) and "after" in params]
    assert after_values == [0, 3, 3]


def test_event_stream_respects_last_event_id(monkeypatch) -> None:
    session = _Session([[_row(8), _row(9)]])
    monkeypatch.setattr(events_module, "SessionLocal", lambda: session)

    async def noop(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(events_module, "set_app_role", noop)
    monkeypatch.setattr(events_module, "set_tenant_context", noop)

    frames = asyncio.run(_collect(event_stream(
        TEAM, TICKET, USER, last_event_id=7, poll_seconds=0, max_batches=1
    )))
    assert _ids(frames) == [8, 9]
    _, params = session.calls[0]
    assert params["after"] == 7


@pytest.mark.parametrize("raw", ["", "0", "1"])
def test_parse_last_event_id_accepts_empty_and_zero(raw: str) -> None:
    request = _request({"Last-Event-ID": raw}) if raw else _request()
    assert parse_last_event_id(request, None) == (int(raw) if raw else 0)


def _ids(frames: list[str]) -> list[int]:
    return [
        int(line[4:])
        for frame in frames
        for line in frame.splitlines()
        if line.startswith("id: ")
    ]


async def _collect(stream) -> list[str]:
    return [chunk async for chunk in stream]
