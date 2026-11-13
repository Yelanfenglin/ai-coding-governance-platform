"""A0b canonical 工作区身份锁。"""

from __future__ import annotations

import shutil
from pathlib import Path
from uuid import uuid4

import pytest

from app.daemon.workspace_guard import (
    WorkspaceGuard,
    WorkspaceIdentityError,
    canonical_workspace,
    identity_hash,
)


def test_identity_hash_is_stable_and_device_scoped(tmp_path: Path) -> None:
    canonical = canonical_workspace(tmp_path)
    digest = identity_hash(canonical, "device-1")
    assert digest == identity_hash(canonical, "device-1")
    assert digest != identity_hash(canonical, "device-2")
    assert len(digest) == 64


def test_canonical_workspace_rejects_missing_path_and_plain_file(tmp_path: Path) -> None:
    with pytest.raises(WorkspaceIdentityError):
        canonical_workspace(tmp_path / "missing")
    plain = tmp_path / "file.txt"
    plain.write_text("x", encoding="utf-8")
    with pytest.raises(WorkspaceIdentityError):
        canonical_workspace(plain)


def test_guard_matches_only_exact_identity(tmp_path: Path) -> None:
    guard = WorkspaceGuard(tmp_path, "device-1")
    assert guard.matches(guard.identity)
    assert guard.matches(guard.identity.upper()) is False
    assert guard.matches("hash-d6e") is False
    assert guard.matches(None) is False
    assert guard.verify_unchanged() is True


def test_guard_detects_replaced_workspace(tmp_path: Path) -> None:
    guard = WorkspaceGuard(tmp_path, "device-1")
    other = tmp_path.parent / f"a0b-other-{uuid4().hex}"
    other.mkdir()
    try:
        guard.canonical = other  # 模拟 symlink 掉包 / 目录被换
        assert guard.verify_unchanged() is False
    finally:
        shutil.rmtree(other, ignore_errors=True)


def test_guard_detects_deleted_workspace(tmp_path: Path) -> None:
    nested = tmp_path / "ws"
    nested.mkdir()
    guard = WorkspaceGuard(nested, "device-1")
    shutil.rmtree(nested)
    assert guard.verify_unchanged() is False


def test_symlink_switch_is_detected_without_host_symlink_support(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows 无法建 symlink 时，仍验证复查读取的是入口路径而非 canonical 自身。"""
    from app.daemon import workspace_guard as module

    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    guard = WorkspaceGuard(first, "device-1")
    real = module.canonical_workspace

    def fake_canonical(path: Path) -> Path:
        return second.resolve() if Path(path) == guard.entry else real(path)

    monkeypatch.setattr(module, "canonical_workspace", fake_canonical)
    assert guard.verify_unchanged() is False


def test_real_symlink_switch_is_detected(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(first, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("host does not allow creating symlinks")
    guard = WorkspaceGuard(link, "device-1")
    assert guard.canonical == first.resolve()
    link.unlink()
    link.symlink_to(second, target_is_directory=True)
    assert guard.verify_unchanged() is False
