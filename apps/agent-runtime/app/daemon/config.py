"""daemon 配置（D6）。

私钥只在本机进程内存里；journal 与日志都不落私钥和 Prompt 明文。
"""

from __future__ import annotations

import base64
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

REQUIRED = (
    "AGENT_DAEMON_WS_URL",
    "AGENT_DAEMON_DEVICE_ID",
    "AGENT_DAEMON_JOURNAL_DIR",
)


class DaemonConfigError(RuntimeError):
    """配置缺失或私钥格式不对；启动即失败，不进入半可用状态。"""


@dataclass(frozen=True)
class DaemonConfig:
    ws_url: str
    device_id: str
    private_key: bytes
    journal_dir: Path
    workspace: Path
    model: str = "deepseek-flash"
    base_url: str = ""
    api_key: str = ""
    verification: Path | None = None


def _decode_private_key(raw: str) -> bytes:
    try:
        key = base64.b64decode(
            raw + "=" * (-len(raw) % 4), altchars=b"-_", validate=True
        )
    except Exception as exc:  # noqa: BLE001 - 配置错误统一转成可读异常
        raise DaemonConfigError("AGENT_DAEMON_PRIVATE_KEY is not valid base64url") from exc
    if len(key) != 32:
        raise DaemonConfigError("AGENT_DAEMON_PRIVATE_KEY must decode to 32 bytes")
    return key


def load_private_key_file(path: Path) -> bytes:
    """从文件读私钥；POSIX 上拒绝 group/world 可读的文件。

    Windows 的 chmod 语义不可靠，不做权限断言，但同样不把内容写进日志。
    """
    raw = Path(path).read_text(encoding="utf-8").strip()
    if os.name == "posix":
        mode = stat.S_IMODE(Path(path).stat().st_mode)
        if mode & 0o077:
            raise DaemonConfigError(
                f"device key file must be 600 (got {oct(mode)}): {path}"
            )
    return _decode_private_key(raw)


def _resolve_private_key(source: Mapping[str, str]) -> bytes:
    inline = source.get("AGENT_DAEMON_PRIVATE_KEY")
    if inline:
        return _decode_private_key(inline)
    key_path = source.get("CONTROL_DEVICE_KEY_PATH") or source.get("AGENT_DAEMON_KEY_PATH")
    if not key_path:
        raise DaemonConfigError(
            "missing device key: set AGENT_DAEMON_PRIVATE_KEY or CONTROL_DEVICE_KEY_PATH"
        )
    return load_private_key_file(Path(key_path))


def load_config(env: Mapping[str, str] | None = None) -> DaemonConfig:
    source = os.environ if env is None else env
    missing = [name for name in REQUIRED if not source.get(name)]
    if missing:
        raise DaemonConfigError(f"missing daemon env: {', '.join(missing)}")
    return DaemonConfig(
        ws_url=source["AGENT_DAEMON_WS_URL"],
        device_id=source["AGENT_DAEMON_DEVICE_ID"],
        private_key=_resolve_private_key(source),
        journal_dir=Path(source["AGENT_DAEMON_JOURNAL_DIR"]),
        workspace=Path(source.get("AGENT_DAEMON_WORKSPACE", ".")),
        model=source.get("OPENAI_MODEL", "deepseek-flash"),
        base_url=source.get("OPENAI_BASE_URL", ""),
        api_key=source.get("OPENAI_API_KEY", ""),
        verification=(Path(source["AGENT_DAEMON_VERIFICATION"])
                      if source.get("AGENT_DAEMON_VERIFICATION") else None),
    )
