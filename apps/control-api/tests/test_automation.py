"""A1b 自动化规则引擎：纯函数 + 模型契约测试（无 DB 依赖）。

真实建票/审批/派工拦截由 scripts/verify_a1b_automation.py 在真实容器上覆盖。
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.automation_service import (
    VALID_SOURCES,
    evaluate_match,
    render_template,
    select_matching_rules,
)
from app.routes.automation import RuleCreate, TriggerEvent


def _rule(rule_id: str, *, source: str = "issue_opened", enabled: bool = True,
         match: dict | None = None, action: dict | None = None) -> dict:
    return {
        "id": rule_id, "name": f"rule-{rule_id}", "enabled": enabled,
        "trigger_source": source, "match": match or {},
        "action": action or {"project_slug": "proj"},
    }


def test_evaluate_match_empty_always_true() -> None:
    assert evaluate_match({}, {"repo": "x"}) is True
    assert evaluate_match(None, {"repo": "x"}) is True


def test_evaluate_match_repo_and_author_equality() -> None:
    rule_match = {"repo": "org/repo", "author": "alice"}
    assert evaluate_match(rule_match, {"repo": "org/repo", "author": "alice"}) is True
    assert evaluate_match(rule_match, {"repo": "org/other", "author": "alice"}) is False
    assert evaluate_match(rule_match, {"repo": "org/repo", "author": "bob"}) is False


def test_evaluate_match_labels_include_all() -> None:
    rule_match = {"labels_include": ["bug", "p1"]}
    assert evaluate_match(rule_match, {"labels": ["bug", "p1", "wip"]}) is True
    assert evaluate_match(rule_match, {"labels": ["bug"]}) is False
    assert evaluate_match(rule_match, {"labels": []}) is False


def test_evaluate_match_title_contains() -> None:
    rule_match = {"title_contains": "panic"}
    assert evaluate_match(rule_match, {"title": "runtime panic on boot"}) is True
    assert evaluate_match(rule_match, {"title": "normal startup"}) is False


def test_render_template_only_substitutes_known_keys() -> None:
    template = "Review {{title}} by {{author}} on {{repo}} {{unknown}}"
    out = render_template(template, {"title": "Fix OOM", "author": "alice", "repo": "o/r"})
    assert out == "Review Fix OOM by alice on o/r "
    # 缺失键替换为空串，不抛错（杜绝模板注入）。
    assert "{{" not in out


def test_select_matching_rules_by_source_and_match() -> None:
    rules = [
        _rule("1", source="issue_opened", match={"repo": "org/repo"}),
        _rule("2", source="pr_opened", match={"repo": "org/repo"}),
        _rule("3", source="issue_opened", match={"repo": "other/repo"}),
        _rule("4", source="issue_opened", enabled=False, match={"repo": "org/repo"}),
    ]
    event = {"source": "issue_opened", "repo": "org/repo"}
    matched = select_matching_rules(rules, event)
    assert {r["id"] for r in matched} == {"1"}
    # 禁用规则被跳过。
    assert "4" not in {r["id"] for r in matched}


def test_select_matching_rules_forced_rule_id_ignores_source_and_match() -> None:
    rules = [_rule("1", source="issue_opened", match={"repo": "org/repo"})]
    # rule_id 强制时，即便 source/match 不匹配也选中。
    matched = select_matching_rules(
        rules, {"source": "pr_opened", "repo": "nope"}, rule_id="1")
    assert [r["id"] for r in matched] == ["1"]
    # rule_id 不存在则空。
    assert select_matching_rules(rules, {"source": "x"}, rule_id="999") == []


def test_valid_sources_consistency() -> None:
    for src in ("manual", "issue_opened", "pr_opened", "pr_merged", "ci_failed",
                "ticket_created"):
        assert src in VALID_SOURCES


def test_rule_create_requires_action_project_slug_at_route_not_model() -> None:
    # 模型层允许任意 action；project_slug 由路由层强制（避免把 DB 校验塞进 pydantic）。
    assert RuleCreate(name="r", trigger_source="manual", action={}).name == "r"


def test_trigger_event_rejects_unknown_source() -> None:
    with pytest.raises(ValidationError):
        TriggerEvent(source="github_push")


def test_trigger_event_forbids_extra_fields() -> None:
    with pytest.raises(ValidationError):
        TriggerEvent(source="manual", unexpected="x")
