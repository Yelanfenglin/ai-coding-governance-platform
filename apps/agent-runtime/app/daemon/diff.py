"""workspace diff 采集（D6 Diff 工件）。

执行前后各做一次文本快照，用 unified diff 描述变化。安全/正确性约束：

- 快照不跟随符号链接，`resolve()` 后必须在 workspace 内，否则跳过并标记；
- 文件数 / 单文件大小超限、读取失败都**显式标记**，且把被跳过的路径记入
  `omitted`，避免 diff 把「没采到」误报成「文件被删除」；
- 非法 UTF-8 / 二进制不塞进 UTF-8 文本，改为输出带 sha256 的标记块
  （不同非法字节会有不同 sha，不会生成空 diff）；
- 缺尾换行的文件补换行，避免 `-old+new` 粘在同一行产生畸形 patch；
- 截断后的**总长**不超过 limit_bytes（含标记后缀）。
"""

from __future__ import annotations

import difflib
import hashlib
import re
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path

MAX_DIFF_BYTES = 1_000_000
MAX_FILES = 2_000
MAX_FILE_BYTES = 200_000

#: 常见文本后缀；其余当作二进制跳过（宁可少报，不把乱码塞进工件）。
TEXT_SUFFIXES = {
    ".py", ".pyi", ".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".cfg", ".ini",
    ".js", ".ts", ".tsx", ".jsx", ".css", ".html", ".sql", ".sh", ".ps1", ".c", ".h",
    ".cpp", ".hpp", ".java", ".go", ".rs", ".rb", ".php", ".env", ".gitignore",
}

SKIP_DIRS = {
    ".git", "__pycache__", ".venv", "node_modules", ".pytest_cache", ".ruff_cache",
    # 运行时/构建产物：不属于可交付代码，且可能夹带凭据或大体积数据。
    "logs", ".cache", ".mypy_cache", "htmlcov", "coverage",
}

#: 凭据/密钥类文件默认绝不进入 Diff（宁可漏报，不上传密钥）。
SENSITIVE_NAMES = {
    ".npmrc", ".pypirc", ".netrc", ".git-credentials", "credentials",
    "credentials.json", "secrets.json", "secrets.yaml", "secrets.yml",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
}
SENSITIVE_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".crt", ".der", ".keystore", ".jks"}


def _is_sensitive(name: str) -> bool:
    low = name.lower()
    if low == ".env" or low.startswith(".env."):
        return True
    if low in SENSITIVE_NAMES:
        return True
    if any(low.startswith(prefix) for prefix in ("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519")):
        return True
    if Path(low).suffix in SENSITIVE_SUFFIXES:
        return True
    return low.endswith(".log")


def _parse_gitignore(path: Path) -> list[str]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return [
        line.strip()
        for line in lines
        if line.strip() and not line.strip().startswith(("#", "!"))
    ]


def _load_gitignores(base: Path) -> list[tuple[str, list[str]]]:
    """收集 workspace 内**所有层级**的 `.gitignore`，返回 (目录相对路径, 模式)。

    只读根目录会漏掉 `service/.gitignore` 这类嵌套规则；Git 的语义是每层
    `.gitignore` 相对自身目录生效，这里按同样方式分层匹配。
    """
    entries: list[tuple[str, list[str]]] = []
    for path in base.rglob(".gitignore"):
        try:
            rel_dir = path.parent.relative_to(base)
        except ValueError:
            continue
        if any(part in SKIP_DIRS for part in rel_dir.parts):
            continue
        patterns = _parse_gitignore(path)
        if patterns:
            entries.append(("" if not rel_dir.parts else rel_dir.as_posix(), patterns))
    return entries


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """gitignore 风格 glob -> 正则；`**/` 表示零层或多层目录（Git 语义）。"""
    i, n = 0, len(pattern)
    out: list[str] = ["^"]
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                i += 2
                if i < n and pattern[i] == "/":
                    out.append("(?:.*/)?")  # **/ 可匹配 0 层目录
                    i += 1
                else:
                    out.append(".*")
            else:
                out.append("[^/]*")
                i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def _match_patterns(rel_parts: tuple[str, ...], rel: str, patterns: list[str]) -> bool:
    import fnmatch

    for pattern in patterns:
        directory_only = pattern.endswith("/")
        candidate = pattern[:-1] if directory_only else pattern
        if not candidate:
            continue
        anchored = candidate.startswith("/") or "/" in candidate
        candidate = candidate.lstrip("/")
        if anchored:
            matcher = _glob_to_regex(candidate)
            # 父目录命中时，其后代也忽略；末尾 / 的规则只匹配目录。
            paths = ["/".join(rel_parts[:end]) for end in range(1, len(rel_parts))]
            if not directory_only:
                paths.append(rel)
            if any(matcher.match(path) for path in paths):
                return True
        elif any(
            fnmatch.fnmatch(part, candidate)
            for part in (rel_parts[:-1] if directory_only else rel_parts)
        ):
            return True
    return False


