"""A0a-1 baseline guard: fail CI when the compose contract regresses.

Checks the four D1 blockers at the source of truth instead of trusting a live
smoke test that only passes while RAG_API_KEY happens to be empty.

Usage:
    python scripts/check_compose_baseline.py [path/to/compose.yaml]
"""

from __future__ import annotations

import sys
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - environment guard
    raise SystemExit("PyYAML is required: pip install pyyaml") from None


def _environment(service: dict) -> dict:
    env = service.get("environment", {})
    if isinstance(env, list):
        return {
            item.split("=", 1)[0]: item.split("=", 1)[1] if "=" in item else ""
            for item in env
        }
    return dict(env or {})


def _healthcheck(service: dict) -> str:
    test = (service.get("healthcheck") or {}).get("test", [])
    return " ".join(str(part) for part in test)


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else root / "compose.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    services: dict = data["services"]
    failures: list[str] = []

    def check(ok: bool, label: str) -> None:
        print(("PASS  " if ok else "FAIL  ") + label)
        if not ok:
            failures.append(label)

    rag = services.get("rag-api", {})
    agent = services.get("agent-runtime", {})
    postgres = services.get("postgres", {})

    rag_env, agent_env = _environment(rag), _environment(agent)
    rag_cmd = " ".join(str(part) for part in rag.get("command", []))

    # 1. RAG container entrypoint: app.main exposes `app`, never `application`.
    check("app.main:app" in rag_cmd, "rag-api command uses app.main:app")
    check("app.main:application" not in rag_cmd, "no stale app.main:application")

    # 2. RAG URL contract: the code reads RAG_API_URL, with the /api/rag prefix.
    check("RAG_API_BASE_URL" not in agent_env, "no ghost variable RAG_API_BASE_URL")
    check(
        str(agent_env.get("RAG_API_URL", "")).rstrip("/").endswith("/api/rag"),
        "RAG_API_URL carries the /api/rag prefix",
    )
    check(
        rag_env.get("RAG_API_KEY") == agent_env.get("RAG_API_KEY"),
        "server and client share one RAG_API_KEY",
    )

    # 3. Both health probes parse `ready` and tolerate a configured API key.
    rag_probe, agent_probe = _healthcheck(rag), _healthcheck(agent)
    check("ready" in rag_probe and "ready" in agent_probe, "both probes assert ready")
    check("X-API-Key" in rag_probe, "rag probe carries X-API-Key when configured")
    check(bool(_healthcheck(postgres)), "postgres has a healthcheck")

    # 4. Startup ordering waits for real readiness, not just container start.
    check(
        (rag.get("depends_on") or {}).get("postgres", {}).get("condition")
        == "service_healthy",
        "rag-api waits for postgres healthy",
    )
    check(
        (agent.get("depends_on") or {}).get("rag-api", {}).get("condition")
        == "service_healthy",
        "agent-runtime waits for rag-api healthy",
    )

    # 5. D3-0：应用连接不能是超级用户，否则 FORCE RLS 全部被 BYPASSRLS 绕过。
    control = services.get("control-api", {})
    control_env = _environment(control)
    app_url = str(control_env.get("CONTROL_APP_DATABASE_URL", ""))
    migration_url = str(control_env.get("CONTROL_DATABASE_URL", ""))
    check(
        bool(control) and "control_api_app:" in app_url and "rag:" not in app_url,
        "control-api app connection uses least-privilege control_api_app",
    )
    check("rag:" in migration_url, "control-api migration keeps DDL privileges")
    check(
        "ready" in _healthcheck(control),
        "control-api healthcheck asserts ready",
    )
    check(
        (control.get("depends_on") or {}).get("postgres", {}).get("condition")
        == "service_healthy",
        "control-api waits for postgres healthy",
    )
    check(
        str(control_env.get("CONTROL_SCHEMA_SQL", "")).endswith("schema-a0a.sql"),
        "control-api migration points at single DDL source",
    )

    if failures:
        print(f"\n{len(failures)} baseline check(s) failed", file=sys.stderr)
        return 1
    print("\nA0a-1 compose baseline OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
