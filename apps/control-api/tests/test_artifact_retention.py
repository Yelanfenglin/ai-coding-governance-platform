"""工件保留期：到期清理、路径校验与孤儿文件清理。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

from app.artifact_retention import purge_expired_artifacts, purge_orphan_files
from app.artifact_store import artifact_path
from app.settings import settings


class _Result:
    def __init__(self, rows: list[tuple] | None = None) -> None:
        self._rows = rows or []

    def all(self) -> list[tuple]:
        return self._rows

    def first(self) -> tuple | None:
        return self._rows[0] if self._rows else None


class _Session:
    def __init__(self, rows: dict[str, list[tuple]] | None = None) -> None:
        self.rows = rows or {}
        self.calls: list[tuple[str, object]] = []

    async def execute(self, statement: object, params: object = None) -> _Result:
        sql = str(statement)
        self.calls.append((sql, params))
        for key, value in self.rows.items():
            if key in sql:
                return _Result(value)
        return _Result()

    async def commit(self) -> None:
        self.calls.append(("commit", None))


def _active_row(tmp_path, monkeypatch, *, kind: str = "diff", storage_ref: str | None = None):
    monkeypatch.setattr(settings, "artifact_dir", str(tmp_path))
    artifact_id = uuid4()
    path = artifact_path(artifact_id, kind) if kind == "diff" else None
    ref = storage_ref
    if ref is None and path is not None:
        ref = f"file://{path.as_posix()}"
    return artifact_id, path, ref


def test_expired_artifact_removes_file_and_marks_purged(tmp_path, monkeypatch) -> None:
    artifact_id, path, ref = _active_row(tmp_path, monkeypatch)
    assert path is not None
    path.write_bytes(b"+line\n")
    session = _Session({"retention_until <= :now": [(artifact_id, "diff", ref)]})

    stats = asyncio.run(purge_expired_artifacts(session, now=datetime.now(UTC)))

    assert stats == {"scanned": 1, "purged": 1, "failed": 0}
    assert not path.exists()
    assert any("set state = 'purged'" in sql for sql, _ in session.calls)


def test_storage_ref_mismatch_never_deletes_unexpected_file(tmp_path, monkeypatch) -> None:
    artifact_id, _, _ = _active_row(tmp_path, monkeypatch, storage_ref="s3://bucket/other")
    # 服务端按 id/kind 推导出的路径确实存在，但 storage_ref 与它不一致。
    derived = artifact_path(artifact_id, "diff")
    derived.write_bytes(b"must survive\n")
    session = _Session({"retention_until <= :now": [
        (artifact_id, "diff", "s3://bucket/other")]})

    stats = asyncio.run(purge_expired_artifacts(session, now=datetime.now(UTC)))

    assert stats["purged"] == 1
    assert derived.exists(), "storage_ref 被篡改时必须拒绝删除任何文件"


def test_illegal_kind_never_deletes_escaped_file(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "artifact_dir", str(tmp_path))
    escaped = tmp_path.parent / "escaped.txt"
    escaped.write_bytes(b"untouched\n")
    session = _Session({"retention_until <= :now": [
        (uuid4(), "../../../escaped.txt", "file:///tmp/escaped.txt")]})
    try:
        stats = asyncio.run(purge_expired_artifacts(session, now=datetime.now(UTC)))
        assert stats["purged"] == 1
        assert escaped.exists(), "非法 kind 必须走 containment 失败分支，不能删越界文件"
    finally:
        escaped.unlink(missing_ok=True)


def test_orphan_cleanup_removes_only_files_without_db_row(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "artifact_dir", str(tmp_path))
    known = uuid4()
    orphan_diff = uuid4()
    orphan_log = uuid4()
    (tmp_path / f"{known}.diff").write_bytes(b"keep\n")
    (tmp_path / f"{orphan_diff}.diff").write_bytes(b"drop\n")
    (tmp_path / f"{orphan_log}.log").write_bytes(b"drop\n")
    session = _Session({"select id::text": [(str(known),)]})

    stats = asyncio.run(purge_orphan_files(session, age_seconds=0, now=datetime.now(UTC)))

    assert stats == {"scanned": 2, "removed": 2, "failed": 0}
    assert (tmp_path / f"{known}.diff").exists()
    assert not (tmp_path / f"{orphan_diff}.diff").exists()
    assert not (tmp_path / f"{orphan_log}.log").exists()


def test_orphan_cleanup_respects_age_threshold(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "artifact_dir", str(tmp_path))
    orphan = tmp_path / f"{uuid4()}.diff"
    orphan.write_bytes(b"fresh\n")
    session = _Session({"select id::text": []})

    stats = asyncio.run(purge_orphan_files(session, age_seconds=3600, now=datetime.now(UTC)))

    assert stats["removed"] == 0
    assert orphan.exists(), "age 阈值必须防住正在上传的文件被误删"


def test_orphan_cleanup_removes_stale_tmp_files(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "artifact_dir", str(tmp_path))
    stale = tmp_path / f"{uuid4()}.diff.tmp"
    stale.write_bytes(b"half-written\n")
    session = _Session({"select id::text": []})

    stats = asyncio.run(purge_orphan_files(session, age_seconds=0, now=datetime.now(UTC)))

    assert stats["removed"] == 1 and not stale.exists()


def test_second_run_is_idempotent(tmp_path, monkeypatch) -> None:
    artifact_id, path, ref = _active_row(tmp_path, monkeypatch)
    assert path is not None
    path.write_bytes(b"+line\n")
    first = _Session({"retention_until <= :now": [(artifact_id, "diff", ref)]})
    second = _Session({"retention_until <= :now": []})
    now = datetime.now(UTC)

    asyncio.run(purge_expired_artifacts(first, now=now))
    stats = asyncio.run(purge_expired_artifacts(second, now=now))

    assert stats == {"scanned": 0, "purged": 0, "failed": 0}
