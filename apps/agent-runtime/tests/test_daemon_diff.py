from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from app.daemon import diff as diff_module
from app.daemon.diff import Snapshot, collect_diff, snapshot


def test_snapshot_only_collects_text_files(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("print(1)\n", encoding="utf-8")
    (tmp_path / "blob.bin").write_bytes(b"\x00\x01\x02")
    snap = snapshot(tmp_path)
    assert "a.py" in snap
    assert "blob.bin" not in snap


def test_snapshot_skips_ignored_dirs(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "m.py").write_text("x\n", encoding="utf-8")
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "m.py").write_text("junk\n", encoding="utf-8")
    snap = snapshot(tmp_path)
    assert list(snap) == ["pkg/m.py"]


def test_collect_diff_covers_add_modify_delete(tmp_path: Path) -> None:
    (tmp_path / "keep.py").write_text("one\n", encoding="utf-8")
    (tmp_path / "gone.py").write_text("bye\n", encoding="utf-8")
    before = snapshot(tmp_path)

    (tmp_path / "keep.py").write_text("one\ntwo\n", encoding="utf-8")
    (tmp_path / "gone.py").unlink()
    (tmp_path / "new.py").write_text("fresh\n", encoding="utf-8")
    after = snapshot(tmp_path)

    diff = collect_diff(before, after)
    assert "--- a/keep.py" in diff and "+two" in diff
    assert "b/gone.py" in diff and "-bye" in diff
    assert "b/new.py" in diff and "+fresh" in diff


