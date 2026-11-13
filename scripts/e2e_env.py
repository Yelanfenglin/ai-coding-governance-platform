"""E2E 环境护栏：测试结束把「派工闸门 + 容器期望 incarnation」恢复到默认安全态。

背景：多个验收脚本会通过 `docker compose up -d control-api` 注入
`CONTROL_EXPECTED_INCARNATION` 并打开 `dispatch_enabled`，但只恢复数据库、
不恢复容器 env，导致控制面 healthcheck 长期 unhealthy（ready=false）。
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PG_CONTAINER = "embedded-ai-coding-postgres-1"
API_CONTAINER = "embedded-ai-coding-control-api-1"
DB = "control"


def _run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=180, **kwargs)


def _psql(sql: str) -> None:
    _run(
        ["docker", "exec", PG_CONTAINER, "psql", "-U", "rag", "-d", DB,
         "-v", "ON_ERROR_STOP=1", "-c", sql]
    )


def _container_expected_incarnation() -> str:
    result = _run(
        ["docker", "inspect", "-f", "{{range .Config.Env}}{{println .}}{{end}}",
         API_CONTAINER]
    )
    for line in (result.stdout or "").splitlines():
        if line.startswith("CONTROL_EXPECTED_INCARNATION="):
            return line.split("=", 1)[1].strip()
    return ""


def _wait_healthy(attempts: int = 40) -> bool:
    for _ in range(attempts):
        status = _run(
            ["docker", "inspect", "-f", "{{.State.Health.Status}}", API_CONTAINER]
        ).stdout.strip()
        if status == "healthy":
            return True
        time.sleep(1.5)
    return False


def restore_environment(*, verbose: bool = True) -> bool:
    """恢复默认态：闸门关闭、draining=false、容器期望值清空。返回是否健康。"""

    _psql("update control.cluster_meta set dispatch_enabled = false, draining = false")

    expected = _container_expected_incarnation()
    if expected:
        env = {**os.environ, "CONTROL_EXPECTED_INCARNATION": ""}
        result = _run(
            ["docker", "compose", "up", "-d", "--no-deps", "control-api"],
            cwd=str(ROOT), env=env,
        )
        if verbose and result.returncode:
            print("compose up during restore failed:", (result.stdout + result.stderr)[-300:])

    healthy = _wait_healthy()
    if verbose:
        print(f"e2e env restored: expected={'<set>' if expected else '<empty>'} healthy={healthy}")
    if not healthy:
        raise RuntimeError("control-api did not become healthy after E2E restore")
    return healthy


if __name__ == "__main__":
    raise SystemExit(0 if restore_environment() else 1)
