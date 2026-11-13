"""Diff 工件：落盘校验、下载授权与审计。"""

from __future__ import annotations

import asyncio
import hashlib
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.artifact_store import ArtifactPathError, artifact_path, store_artifact
from app.deps import AuthContext
from app.routes.artifacts import download_artifact
from app.security import token_hash
from app.settings import settings


class _Result:
    def __init__(self, row: object = None) -> None:
        self._row = row

    def first(self) -> object:
        return self._row

    def all(self) -> list[object]:
        return []


class _Session:
    def __init__(
        self, results: dict[str, object] | None = None, *, fail_on_insert: bool = False
    ) -> None:
        self.calls: list[tuple[str, object]] = []
        self.results = results or {}
        self.fail_on_insert = fail_on_insert
        self.rollbacks = 0

    async def execute(self, statement: object, params: object = None) -> _Result:
        sql = str(statement)
        self.calls.append((sql, params))
        if self.fail_on_insert and "insert into control.artifacts" in sql:
            raise RuntimeError("simulated DB constraint failure")
        for key, value in self.results.items():
            if key in sql:
                return value if isinstance(value, _Result) else _Result(row=value)
        return _Result()

    async def commit(self) -> None:
        self.calls.append(("commit", None))

    async def rollback(self) -> None:
        self.rollbacks += 1


def _auth() -> AuthContext:
    return AuthContext(
        session_id=uuid4(), user_id=uuid4(), email="a@example.com",
        display_name="A", csrf_hash=token_hash("c"),
    )


def _store(session: _Session, **overrides) -> dict:
    content = overrides.pop("content", "diff --git a/x b/x\n+hello\n")
    payload = {
        "device_id": uuid4(),
        "assignment_id": uuid4(),
        "lease_epoch": 1,
        "kind": "diff",
        "content_class": "sensitive",
        "content": content,
        "sha256": hashlib.sha256(content.encode()).hexdigest(),
        "size_bytes": len(content.encode()),
    }
    payload.update(overrides)
    return asyncio.run(store_artifact(session, **payload))


def test_store_rejects_sha_mismatch(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "artifact_dir", str(tmp_path))
    session = _Session({"select team_id": (uuid4(),)})
    assert _store(session, sha256="0" * 64)["code"] == 400


def test_store_rejects_oversized(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "artifact_dir", str(tmp_path))
    monkeypatch.setattr(settings, "max_artifact_bytes", 10)
    session = _Session({"select team_id": (uuid4(),)})
    assert _store(session)["code"] == 413


def test_store_rejects_inactive_assignment(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "artifact_dir", str(tmp_path))
    session = _Session({"select team_id": (uuid4(),)})
    result = _store(session)
    assert result["code"] == 409


def test_store_writes_content_and_metadata(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "artifact_dir", str(tmp_path))
    ticket = uuid4()
    session = _Session({
        "select team_id": (uuid4(),),
        "select ticket_id from control.assignments": (ticket,),
    })
    result = _store(session)
    assert result["ok"] is True
    path = artifact_path(result["artifact_id"], "diff")
    assert path.exists() and "+hello" in path.read_text(encoding="utf-8")
    insert = next(params for sql, params in session.calls
                  if "insert into control.artifacts" in sql)
    assert insert["ticket"] == str(ticket) and insert["kind"] == "diff"


def test_download_missing_artifact_is_404() -> None:
    session = _Session()
    with pytest.raises(HTTPException) as exc:
        asyncio.run(download_artifact(uuid4(), uuid4(), _auth(), session))
    assert exc.value.status_code == 404


def test_download_returns_content_and_writes_audit(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "artifact_dir", str(tmp_path))
    artifact_id = uuid4()
    path = artifact_path(artifact_id, "diff")
    path.write_bytes(b"+line\n")
    session = _Session({
        "select ticket_id, kind, sha256, size_bytes, state from control.artifacts":
            (uuid4(), "diff", "sha", 6, "active"),
    })
    response = asyncio.run(download_artifact(uuid4(), artifact_id, _auth(), session))
    assert response.body == b"+line\n"
    assert any("insert into control.audit_events" in sql for sql, _ in session.calls)
    audit_sql, audit_params = next(
        (sql, params) for sql, params in session.calls
        if "insert into control.audit_events" in sql
    )
    assert "artifact.downloaded" in audit_sql
    assert audit_params["id"] == str(artifact_id)


