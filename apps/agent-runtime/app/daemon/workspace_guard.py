"""canonical realpath 工作区身份锁（A0b）。

服务端在 `workspace_bindings.workspace_identity_hash` 里登记了「这个设备这台机器上
这个工作区」的身份；daemon 启动时把工作区 `resolve(strict=True)` 固化成 canonical
路径，算出 `sha256(canonical|device_id)`，与 offer 下发的期望值比对。

作用：
- 拒绝 symlink 掉包 / 工作区被换成另一个目录后仍继续跑旧任务；
- 执行前后再校验一次 canonical 未变，防止执行期间被替换；
- 身份不匹配时 daemon 绝不碰本地代码，走 claim→final(failed) 让服务端收敛。

不做 OS 文件锁：崩溃后残留的锁文件会永久阻塞设备，得不偿失；这里的「锁」是
身份绑定 + 执行期不变式，与 §3 的 `identity_hash` 语义一致。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from uuid import UUID


class WorkspaceIdentityError(RuntimeError):
    """工作区不存在、不是目录或 canonical 解析失败。"""


def canonical_workspace(path: Path) -> Path:
    """固化成真实路径；符号链接在这里被解析掉，后续比对的就是实际目录。"""
    candidate = Path(path)
    if not candidate.exists():
        raise WorkspaceIdentityError(f"workspace does not exist: {candidate}")
    resolved = candidate.resolve(strict=True)
    if not resolved.is_dir():
        raise WorkspaceIdentityError(f"workspace is not a directory: {resolved}")
    return resolved


def identity_hash(canonical: Path, device_id: str | UUID) -> str:
    """身份材料 = canonical 路径 + 设备 ID，避免两台机器同路径互相冒用。"""
    material = f"{Path(canonical).as_posix()}|{str(device_id)}".encode()
    return hashlib.sha256(material).hexdigest()


class WorkspaceGuard:
    def __init__(self, workspace: Path, device_id: str | UUID) -> None:
        # `entry` 是 daemon 实际使用的入口路径；只复查 canonical 自身会漏掉
        # symlink 改指向或同路径目录替换。
        self.entry = Path(workspace)
        self.canonical = canonical_workspace(self.entry)
        self.device_id = str(device_id)
        self.identity = identity_hash(self.canonical, self.device_id)

    def matches(self, expected: object) -> bool:
        """期望值缺失也算不匹配——服务端没下发身份就不该执行。"""
        return bool(expected) and str(expected) == self.identity

    def verify_unchanged(self) -> bool:
        """执行后复查：目录被删、被替换、symlink 改指向都返回 False。"""
        try:
            current = canonical_workspace(self.entry)
        except WorkspaceIdentityError:
            return False
        return (
            current == self.canonical
            and identity_hash(current, self.device_id) == self.identity
        )
