"""P1-1 回归：RAG 去重/版本晋升/ advisory 锁必须按 team 限定作用域。

不连真实 DB：用捕获 statement 的假 session，断言生成的 SQL 里带 `team_id` 过滤，
并验证 advisory key 因 team 不同而不同。真实跨团队入库行为由后端评审脚本复现。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import uuid4

from app.db.repo import DocumentStatus, RagRepository


class _Result:
    def __init__(self, value=None) -> None:
        self._value = value

    def scalar_one_or_none(self):
        return self._value

    def scalar(self):
        return self._value

    def scalars(self):
        return self

    def all(self):
        return []

    def first(self):
        return self._value


class _CapturingSession:
    def __init__(self, *, count: int = 0) -> None:
        self.statements: list[str] = []
        self.params: list[dict] = []
        self._count = count

    async def execute(self, statement, params=None, **kwargs):
        self.statements.append(str(statement))
        if params is not None:
            self.params.append(dict(params))
        return _Result(self._count)

    async def scalar(self, statement):
        self.statements.append(str(statement))
        return self._count

    async def refresh(self, obj, attribute_names=None) -> None:
        return None

    async def flush(self) -> None:
        return None

    def add(self, obj) -> None:
        return None

    def in_transaction(self) -> bool:
        return True


def test_find_identical_filters_by_team() -> None:
    session = _CapturingSession()
    repo = RagRepository(session)
    asyncio.run(repo.find_identical("prod", "v1", "sha", team_id="team-a"))
    statement = next(sql for sql in session.statements if "documents" in sql)
    where = statement.split("WHERE", 1)[-1]  # 只看 WHERE，防止 team_id 只出现在 SELECT 列
    assert "team_id" in where, statement


def test_advisory_key_scoped_by_team() -> None:
    assert RagRepository._product_advisory_key("prod", "team-a") != \
        RagRepository._product_advisory_key("prod", "team-b")
    # 同 team + 同 product 稳定。
    assert RagRepository._product_advisory_key("prod", "team-a") == \
        RagRepository._product_advisory_key("prod", "team-a")


def test_activate_supersede_scope_includes_team(monkeypatch) -> None:
    team_id = "team-a"
    candidate = SimpleNamespace(
        id=uuid4(), product="prod", team_id=team_id,
        status=DocumentStatus.PARSING, current=False,
        superseded_at=None, parse_error=None, ingest_stage="parsing", progress=50,
    )

    async def _fake_get(self, document_id, *, for_update=False):
        return candidate

    monkeypatch.setattr(RagRepository, "get_document", _fake_get)

    session = _CapturingSession(count=0)
    repo = RagRepository(session)
    superseded = asyncio.run(repo.activate_candidate(candidate.id, expected_vector_count=0))
    assert superseded == ()

    update_sql = next(
        sql for sql in session.statements if "UPDATE" in sql and "superseded_at" in sql
    )
    where = update_sql.split("WHERE", 1)[-1]  # 版本晋升的 WHERE 必须带 team_id
    assert "team_id" in where, update_sql
    assert candidate.current is True
    assert candidate.status == DocumentStatus.PARSED
