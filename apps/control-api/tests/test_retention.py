from __future__ import annotations

import asyncio
from uuid import uuid4

from app.retention import purge_expired_prompts


class _Result:
    def __init__(self, rows: list[object] | None = None, row: object = None) -> None:
        self._rows = rows or []
        self._row = row

    def all(self) -> list[object]:
        return self._rows

    def first(self) -> object:
        return self._row


class _Session:
    def __init__(self, candidates: list[tuple], purge_results: list[object]) -> None:
        self.calls: list[tuple[str, object]] = []
        self.candidates = candidates
        self.purge_results = list(purge_results)
        self._seq = 0

    async def execute(self, statement: object, params: object = None) -> _Result:
        sql = str(statement)
        self.calls.append((sql, params))
        if "select t.id, t.team_id, t.status" in sql:
            return _Result(rows=self.candidates)
        if "update control.tickets" in sql and "prompt_storage = 'purged'" in sql:
            return _Result(row=self.purge_results.pop(0))
        if "returning next_sequence - 1" in sql:
            self._seq += 1
            return _Result(row=(self._seq,))
        return _Result()

    async def commit(self) -> None:
        self.calls.append(("commit", None))


def test_purges_expired_and_cancels_unassigned() -> None:
    queued, completed = uuid4(), uuid4()
    session = _Session(
        candidates=[(queued, uuid4(), "QUEUED"), (completed, uuid4(), "COMPLETED")],
        purge_results=[("CANCELLED",), ("COMPLETED",)],
    )
    stats = asyncio.run(purge_expired_prompts(session))

    assert stats == {"scanned": 2, "purged": 2, "cancelled": 1}
    assert session.calls[-1][0] == "commit"
    events = [params for sql, params in session.calls
              if "insert into control.ticket_events" in sql]
    assert len(events) == 1
    assert events[0]["type"] == "ticket.prompt_purged"
    assert '"previous_status": "QUEUED"' in events[0]["payload"]
    purge_params = next(params for sql, params in session.calls
                        if "prompt_storage = 'purged'" in sql)
    assert set(purge_params) >= {"now", "id"}


def test_candidate_query_is_limited_and_skips_locked_rows() -> None:
    session = _Session(candidates=[], purge_results=[])
    asyncio.run(purge_expired_prompts(session, limit=25))
    sql, params = next((sql, params) for sql, params in session.calls
                       if "select t.id, t.team_id, t.status" in sql)
    assert "for update skip locked" in sql
    assert "prompt_storage in ('inline', 'artifact')" in sql
    assert "prompt_expires_at <= :now" in sql
    assert "t.payload->>'to'" in sql or "e.payload->>'to'" in sql
    assert params["limit"] == 25


def test_empty_batch_still_commits() -> None:
    session = _Session(candidates=[], purge_results=[])
    stats = asyncio.run(purge_expired_prompts(session))
    assert stats == {"scanned": 0, "purged": 0, "cancelled": 0}
    assert ("commit", None) in session.calls


def test_concurrent_worker_skip_does_not_count() -> None:
    session = _Session(candidates=[(uuid4(), uuid4(), "QUEUED")], purge_results=[None])
    stats = asyncio.run(purge_expired_prompts(session))
    assert stats == {"scanned": 1, "purged": 0, "cancelled": 0}
