"""A1b 自动化规则引擎。

设计取舍（与 A0a/A1a 一致，刻意保持最小）：
- 规则表 `control.automation_rules` 不做 FORCE RLS（项目/会话/审批同款），API 层强制 team_id。
- 触发器是「归一化事件」入口：`Issue/PR/CI` 由 Git webhook（后续）喂入，本模块只认
  归一化事件；`manual` 源允许显式指定 rule_id 直接跑，便于无外部依赖地自测与演示。
- 「待确认工单」通过复用 A1a 的审批门禁实现：自动化工单默认 `requires_approval=true`，
  会写入一条 pending 审批；`dispatch` 入口的 `_ensure_no_pending_approval` 因此阻断派工，
  直到管理员裁决。这是「Trigger → 待确认工单」最自然的落地，不另造状态机。
- 幂等：每条触发器用 `auto:{team}:{source}:{external_id}` 作 idempotency_key，webhook
  重投也不会产生重复工单。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .crypto import encrypt_prompt
from .crypto import prompt_hash as digest_prompt
from .db import set_tenant_context
from .events import append_ticket_event, ensure_stream_cursor
from .settings import settings

VALID_SOURCES = frozenset(
    {"manual", "issue_opened", "pr_opened", "pr_merged", "ci_failed", "ticket_created"}
)


def evaluate_match(rule_match: dict[str, Any], event: dict[str, Any]) -> bool:
    """对归一化事件做最小声明式匹配，支持：
    - repo: 与 event['repo'] 精确相等
    - author: 与 event['author'] 精确相等
    - labels_include: event['labels'] 必须包含全部给定标签
    - title_contains: event['title'] 子串
    空/None 匹配条件 => 永远命中。
    """
    if not rule_match:
        return True
    if rule_match.get("repo") is not None and event.get("repo") != rule_match["repo"]:
        return False
    if rule_match.get("author") is not None and event.get("author") != rule_match["author"]:
        return False
    required = rule_match.get("labels_include") or []
    if required:
        labels = event.get("labels") or []
        if not all(label in labels for label in required):
            return False
    needle = rule_match.get("title_contains")
    if needle and needle not in (event.get("title") or ""):
        return False
    return True


def render_template(template: str, event: dict[str, Any]) -> str:
    """只替换 {{key}} 占位符，不执行任意表达式（杜绝模板注入）。"""
    pattern = re.compile(r"\{\{\s*([\w.]+)\s*\}\}")

    def _replace(match: re.Match[str]) -> str:
        value = event.get(match.group(1).strip())
        return "" if value is None else str(value)

    return pattern.sub(_replace, template)


def select_matching_rules(
    rules: Iterable[dict[str, Any]],
    event: dict[str, Any],
    *,
    rule_id: UUID | None = None,
) -> list[dict[str, Any]]:
    """按源匹配 + 条件匹配筛选启用的规则。

    - 指定 rule_id 时强制只跑该规则（manual 演示/自测用），忽略 source 与 match。
    - 否则只选 trigger_source == event['source'] 且 match 命中的启用规则。
    """
    selected: list[dict[str, Any]] = []
    for rule in rules:
        if not rule.get("enabled", True):
            continue
        if rule_id is not None:
            if str(rule["id"]) != str(rule_id):
                continue
            # 显式指定 rule_id：强制只跑该规则，忽略 source 与 match。
            selected.append(rule)
            continue
        if rule.get("trigger_source") != event.get("source"):
            continue
        if evaluate_match(rule.get("match") or {}, event):
            selected.append(rule)
    return selected


async def ensure_automation_conversation(
    session: AsyncSession, *, team_id: UUID, project_id: UUID, owner_id: UUID
) -> UUID:
    """每个项目复用一条 'Automation' 会话，避免会话无限膨胀。"""
    row = (
        await session.execute(
            text(
                "select id from control.conversations "
                "where team_id = :t and project_id = :p and title = 'Automation' limit 1"
            ),
            {"t": str(team_id), "p": str(project_id)},
        )
    ).first()
    if row is not None:
        return row[0]
    conversation_id = uuid4()
    await session.execute(
        text(
            "insert into control.conversations "
            "(id, team_id, project_id, owner_id, title) "
            "values (:id, :t, :p, :u, 'Automation')"
        ),
        {"id": str(conversation_id), "t": str(team_id),
         "p": str(project_id), "u": str(owner_id)},
    )
    return conversation_id


async def create_automation_ticket(
    session: AsyncSession,
    *,
    team_id: UUID,
    project_id: UUID,
    owner_id: UUID,
    rule: dict[str, Any],
    event: dict[str, Any],
) -> dict[str, Any]:
    """按规则 action 渲染 prompt 并建票；默认要求审批（待确认）。

    幂等：同 (team, owner, idempotency_key) 已存在则直接返回既有工单；
    键包含 source/repo/external_id/rule_id，避免跨仓库或跨规则被误合并。
    """
    action = rule.get("action") or {}
    template = action.get("prompt_template") or "Automation trigger: {{title}}"
    prompt = render_template(template, event)
    prompt_class = action.get("prompt_class", "internal")
    requires_approval = action.get("requires_approval", True)
    policy_version = action.get("policy_version", "automation")
    # 幂等范围必须包含 repo 与规则身份：仅 `pr-1` 会让不同仓库的同号 PR、
    # 或同一事件命中的多条规则被错误合并成同一张工单。
    idempotency_key = (
        f"auto:{team_id}:{event.get('source')}:{event.get('repo') or '-'}:"
        f"{event.get('external_id')}:{rule.get('id')}"
    )

    existing = (
        await session.execute(
            text(
                "select id from control.tickets "
                "where team_id = :t and owner_id = :u and idempotency_key = :k"
            ),
            {"t": str(team_id), "u": str(owner_id), "k": idempotency_key},
        )
    ).first()
    if existing is not None:
        return {"id": str(existing[0]), "idempotent": True, "auto_created": True}

    conversation_id = await ensure_automation_conversation(
        session, team_id=team_id, project_id=project_id, owner_id=owner_id)
    try:
        ciphertext, nonce, key_version = encrypt_prompt(prompt)
    except Exception as exc:  # noqa: BLE001 - 密钥缺失时 fail-closed
        raise RuntimeError("prompt encryption unavailable") from exc
    prompt_digest = digest_prompt(prompt)

    ticket_id = uuid4()
    await session.execute(
        text(
            "insert into control.tickets "
            "(id, team_id, project_id, conversation_id, owner_id, status, "
            " prompt_storage, prompt_ciphertext, prompt_nonce, prompt_key_version, "
            " prompt_hash, prompt_expires_at, prompt_class, policy_version, "
            " idempotency_key, request_hash, auto_created) "
            "values (:id, :t, :p, :c, :u, 'QUEUED', 'inline', "
            "        :ct, :nonce, :kver, :hash, "
            "        now() + make_interval(days => :abs_days), :class, :policy, "
            "        :idem, :req, true)"
        ),
        {
            "id": str(ticket_id), "t": str(team_id), "p": str(project_id),
            "c": str(conversation_id), "u": str(owner_id),
            "ct": ciphertext, "nonce": nonce, "kver": key_version,
            "hash": prompt_digest, "class": prompt_class, "policy": policy_version,
            "idem": idempotency_key, "req": prompt_digest,
            "abs_days": settings.prompt_absolute_retention_days,
        },
    )
    await ensure_stream_cursor(session, ticket_id)
    sequence = await append_ticket_event(
        session, team_id=team_id, ticket_id=ticket_id, event_type="ticket.created",
        payload={"project_id": str(project_id), "prompt_storage": "inline",
                 "auto_created": True, "source": event.get("source"),
                 "rule": rule.get("name")},
    )
    if requires_approval:
        await session.execute(
            text(
                "insert into control.approvals "
                "(team_id, ticket_id, requested_by, action, reason, expires_at) "
                "values (:t, :ticket, :u, 'dispatch', :reason, "
                "        now() + interval '24 hours')"
            ),
            {"t": str(team_id), "ticket": str(ticket_id), "u": str(owner_id),
             "reason": f"auto-created by rule {rule.get('name', '?')}"},
        )
    return {
        "id": str(ticket_id), "idempotent": False, "auto_created": True,
        "requires_approval": requires_approval, "ticket_sequence": sequence,
    }


async def run_triggers(
    session: AsyncSession,
    *,
    team_id: UUID,
    user_id: UUID,
    event: dict[str, Any],
    rule_id: UUID | None = None,
) -> list[dict[str, Any]]:
    """评估团队内所有启用规则，对命中且能解析到项目的规则建「待确认工单」。"""
    await set_tenant_context(session, team_id, user_id)
    rows = (
        await session.execute(
            text(
                "select id, name, enabled, trigger_source, match, action "
                "from control.automation_rules where team_id = :t"
            ),
            {"t": str(team_id)},
        )
    ).all()
    rules = [
        {"id": r[0], "name": r[1], "enabled": r[2], "trigger_source": r[3],
         "match": r[4], "action": r[5]}
        for r in rows
    ]
    matched = select_matching_rules(rules, event, rule_id=rule_id)

    created: list[dict[str, Any]] = []
    for rule in matched:
        action = rule.get("action") or {}
        project_slug = action.get("project_slug")
        if not project_slug:
            continue
        project_row = (
            await session.execute(
                text(
                    "select id from control.projects "
                    "where team_id = :t and slug = :s"
                ),
                {"t": str(team_id), "s": project_slug},
            )
        ).first()
        if project_row is None:
            continue
        result = await create_automation_ticket(
            session, team_id=team_id, project_id=project_row[0],
            owner_id=user_id, rule=rule, event=event)
        created.append({
            **result, "rule_id": str(rule["id"]), "rule_name": rule["name"],
        })
    await session.commit()
    return created
