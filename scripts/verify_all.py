"""一次性跑完仓库验收，避免每次手动拼命令、漏跑守卫脚本。

默认跑「静态 + 单测 + SQL 守卫」；`--with-e2e` 追加需要运行中容器的真实链路脚本。
所有子进程统一超时，失败时打印命令与输出尾部，最后给 PASS/FAIL 汇总并非零退出。

用法：
    python scripts/verify_all.py
    python scripts/verify_all.py --with-e2e
    python scripts/verify_all.py --only control-api pytest
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _venv_python(relative: str) -> Path:
    base = ROOT / relative
    candidates = (base / "Scripts" / "python.exe", base / "bin" / "python")
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return Path(sys.executable)


RAG_PY = _venv_python("apps/rag-api/.venv")
AGENT_PY = _venv_python("apps/agent-runtime/.venv")
PG = "embedded-ai-coding-postgres-1"

STATIC_CHECKS: list[tuple[str, list[str], str, dict[str, str], str | None]] = [
    ("rag-api pytest",
     [str(RAG_PY), "-m", "pytest", "-q"], "apps/rag-api", {"PYTHONPATH": "."}, None),
    ("control-api pytest",
     [str(RAG_PY), "-m", "pytest", "-q"], "apps/control-api", {"PYTHONPATH": "."}, None),
    ("agent-runtime pytest",
     [str(AGENT_PY), "-m", "pytest", "-q", "-m", "not integration"],
     "apps/agent-runtime", {"PYTHONPATH": "."}, None),
    ("ruff rag-api",
     [str(AGENT_PY), "-m", "ruff", "check", "."], "apps/rag-api", {}, None),
    ("ruff agent-runtime",
     [str(AGENT_PY), "-m", "ruff", "check", "."], "apps/agent-runtime", {}, None),
    ("ruff control-api",
     [str(AGENT_PY), "-m", "ruff", "check", "."], "apps/control-api", {}, None),
    ("ruff scripts",
     [str(AGENT_PY), "-m", "ruff", "check", "../../scripts"],
     "apps/control-api", {}, None),
    ("compose baseline",
     [str(AGENT_PY), "scripts/check_compose_baseline.py"], ".", {}, None),
    ("protocol sync",
     [str(AGENT_PY), "scripts/check_protocol_sync.py"], ".", {}, None),
]

SQL_CHECKS = ("verify_rls.sql", "verify_grants_matrix.sql", "verify_schema_0006.sql",
              "verify_schema_0008.sql")

E2E_CHECKS: list[tuple[str, list[str], str]] = [
    ("A0a CSRF negatives", ["scripts/verify_a0a_csrf.py"], "agent"),
    ("D5 dispatch gate", ["scripts/verify_d5_dispatch.py"], "agent"),
    ("D5 retry", ["scripts/verify_d5_retry.py"], "agent"),
    ("D5 cancel", ["scripts/verify_d5_cancel.py"], "agent"),
    ("E2E dispatch/diff", ["scripts/verify_d6_e2e.py"], "agent"),
    ("SSE stream", ["scripts/verify_sse.py"], "agent"),
    ("artifact negatives", ["scripts/verify_d6_artifact_negatives.py"], "agent"),
    ("A0b protocol+drain", ["scripts/verify_a0b.py"], "agent"),
    ("A0b PITR drill", ["scripts/verify_a0b_pitr.py"], "agent"),
    # Redis 客户端只装在 rag-api venv；用对应解释器并加 rag-api 的 PYTHONPATH。
    ("A1a redis quota", ["scripts/verify_a1a_redis.py"], "rag"),
    ("A1a rag acl", ["scripts/verify_a1a_rag_acl.py"], "rag"),
    ("A1a approvals", ["scripts/verify_a1a_approvals.py"], "agent"),
    ("A0b platform admin drain", ["scripts/verify_a0b_platform_admin.py"], "agent"),
    ("A1b automation", ["scripts/verify_a1b_automation.py"], "agent"),
    ("A1b git webhook", ["scripts/verify_a1b_git_webhook.py"], "agent"),
    ("Recovery cancel/offer/terminal", ["scripts/verify_recovery.py"], "agent"),
]


def _run(label: str, cmd: list[str], cwd: str, env_extra: dict[str, str],
         stdin: str | None, timeout: int) -> tuple[bool, str]:
    env = {**os.environ, **env_extra}
    started = time.monotonic()
    try:
        result = subprocess.run(
            cmd, cwd=str(ROOT / cwd), env=env, input=stdin,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, f"timeout after {timeout}s"
    elapsed = time.monotonic() - started
    tail = (result.stdout + result.stderr).strip().splitlines()
    summary = next(
        (line for line in reversed(tail)
         if any(token in line for token in ("passed", "failed", "PASSED", "OK", "error"))),
        tail[-1] if tail else "",
    )
    ok = result.returncode == 0
    detail = f"{elapsed:5.1f}s  {summary[:110]}"
    if not ok:
        detail += "\n    " + "\n    ".join(tail[-12:])
    return ok, detail


def _compose_config() -> tuple[bool, str]:
    env = {**os.environ, "POSTGRES_PASSWORD": "ci", "RAG_API_KEY": "ci"}
    result = subprocess.run(
        ["docker", "compose", "config", "--quiet"], cwd=str(ROOT), env=env,
        capture_output=True, text=True, timeout=120,
    )
    return result.returncode == 0, (result.stdout + result.stderr).strip()[:110]


def _sql_check(filename: str) -> tuple[bool, str]:
    path = ROOT / "infra" / "control" / filename
    if not path.exists():
        return False, f"missing {path}"
    result = subprocess.run(
        ["docker", "exec", "-i", PG, "psql", "-U", "rag", "-d", "control",
         "-v", "ON_ERROR_STOP=1"],
        input=path.read_text(encoding="utf-8"),
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180,
    )
    tail = (result.stdout + result.stderr).strip().splitlines()
    return result.returncode == 0, (tail[-1] if tail else "")[:110]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--with-e2e", action="store_true",
                        help="also run container-backed verification scripts")
    parser.add_argument("--only", nargs="*", default=[],
                        help="substring filter on check labels")
    parser.add_argument("--timeout", type=int, default=900)
    args = parser.parse_args()

    results: list[tuple[str, bool, str]] = []

    for label, cmd, cwd, env_extra, stdin in STATIC_CHECKS:
        if args.only and not any(token in label for token in args.only):
            continue
        ok, detail = _run(label, cmd, cwd, env_extra, stdin, args.timeout)
        results.append((label, ok, detail))

    if not args.only or any(token in "sql" for token in args.only):
        for filename in SQL_CHECKS:
            ok, detail = _sql_check(filename)
            results.append((f"sql {filename}", ok, detail))

    if not args.only:
        ok, detail = _compose_config()
        results.append(("compose config", ok, detail))

    if args.with_e2e:
        for label, script, venv in E2E_CHECKS:
            if args.only and not any(token in label for token in args.only):
                continue
            interpreter = RAG_PY if venv == "rag" else AGENT_PY
            pythonpath = "apps/rag-api" if venv == "rag" else "apps/agent-runtime"
            ok, detail = _run(
                label, [str(interpreter), *script], ".",
                {"PYTHONPATH": pythonpath}, None, args.timeout,
            )
            results.append((label, ok, detail))

    failed = [item for item in results if not item[1]]
    for label, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}  {label:32s} {detail}")
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