# -- 安全复验负测 ---------------------------------------------------------

def _active_session() -> _Session:
    return _Session({
        "select team_id": (uuid4(),),
        "select ticket_id from control.assignments": (uuid4(),),
    })


def test_negative_traversal_kind_is_rejected_before_any_write(tmp_path, monkeypatch) -> None:
    """复现项 3：kind 路径穿越必须在写盘前被白名单拦下，不能落任何文件。"""
    root = tmp_path / "artifacts"
    monkeypatch.setattr(settings, "artifact_dir", str(root))
    session = _active_session()

    result = _store(session, kind="../../../escaped.txt")

    assert result["ok"] is False and result["code"] == 4400
    assert not root.exists(), "校验失败时连工件目录都不该创建"
    assert not (tmp_path / "escaped.txt").exists()
    assert not any("insert into control.artifacts" in sql for sql, _ in session.calls)


def test_negative_non_diff_kinds_are_rejected_on_upload(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "artifact_dir", str(tmp_path))
    for kind in ("prompt", "log", "delivery"):
        session = _active_session()
        assert _store(session, kind=kind)["code"] == 4400
    assert list(tmp_path.glob("*.diff")) == []


def test_negative_artifact_path_enforces_containment(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "artifact_dir", str(tmp_path / "artifacts"))
    with pytest.raises(ArtifactPathError):
        artifact_path(uuid4(), "../../../escaped.txt")
    with pytest.raises(ArtifactPathError):
        artifact_path("../../etc/passwd", "diff")
    assert artifact_path(uuid4(), "diff").parent == (tmp_path / "artifacts").resolve()


def test_negative_declared_size_cannot_bypass_limit(tmp_path, monkeypatch) -> None:
    """复现项 4：客户端少报 size_bytes 不能绕过上限，也不能写超大文件。"""
    monkeypatch.setattr(settings, "artifact_dir", str(tmp_path))
    monkeypatch.setattr(settings, "max_artifact_bytes", 10)
    content = "x" * 100
    digest = hashlib.sha256(content.encode()).hexdigest()

    lying = _store(_active_session(), content=content, size_bytes=1, sha256=digest)
    honest = _store(_active_session(), content=content,
                    size_bytes=len(content), sha256=digest)

    assert lying["code"] == 400 and "size_bytes" in lying["detail"]
    assert honest["code"] == 413
    assert list(tmp_path.glob("*.diff")) == [], "任何失败路径都不能落盘"


def test_negative_db_size_uses_actual_utf8_bytes(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "artifact_dir", str(tmp_path))
    content = "é" * 5  # 5 个字符、10 个字节
    session = _active_session()
    result = _store(session, content=content, size_bytes=10,
                    sha256=hashlib.sha256(content.encode()).hexdigest())
    assert result["ok"] is True and result["size_bytes"] == 10
    insert = next(params for sql, params in session.calls
                  if "insert into control.artifacts" in sql)
    assert insert["size"] == 10 and insert["sha"] == hashlib.sha256(
        content.encode()).hexdigest()


def test_negative_insert_failure_leaves_no_file(tmp_path, monkeypatch) -> None:
    """复现项 3 的精确回归：写盘必须在 INSERT 之后。"""
    monkeypatch.setattr(settings, "artifact_dir", str(tmp_path))
    session = _Session({
        "select team_id": (uuid4(),),
        "select ticket_id from control.assignments": (uuid4(),),
    }, fail_on_insert=True)

    with pytest.raises(RuntimeError, match="constraint"):
        _store(session)

    assert list(tmp_path.glob("*.diff")) == []
    assert session.rollbacks == 1

def test_store_is_idempotent_by_client_request_id(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "artifact_dir", str(tmp_path))
    team, existing_id = uuid4(), uuid4()
    session = _Session(
        {
            "select team_id": (team,),
            "select ticket_id": (uuid4(),),
            "client_request_id = :r": (existing_id, "a" * 64, 12),
        }
    )
    result = _store(session, client_request_id="req-1")
    assert result["ok"] is True
    assert result.get("duplicate") is True
    assert result["artifact_id"] == str(existing_id)
    assert not any("insert into control.artifacts" in sql for sql, _ in session.calls)