def _gitignore_match(
    rel_parts: tuple[str, ...], rel: str, entries: list[tuple[str, list[str]]]
) -> bool:
    for base_dir, patterns in entries:
        if base_dir:
            prefix = base_dir + "/"
            if not rel.startswith(prefix):
                continue
            sub = rel[len(prefix):]
        else:
            sub = rel
        if not sub:
            continue
        if _match_patterns(tuple(sub.split("/")), sub, patterns):
            return True
    return False


class Snapshot(Mapping[str, bytes]):
    """`relpath -> 内容`，附带采集告警与被省略路径。

    实现 Mapping 是为了让 collect_diff 与调用方仍可像 dict 一样使用它。
    """

    def __init__(
        self,
        files: dict[str, bytes] | None = None,
        *,
        notes: list[str] | None = None,
        omitted: set[str] | None = None,
    ) -> None:
        self._files = files or {}
        self.notes = list(notes or [])
        self.omitted = set(omitted or [])

    def __getitem__(self, key: str) -> bytes:
        return self._files[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._files)

    def __len__(self) -> int:
        return len(self._files)


def snapshot(
    root: Path, *, exclude: Path | Iterable[Path] | None = None
) -> Snapshot:
    """采集 workspace 文本快照。

    `exclude` 用于排除 daemon 自己的 assignment/outbox/control/state 目录；
    可以传单路径或路径集合。不能用 journal root 本身，否则 workspace 与
    journal 同目录时会把整个工作区都排除掉。
    """
    base = Path(root).resolve()
    if not base.exists():
        return Snapshot()
    if exclude is None:
        skips: list[Path] = []
    elif isinstance(exclude, Path):
        skips = [exclude.resolve()]
    else:
        skips = [Path(item).resolve() for item in exclude]
    files: dict[str, bytes] = {}
    notes: list[str] = []
    omitted: set[str] = set()
    count = 0
    ignore_patterns = _load_gitignores(base)
    for path in sorted(base.rglob("*")):
        rel = path.relative_to(base).as_posix()
        rel_parts = path.relative_to(base).parts
        if any(part in SKIP_DIRS for part in rel_parts):
            continue
        # 凭据/密钥默认剔除：哪怕改动就在 .env，也不把新旧密钥送进 Diff。
        if _is_sensitive(path.name):
            notes.append(f"sensitive file skipped: {rel}")
            omitted.add(rel)
            continue
        # 遵循工作区忽略规则：被 .gitignore 排除的文件不属于可交付差异。
        if ignore_patterns and _gitignore_match(rel_parts, rel, ignore_patterns):
            notes.append(f"gitignored file skipped: {rel}")
            omitted.add(rel)
            continue
        if count >= MAX_FILES:
            # 不 break：继续记录被省略的路径，collect_diff 才不会误报删除。
            omitted.add(rel)
            continue
        if not path.is_file():
            continue
        if path.is_symlink():
            notes.append(f"symlink skipped (not followed): {rel}")
            omitted.add(rel)
            continue
        resolved = path.resolve()
        try:
            resolved.relative_to(base)
        except ValueError:
            notes.append(f"path outside workspace skipped: {rel}")
            omitted.add(rel)
            continue
        if any(resolved == skip or skip in resolved.parents for skip in skips):
            continue
        if path.suffix.lower() not in TEXT_SUFFIXES and path.name != ".gitignore":
            continue
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                notes.append(f"file exceeds {MAX_FILE_BYTES} bytes, skipped: {rel}")
                omitted.add(rel)
                continue
            files[rel] = path.read_bytes()
        except OSError:
            notes.append(f"file could not be read, skipped: {rel}")
            omitted.add(rel)
            continue
        count += 1
    if omitted and count >= MAX_FILES:
        notes.append(f"snapshot file limit reached ({MAX_FILES}); remaining files omitted")
    return Snapshot(files, notes=notes, omitted=omitted)


