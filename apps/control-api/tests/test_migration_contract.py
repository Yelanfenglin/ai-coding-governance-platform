from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
DDL = ROOT / "infra" / "control" / "schema-a0a.sql"
MIGRATION = ROOT / "apps" / "control-api" / "alembic" / "versions" / "0001_a0a_control.py"


def _load_migration():
    spec = importlib.util.spec_from_file_location("migration_0001", MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_reads_the_single_ddl_source() -> None:
    module = _load_migration()
    assert module.revision == "0001_a0a_control"
    assert module.down_revision is None
    sql = module._schema_sql()
    assert "create schema if not exists control" in sql
    assert DDL.exists()


def test_ddl_contains_recovery_gate_grants_and_app_role() -> None:
    sql = DDL.read_text(encoding="utf-8")
    assert "grant select on control.cluster_meta, control.processed_events to control_api" in sql
    assert "grant select on control.cluster_meta to dispatcher" in sql
    assert "create role control_api_app login" in sql
    assert "create policy tickets_tenant" in sql


def test_negative_test_scripts_exist() -> None:
    assert (ROOT / "infra" / "control" / "verify_schema.sql").exists()
    assert (ROOT / "infra" / "control" / "verify_rls.sql").exists()
