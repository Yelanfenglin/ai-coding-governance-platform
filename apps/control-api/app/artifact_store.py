"""工件落盘与元数据（Diff 工件）。

- 内容写本地持久卷（A0a 路线），DB 只存 storage_ref / sha256 / size；
- 写盘用临时文件 + fsync + os.replace，避免半截文件被下载；
- 上传走 WSS（连接已 PoP 认证），因此只校验 assignment 归属与活跃状态，
  不需要再为 daemon 造一套 HTTP 凭据。

安全边界（D6 Diff 工件安全复验后加固）：
- kind 服务端白名单 + UUID 规范化 + resolve()/relative_to() containment，
  任何越界都在写盘之前抛错；
- 大小与 sha256 一律以 `content.encode('utf-8')` 的实际字节为准，
  客户端声明值只做一致性核对，不作为任何判断依据；
- **先 INSERT 再写盘**：DB 约束失败时不会留下越界/孤儿文件；
  写盘或 commit 失败则 rollback 并尽力删除已写文件。
"""

from __future__ import annotations

import contextlib
import hashlib
import os
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .dispatch_service import bind_team, team_for_device
from .settings import settings

#: 设备上传通道只接受 diff。DB CHECK 允许的其余 kind 供 HTTP staging 使用，
#: 但不能由 WSS 上传路径写入。
UPLOAD_KINDS = frozenset({"diff"})
#: 与 DDL `artifacts.kind` CHECK 保持一致，供列举/下载路径校验。
KNOWN_KINDS = frozenset({"prompt", "diff", "log", "delivery"})
CONTENT_CLASSES = frozenset({"internal", "sensitive", "secret"})


class ArtifactPathError(ValueError):
    """kind / id 试图逃出工件目录，或不是合法工件类型。"""


def artifact_root() -> Path:
    return Path(settings.artifact_dir).resolve()


def artifact_path(artifact_id: UUID | str, kind: str) -> Path:
    """解析工件路径并强制 containment。

    `artifact_id` 先经 UUID 规范化（挡掉 `../` 之类注入），`kind` 走白名单，
    最后 `resolve()` 后必须仍在 `artifact_root()` 内。任何一步失败都抛错，
    调用方不得在异常后继续写盘。
    """
    if kind not in KNOWN_KINDS:
        raise ArtifactPathError(f"unknown artifact kind: {kind!r}")
    try:
        uid = UUID(str(artifact_id))
    except (ValueError, AttributeError, TypeError) as exc:
        raise ArtifactPathError(f"invalid artifact id: {artifact_id!r}") from exc
    root = artifact_root()
    candidate = (root / f"{uid}.{kind}").resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ArtifactPathError("artifact path escapes artifact_dir") from exc
    return candidate


def _atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    if os.name == "posix":
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


async def store_artifact(
    session: AsyncSession,
    *,
    device_id: UUID | str,
    assignment_id: UUID | str,
    lease_epoch: int,
    kind: str,
    content_class: str,
    content: str,
    sha256: str,
    size_bytes: int,
    client_request_id: str | None = None,
) -> dict[str, object]:
    """校验后落盘并登记 artifact；只接受当前活跃 attempt 的 diff 上传。"""
    if kind not in UPLOAD_KINDS:
        return {"ok": False, "code": 4400, "detail": "unsupported artifact kind for upload"}
    if content_class not in CONTENT_CLASSES:
        return {"ok": False, "code": 4400, "detail": "unsupported content_class"}

    # 一律以实际字节为准；声明值只用来核对，不参与上限判断。
    payload = content.encode("utf-8")
    actual_size = len(payload)
    if int(size_bytes) != actual_size:
        return {"ok": False, "code": 400, "detail": "size_bytes does not match content"}
    if actual_size > settings.max_artifact_bytes:
        return {"ok": False, "code": 413, "detail": "artifact too large"}
    if sha256 != hashlib.sha256(payload).hexdigest():
        return {"ok": False, "code": 400, "detail": "sha256 mismatch"}

    team_id = await team_for_device(session, device_id)
    if team_id is None:
        return {"ok": False, "code": 4403, "detail": "device has no active team grant"}
    await bind_team(session, team_id)

    row = (
        await session.execute(
            text(
                "select ticket_id from control.assignments "
                "where id = :a and team_id = :t and device_id = :d and lease_epoch = :e "
                "  and state in ('CLAIMED', 'RUNNING')"
            ),
            {"a": str(assignment_id), "t": str(team_id), "d": str(device_id),
             "e": int(lease_epoch)},
        )
    ).first()
    if row is None:
        return {"ok": False, "code": 409,
                "detail": "stale lease epoch or assignment is not active"}
    ticket_id = row[0]

    # 请求级幂等：ack 丢失后 daemon 用同一个 client_request_id 重试，直接复用已有工件。
    if client_request_id:
        existing = (
            await session.execute(
                text(
                    "select id, sha256, size_bytes from control.artifacts "
                    "where team_id = :t and client_request_id = :r"
                ),
                {"t": str(team_id), "r": client_request_id},
            )
        ).first()
        if existing is not None:
            return {"ok": True, "artifact_id": str(existing[0]), "sha256": existing[1],
                    "size_bytes": existing[2], "duplicate": True}

    artifact_id = uuid4()
    # containment 校验在写盘之前；不合法就一行都不会落盘。
    path = artifact_path(artifact_id, kind)
    storage_ref = f"file://{path.as_posix()}"
    try:
        # 先登记再落盘：DB 侧任何约束失败都不会产生文件。
        inserted = (
            await session.execute(
                text(
                    "insert into control.artifacts "
                    "(id, team_id, ticket_id, kind, content_class, storage_ref, sha256, size_bytes, "
                    " state, retention_until, client_request_id) "
                    "values (:id, :t, :ticket, :kind, :class, :ref, :sha, :size, 'active', "
                    "        now() + make_interval(days => :retain_days), :req) "
                    "on conflict (team_id, client_request_id) "
                    "  where client_request_id is not null do nothing "
                    "returning id"
                ),
                {
                    "id": str(artifact_id), "t": str(team_id), "ticket": str(ticket_id),
                    "kind": kind, "class": content_class, "ref": storage_ref,
                    "sha": sha256, "size": actual_size,
                    "retain_days": settings.artifact_retention_days,
                    "req": client_request_id,
                },
            )
        ).first()
        if inserted is None and client_request_id:
            # 并发竞争：对方已插入，本次不写文件，返回已有工件。
            existing = (
                await session.execute(
                    text(
                        "select id, sha256, size_bytes from control.artifacts "
                        "where team_id = :t and client_request_id = :r"
                    ),
                    {"t": str(team_id), "r": client_request_id},
                )
            ).first()
            await session.rollback()
            if existing is not None:
                return {"ok": True, "artifact_id": str(existing[0]), "sha256": existing[1],
                        "size_bytes": existing[2], "duplicate": True}
            return {"ok": False, "code": 409, "detail": "artifact request race"}
        _atomic_write(path, payload)
        await session.commit()
    except Exception:
        await session.rollback()
        # 写盘成功但 commit 失败时会留下文件，尽力清掉；DB 已回滚，文件无主。
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
        raise

    return {"ok": True, "artifact_id": str(artifact_id), "sha256": sha256,
            "size_bytes": actual_size}