def test_no_change_produces_empty_diff(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("same\n", encoding="utf-8")
    snap = snapshot(tmp_path)
    assert collect_diff(snap, snap) == ""


def test_diff_is_truncated_with_explicit_marker() -> None:
    diff = collect_diff({}, {"big.py": b"line\n" * 1000}, limit_bytes=100)
    assert "[diff truncated at 100 bytes]" in diff


# -- 安全复验负测 ---------------------------------------------------------

def test_negative_missing_trailing_newline_yields_valid_patch() -> None:
    """复现项 6：无尾换行不能产生 `-old+new` 粘连的畸形 patch。"""
    out = collect_diff({"a.txt": b"old"}, {"a.txt": b"new"})
    assert "-old\n" in out and "+new\n" in out
    assert "-old+new" not in out
    assert "missing trailing newline normalized" in out


def test_negative_invalid_utf8_is_marked_not_silently_dropped() -> None:
    """复现项 7：两种非法字节不能因为 decode('replace') 相同而生成空 Diff。"""
    out = collect_diff({"a.txt": b"\xff\xfe"}, {"a.txt": b"\xfe\xff"})
    assert out.strip() != ""
    assert "# [binary]" in out and "invalid UTF-8" in out
    assert hashlib.sha256(b"\xff\xfe").hexdigest()[:16] in out
    assert hashlib.sha256(b"\xfe\xff").hexdigest()[:16] in out
    assert out.isascii(), "输出必须是可安全 UTF-8 编码的纯文本"


def test_negative_truncation_total_length_never_exceeds_limit() -> None:
    """复现项 8：limit_bytes=100 不能返回 131 字节（截断头 + 标记后缀）。"""
    out = collect_diff({}, {"big.py": b"line\n" * 1000}, limit_bytes=100)
    assert "[diff truncated at 100 bytes]" in out
    assert len(out.encode("utf-8")) <= 100
    tiny = collect_diff({}, {"big.py": b"line\n" * 1000}, limit_bytes=10)
    assert len(tiny.encode("utf-8")) <= 10


def test_negative_file_size_limit_is_marked_and_not_false_deletion(tmp_path, monkeypatch) -> None:
    """复现项 9：超限要显式标记，且不能把「没采到」误报成「文件被删除」。"""
    monkeypatch.setattr(diff_module, "MAX_FILE_BYTES", 5)
    (tmp_path / "big.py").write_text("x" * 100, encoding="utf-8")
    (tmp_path / "ok.py").write_text("y\n", encoding="utf-8")
    snap = snapshot(tmp_path)
    assert "ok.py" in snap and "big.py" not in snap
    assert any("file exceeds" in note for note in snap.notes)
    assert "big.py" in snap.omitted

    out = collect_diff({"big.py": b"x" * 100, "ok.py": b"y\n"}, snap)
    assert "omitted from after snapshot" in out
    assert "-x" not in out, "采样遗漏不能被渲染成删除行"


def test_negative_max_files_limit_is_explicitly_marked(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(diff_module, "MAX_FILES", 1)
    for index in range(3):
        (tmp_path / f"f{index}.py").write_text("x\n", encoding="utf-8")
    snap = snapshot(tmp_path)
    assert len(snap) == 1
    assert any("snapshot file limit reached" in note for note in snap.notes)
    assert len(snap.omitted) == 2


def test_negative_symlink_is_never_read(tmp_path, monkeypatch) -> None:
    """复现项 10：符号链接不跟随，workspace 外内容不得进入快照。"""
    (tmp_path / "leak.py").write_text("SECRET\n", encoding="utf-8")
    # 不依赖宿主机是否允许创建 symlink：直接让该文件在快照里表现为链接。
    monkeypatch.setattr(Path, "is_symlink", lambda self: self.name == "leak.py")
    snap = snapshot(tmp_path)
    assert "leak.py" not in snap
    assert "leak.py" in snap.omitted
    assert any("symlink skipped" in note for note in snap.notes)
    assert "SECRET" not in collect_diff({}, snap)


def test_negative_real_symlink_outside_workspace(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"d6-secret-{hash(tmp_path)}.py"
    outside.write_text("SECRET\n", encoding="utf-8")
    link = tmp_path / "leak.py"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        outside.unlink(missing_ok=True)
        pytest.skip("host does not allow creating symlinks")
    try:
        snap = snapshot(tmp_path)
        assert "leak.py" not in snap
        assert "SECRET" not in collect_diff({}, snap)
    finally:
        link.unlink(missing_ok=True)
        outside.unlink(missing_ok=True)


def test_negative_omitted_path_is_not_reported_as_addition() -> None:
    before = Snapshot({}, omitted={"new.py"})
    after = Snapshot({"new.py": b"fresh\n"})
    out = collect_diff(before, after)
    assert "omitted from before snapshot" in out
    assert "+fresh" not in out

def test_empty_file_addition_emits_explicit_patch() -> None:
    text = collect_diff({}, {"pkg/__init__.py": b""})
    assert text
    assert "pkg/__init__.py" in text
    assert "empty file added" in text


def test_empty_file_deletion_emits_explicit_patch() -> None:
    text = collect_diff({"pkg/__init__.py": b""}, {})
    assert text
    assert "pkg/__init__.py" in text
    assert "empty file deleted" in text

def test_snapshot_excludes_env_and_secret_files(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("print(1)\n", encoding="utf-8")
    (tmp_path / ".env").write_text("API_KEY=old-secret\n", encoding="utf-8")
    (tmp_path / ".env.production").write_text("API_KEY=prod\n", encoding="utf-8")
    (tmp_path / "server.pem").write_text("-----BEGIN PRIVATE KEY-----\n", encoding="utf-8")
    (tmp_path / "debug.log").write_text("noise\n", encoding="utf-8")
    snap = snapshot(tmp_path)
    # 只保留普通源码；凭据/密钥/日志都不进 Diff。
    assert list(snap) == ["app.py"]
    assert "app.py" in snap
    assert any("sensitive" in note for note in snap.notes)


def test_snapshot_respects_gitignore(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_text("dist/\n*.secret\nscratch.py\n", encoding="utf-8")
    (tmp_path / "main.py").write_text("print(1)\n", encoding="utf-8")
    (tmp_path / "scratch.py").write_text("temp\n", encoding="utf-8")
    (tmp_path / "token.secret").write_text("x\n", encoding="utf-8")
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "bundle.js").write_text("built\n", encoding="utf-8")
    snap = snapshot(tmp_path)
    assert "main.py" in snap
    assert "scratch.py" not in snap
    assert "token.secret" not in snap
    assert "dist/bundle.js" not in snap


def test_snapshot_respects_nested_gitignore(tmp_path: Path) -> None:
    """P1 补：嵌套 `service/.gitignore` 的规则也要生效。"""
    (tmp_path / "app.py").write_text("print(1)\n", encoding="utf-8")
    service = tmp_path / "service"
    service.mkdir()
    (service / ".gitignore").write_text("credentials.json\n", encoding="utf-8")
    (service / "credentials.json").write_text('{"token": "old"}\n', encoding="utf-8")
    (service / "main.py").write_text("print(2)\n", encoding="utf-8")
    snap = snapshot(tmp_path)
    assert "app.py" in snap
    assert "service/main.py" in snap
    assert "service/credentials.json" not in snap


def test_snapshot_respects_double_star_zero_directories(tmp_path: Path) -> None:
    """P2 补：`**/glob` 必须匹配当前目录（零层）文件。"""
    service = tmp_path / "service"
    service.mkdir()
    (service / ".gitignore").write_text("**/glob-local.json\n", encoding="utf-8")
    (service / "glob-local.json").write_text('{"token": "old"}\n', encoding="utf-8")
    (service / "keep.py").write_text("x\n", encoding="utf-8")
    snap = snapshot(tmp_path)
    assert "service/keep.py" in snap
    assert "service/glob-local.json" not in snap


@pytest.mark.parametrize("ignore_dir", ["", "service"])
def test_snapshot_excludes_descendants_of_ignored_directory_glob(
    tmp_path: Path, ignore_dir: str
) -> None:
    workspace = tmp_path / ignore_dir
    workspace.mkdir(exist_ok=True)
    (workspace / ".gitignore").write_text("private/*/\n", encoding="utf-8")
    ignored = workspace / "private" / "dev" / "nested"
    ignored.mkdir(parents=True)
    config = ignored.parent / "local-config.json"
    nested = ignored / "options.json"
    keep = workspace / "private" / "keep.json"
    config.write_text('{"token":"fake_old"}\n', encoding="utf-8")
    nested.write_text('{"token":"fake_nested_old"}\n', encoding="utf-8")
    keep.write_text('{"value":"old"}\n', encoding="utf-8")
    before = snapshot(tmp_path)

    config.write_text('{"token":"fake_new"}\n', encoding="utf-8")
    nested.write_text('{"token":"fake_nested_new"}\n', encoding="utf-8")
    keep.write_text('{"value":"new"}\n', encoding="utf-8")
    after = snapshot(tmp_path)

    for path in (config, nested):
        relative = path.relative_to(tmp_path).as_posix()
        assert relative not in before
        assert relative not in after
    keep_relative = keep.relative_to(tmp_path).as_posix()
    assert keep_relative in before and keep_relative in after
    diff = collect_diff(before, after)
    assert "fake_" not in diff
    assert f"b/{keep_relative}" in diff
    assert '+{"value":"new"}' in diff
