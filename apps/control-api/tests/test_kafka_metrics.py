"""K5 指标：Outbox/lag/DLQ/对账口径（纯 fake，不连 Kafka/PG）。"""

from __future__ import annotations

import asyncio
from typing import Any

from app.kafka.metrics import _db_metrics


class _Result:
    def __init__(self, rows: list[tuple] | None = None) -> None:
        self._rows = rows or []

    def all(self):
        return self._rows

    def first(self):
        return self._rows[0] if self._rows else None

    def scalar(self):
        return self._rows[0][0] if self._rows else None


class _Session:
    def __init__(self, *, dead: bool = False) -> None:
        self.dead = dead
        self.queries: list[str] = []

    async def execute(self, statement: Any, params: Any = None):
        sql = str(statement)
        self.queries.append(sql)
        if "from control.outbox_events group by state" in sql:
            return _Result([("pending", 3), ("processing", 1), ("done", 10)])
        if "min(created_at)" in sql:
            return _Result([(12.5,)])
        if "from control.processed_events" in sql:
            return _Result([("lab-ticket-stats-v1", 10), ("lab-ticket-activity-v1", 10)])
        if "consumer_dead_letters" in sql:
            return _Result([("lab-ticket-stats-v1", 2, 1, 1, 0)])
        if "ticket_event_stats)," in sql:
            return _Result([(20, 21)])
        if "with source as" in sql:
            if self.dead:
                return _Result([("team-1", 10, 9, 10)])
            return _Result([("team-1", 10, 10, 10)])
        return _Result()


class _Ctx:
    def __init__(self, session: _Session) -> None:
        self.session = session

    async def __aenter__(self) -> _Session:
        return self.session

    async def __aexit__(self, *_exc) -> bool:
        return False


def test_outbox_backlog_and_age() -> None:
    report = asyncio.run(_db_metrics(lambda: _Ctx(_Session()), "kafka.ticket-events.v1"))
    assert report["outbox"]["counts"] == {"pending": 3, "processing": 1, "done": 10}
    # 积压 = pending + processing（done 不算）
    assert report["outbox"]["backlog"] == 4
    assert report["outbox"]["oldest_unfinished_age_seconds"] == 12.5


def test_dead_letters_are_grouped_by_category() -> None:
    report = asyncio.run(_db_metrics(lambda: _Ctx(_Session()), "kafka.ticket-events.v1"))
    assert report["dead_letters"]["lab-ticket-stats-v1"] == {
        "total": 2, "contract": 1, "conflict": 1, "retry_exhausted": 0,
    }


def test_reconciliation_flags_mismatch() -> None:
    ok = asyncio.run(_db_metrics(lambda: _Ctx(_Session()), "kafka.ticket-events.v1"))
    assert ok["reconciliation"]["consistent"] is True
    assert ok["reconciliation"]["mismatched"] == []

    broken = asyncio.run(
        _db_metrics(lambda: _Ctx(_Session(dead=True)), "kafka.ticket-events.v1"))
    assert broken["reconciliation"]["consistent"] is False
    assert broken["reconciliation"]["mismatched"][0]["stats_count"] == 9


def test_reconcile_query_is_scoped_to_destination() -> None:
    session = _Session()
    asyncio.run(_db_metrics(lambda: _Ctx(session), "kafka.ticket-events.v1"))
    assert any("o.destination = :dest" in sql for sql in session.queries)
