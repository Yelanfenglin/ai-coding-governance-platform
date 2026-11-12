from __future__ import annotations

from uuid import uuid4

from app import db


class _Result:
    def first(self) -> None:
        return None


class _Session:
    """记录 SQL 与参数，不连数据库。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    async def execute(self, statement: object, params: object = None) -> _Result:
        self.calls.append((str(statement), params))
        return _Result()


async def test_set_app_role_drops_privileges_in_transaction() -> None:
    session = _Session()
    await db.set_app_role(session)
    assert "set local role control_api" in session.calls[0][0]
    assert "SET ROLE" not in session.calls[0][0].upper().replace("SET LOCAL ROLE", "")


async def test_tenant_context_is_transaction_local() -> None:
    session = _Session()
    team_id, user_id = uuid4(), uuid4()
    await db.set_tenant_context(session, team_id, user_id)
    assert len(session.calls) == 2
    assert all("set_config" in sql and ", true)" in sql for sql, _ in session.calls)
    assert session.calls[0][1] == {"v": str(team_id)}
    assert session.calls[1][1] == {"v": str(user_id)}
    assert "app.team_id" in session.calls[0][0]
    assert "app.user_id" in session.calls[1][0]


async def test_clear_tenant_context_resets_both_keys() -> None:
    session = _Session()
    await db.clear_tenant_context(session)
    assert len(session.calls) == 2
    assert all("''" in sql for sql, _ in session.calls)


def test_app_role_is_not_a_privileged_role_name() -> None:
    assert db.APP_ROLE == "control_api"
    assert db.APP_ROLE not in {"rag", "postgres", "control_api_app"}


async def test_app_role_state_inspects_session_user() -> None:
    session = _Session()
    state = await db.app_role_state(session)
    assert "session_user" in session.calls[0][0]
    assert state["member"] is False  # _Result.first() -> None 走保守兜底
