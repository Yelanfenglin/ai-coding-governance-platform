"""本地 journal（D6）：先落盘、再 claim、再执行。

写入顺序是硬要求：offer 必须先 fsync 到本地，才允许向服务端 claim；
否则进程在 claim 后崩溃，服务端认为任务已被领取，本机却没有任何记录。

- 每个 assignment 一个 JSON，原子替换（临时文件 + fsync + os.replace）；
- POSIX 上额外 fsync 目录，保证 rename 本身持久；Windows 无此操作，跳过；
- **绝不写 Prompt 明文**，只记录 prompt_hash 与 assignment 元数据；
- outbox 按 `source_sequence` 命名，重连时按文件名排序重发，ack 后删除。
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ACTIVE_STATES = ("received", "claimed", "running")

#: offer 里允许落盘的字段（白名单，杜绝 prompt/ciphertext 被顺手写进去）。
RECORD_FIELDS = (
    "ticket_id", "project_id", "workspace_binding_id", "workspace_identity_hash",
    "lease_epoch", "attempt_no", "command_key", "prompt_hash", "expires_at",
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _fsync_dir(path: Path) -> None:
    if os.name != "posix":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    with open(tmp, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


class Journal:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.assignment_dir = self.root / "assignments"
        self.outbox_dir = self.root / "outbox"
        self.assignment_dir.mkdir(parents=True, exist_ok=True)
        self.outbox_dir.mkdir(parents=True, exist_ok=True)

    # -- offer 记录 -----------------------------------------------------
    def record_offer(self, offer: dict[str, Any]) -> bool:
        """幂等：已存在返回 False，调用方不得二次启动执行。"""
        assignment_id = str(offer["assignment_id"])
        path = self.assignment_dir / f"{assignment_id}.json"
        if path.exists():
            return False
        record: dict[str, Any] = {
            "assignment_id": assignment_id,
            "state": "received",
            "received_at": _now(),
        }
        for field in RECORD_FIELDS:
            if offer.get(field) is not None:
                record[field] = offer[field]
        _atomic_write(path, record)
        return True

    def mark(self, assignment_id: str, state: str, **extra: Any) -> dict[str, Any]:
        path = self.assignment_dir / f"{assignment_id}.json"
        record = self._read(path)
        if record is None:
            raise KeyError(f"assignment not in journal: {assignment_id}")
        record.update({"state": state, "updated_at": _now()})
        record.update(extra)
        _atomic_write(path, record)
        return record

    def load(self, assignment_id: str) -> dict[str, Any] | None:
        return self._read(self.assignment_dir / f"{assignment_id}.json")

    def pending(self) -> list[dict[str, Any]]:
        records = [self._read(p) for p in sorted(self.assignment_dir.glob("*.json"))]
        return [r for r in records if r is not None and r.get("state") in ACTIVE_STATES]

    # -- outbox ---------------------------------------------------------
    def enqueue_event(self, assignment_id: str, event: dict[str, Any]) -> Path:
        # 线上帧用 sequence，journal 内部按 source_sequence 命名，两者都接受。
        raw = event.get("source_sequence", event.get("sequence"))
        if raw is None:
            raise KeyError("event requires source_sequence or sequence")
        sequence = int(raw)
        path = self.outbox_dir / assignment_id / f"{sequence:08d}.json"
        _atomic_write(path, event)
        return path

    def pending_events(self, assignment_id: str) -> list[dict[str, Any]]:
        folder = self.outbox_dir / assignment_id
        if not folder.exists():
            return []
        events = [self._read(p) for p in sorted(folder.glob("*.json"))]
        return [e for e in events if e is not None]

    def ack_event(self, assignment_id: str, source_sequence: int) -> None:
        path = self.outbox_dir / assignment_id / f"{int(source_sequence):08d}.json"
        path.unlink(missing_ok=True)

    @staticmethod
    def _read(path: Path) -> dict[str, Any] | None:
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))