def _decode(raw: bytes) -> str | None:
    """合法 UTF-8 返回文本；否则返回 None（按二进制处理）。"""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _lines(raw: bytes, notes: list[str], path: str) -> list[str]:
    text = _decode(raw)
    if text is None:
        return []
    if text and not text.endswith("\n"):
        # 不补换行的话 unified_diff 会把最后一行与下一块拼成 `-old+new`。
        text += "\n"
        notes.append(f"missing trailing newline normalized: {path}")
    return text.splitlines(keepends=True)


def _fingerprint(raw: bytes | None) -> str:
    return "absent" if raw is None else hashlib.sha256(raw).hexdigest()[:16]


def collect_diff(
    before: Mapping[str, bytes], after: Mapping[str, bytes], *, limit_bytes: int = MAX_DIFF_BYTES
) -> str:
    """生成 unified diff；超限截断并追加显式标记，绝不静默丢内容。"""
    notes: list[str] = []
    for snap in (before, after):
        notes.extend(getattr(snap, "notes", []))
    notes = list(dict.fromkeys(notes))
    before_omitted: set[str] = getattr(before, "omitted", set())
    after_omitted: set[str] = getattr(after, "omitted", set())

    chunks: list[str] = []
    for path in sorted(before.keys() | after.keys()):
        old_raw = before.get(path)
        new_raw = after.get(path)
        if old_raw == new_raw:
            continue
        # 快照没采到 !== 文件被删除/新增。显式标记，不生成误导性 patch。
        if new_raw is None and path in after_omitted:
            notes.append(f"omitted from after snapshot, not treated as deletion: {path}")
            continue
        if old_raw is None and path in before_omitted:
            notes.append(f"omitted from before snapshot, not treated as addition: {path}")
            continue

        old_lines = _lines(old_raw or b"", notes, path)
        new_lines = _lines(new_raw or b"", notes, path)
        # 空文件新增/删除没有行可 diff；显式生成文件级 patch，避免变更消失。
        if old_raw is None and new_raw == b"":
            chunks.append(
                f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+[empty file added]\n"
            )
            continue
        if new_raw is None and old_raw == b"":
            chunks.append(
                f"--- a/{path}\n+++ /dev/null\n@@ -1 +0,0 @@\n-[empty file deleted]\n"
            )
            continue
        if _decode(old_raw or b"") is None or _decode(new_raw or b"") is None:
            # 非法 UTF-8 不内联到文本工件里；用 sha 标记，保证变化可见且内容安全。
            chunks.append(
                f"# [binary] {path}: invalid UTF-8, content not inlined; "
                f"sha256 {_fingerprint(old_raw)} -> {_fingerprint(new_raw)}\n"
            )
            continue
        chunks.extend(
            difflib.unified_diff(old_lines, new_lines, fromfile=f"a/{path}", tofile=f"b/{path}")
        )

    head = "".join(f"# [snapshot] {note}\n" for note in dict.fromkeys(notes))
    text = head + "".join(chunks)
    encoded = text.encode("utf-8")
    if len(encoded) <= limit_bytes:
        return text

    marker = f"\n[diff truncated at {limit_bytes} bytes]\n"
    budget = limit_bytes - len(marker.encode("utf-8"))
    if budget <= 0:
        return marker[:limit_bytes]
    # decode(errors="ignore") 只会减少字节数，因此总长一定 <= limit_bytes。
    return encoded[:budget].decode("utf-8", errors="ignore") + marker
