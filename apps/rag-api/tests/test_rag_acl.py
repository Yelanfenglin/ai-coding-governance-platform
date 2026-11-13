"""A1a RAG ACL 单测：请求模型与解析范围必须携带 team_id。"""

from __future__ import annotations

import pytest

from app.db.repo import SearchScope as RepoSearchScope
from app.rag_service import SearchScope
from app.schemas import QueryRequest, SearchParams


def test_search_scope_defaults_to_legacy_team() -> None:
    assert SearchScope(product=None, version=None).team_id == "legacy"
    assert RepoSearchScope().team_id == "legacy"


def test_search_scope_keeps_explicit_team() -> None:
    assert SearchScope(product="p", version="V1.0", team_id="team-a").team_id == "team-a"


def test_query_models_default_and_override_team() -> None:
    assert QueryRequest(question="q").team_id == "legacy"
    assert SearchParams(question="q", team_id="team-b").team_id == "team-b"


def test_empty_team_id_is_rejected() -> None:
    with pytest.raises(ValueError):
        QueryRequest(question="q", team_id="   ")

def test_search_params_passes_team_id() -> None:
    from app.routers.query import search_params

    params = search_params(question="q", team_id="team-b")
    assert params.team_id == "team-b"