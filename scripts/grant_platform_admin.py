"""授予/撤销平台管理员（drain 等集群级操作）。"""

from __future__ import annotations

import argparse
import subprocess

PG = "embedded-ai-coding-postgres-1"


def _psql(sql: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "exec", PG, "psql", "-U", "rag", "-d", "control",
         "-v", "ON_ERROR_STOP=1", "-c", sql],
        capture_output=True, text=True, timeout=60,
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", required=True)
    parser.add_argument("--revoke", action="store_true")
    args = parser.parse_args()
    value = "false" if args.revoke else "true"
    result = _psql(
        f"update control.users set is_platform_admin = {value} "
        f"where lower(email) = lower('{args.email}')"
    )
    if result.returncode:
        print((result.stdout + result.stderr).strip())
        return 1
    print(result.stdout.strip().splitlines()[-1] if result.stdout.strip() else "done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
