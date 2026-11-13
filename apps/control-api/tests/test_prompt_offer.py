"""Prompt 随 offer 下发（D6 收尾）。

- inline 工单解密后放进 offer；
- 解密失败（密钥缺失/版本不符/篡改）一律不发，靠重连重试；
- offer 里只带 prompt_hash 供审计，正文不进 journal（daemon 侧白名单已保证）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import app.dispatch_service as dispatch_service
from app.crypto import PromptCipherError
from app.dispatch_service import pending_offers


class _Result:
    def __init__(self, rows: list[object] | None = None, row: object = None) -> None:
        self._rows = rows or []
        self._row = row

    def all(self) -> list[object]:
        return self._rows

    def first(self) -> object:
        return self._row


class _Session:
    def __init__(self, rows: list[tuple]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, object]] = []

    async def execute(self, statement: object, params: object = None) -> _Result:
        sql = str(statement)
        self.calls.append((sql, params))
        if "select team_id from control.device_team_grants" in sql:
            return _Result(row=(uuid4(),))
        if "from control.dispatch_commands c" in sql:
            return _Result(rows=self.rows)
        return _Result()

    async def commit(self) -> None:
        return None


def _row() -> tuple:
    return (
        uuid4(), "ck-1", datetime.now(UTC), uuid4(), uuid4(), uuid4(),
        1, 1, b"ct", b"nonce", 1, "hash-1",
    )


async def test_inline_prompt_is_decrypted_into_offer(monkeypatch) -> None:
    monkeypatch.setattr(dispatch_service, "decrypt_prompt", lambda *_: "do the thing")
    session = _Session([_row()])
    offers = await pending_offers(session, device_id=uuid4())
    assert len(offers) == 1
    assert offers[0]["prompt"] == "do the thing"
    assert offers[0]["prompt_hash"] == "hash-1"


async def test_decrypt_failure_skips_offer(monkeypatch) -> None:
    def boom(*_args):
        raise PromptCipherError("key missing")

    monkeypatch.setattr(dispatch_service, "decrypt_prompt", boom)
    session = _Session([_row()])
    assert await pending_offers(session, device_id=uuid4()) == []


async def test_query_only_selects_inline_and_unexpired(monkeypatch) -> None:
    monkeypatch.setattr(dispatch_service, "decrypt_prompt", lambda *_: "p")
    session = _Session([])
    await pending_offers(session, device_id=uuid4())
    sql = next(sql for sql, _ in session.calls if "from control.dispatch_commands c" in sql)
    assert "t.prompt_storage = 'inline'" in sql
    assert "t.prompt_expires_at > now()" in sql


async def test_offer_does_not_carry_ciphertext(monkeypatch) -> None:
    monkeypatch.setattr(dispatch_service, "decrypt_prompt", lambda *_: "p")
    session = _Session([_row()])
    offers = await pending_offers(session, device_id=uuid4())
    assert "prompt_ciphertext" not in offers[0]
    assert set(offers[0]) == {
        "type", "assignment_id", "command_key", "expires_at", "ticket_id",
        "project_id", "workspace_binding_id", "lease_epoch", "attempt_no",
        "prompt", "prompt_hash", "workspace_identity_hash",
    }
