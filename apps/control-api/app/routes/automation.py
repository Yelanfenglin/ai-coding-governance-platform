"""A1b 自动化规则：规则 CRUD + 触发器入口。

触发器是归一化事件入口；`manual` 源允许显式 `rule_id` 直接跑，便于无外部依赖自测。
真实 Git webhook 接入时，会复用同一触发器并改走服务令牌鉴权（本文件预留，不在本批做）。
"""

from __future__ import annotations

import json
from typing import Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..automation_service import run_triggers
from ..db import get_session, set_tenant_context
from ..deps import AuthContext, require_team_role

# 与 automation_service.VALID_SOURCES 保持一致；Pydantic Literal 负责入参校验。
Source = Literal[
    "manual", "issue_opened", "pr_opened", "pr_merged", "ci_failed", "ticket_created"
]

rule_router = APIRouter(
    prefix="/api/v1/teams/{team_id}/automation/rules", tags=["automation"]
)
trigger_router = APIRouter(
    prefix="/api/v1/teams/{team_id}/automation", tags=["automation"]
)


class RuleCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=120)
    enabled: bool = True
    trigger_source: Source
    match: dict[str, Any] = Field(default_factory=dict)
    action: dict[str, Any] = Field(default_factory=dict)


class RuleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=120)
    enabled: bool | None = None
    trigger_source: Source | None = None
    match: dict[str, Any] | None = None
    action: dict[str, Any] | None = None


class TriggerEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Source
    external_id: str | None = None
    repo: str | None = None
    title: str | None = None
    author: str | None = None
    labels: list[str] = Field(default_factory=list)
    body: str | None = None
    meta: dict[str, Any] = Field(default_factory=dict)
    rule_id: UUID | None = None


def _stamp(value: object) -> str:
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _out(rule: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(rule["id"]), "name": rule["name"], "enabled": rule["enabled"],
        "trigger_source": rule["trigger_source"], "match": rule["match"],
        "action": rule["action"], "created_at": _stamp(rule["created_at"]),
        "updated_at": _stamp(rule["updated_at"]),
    }


@rule_router.post("", status_code=status.HTTP_201_CREATED)
async def create_rule(
    team_id: UUID,
    body: RuleCreate,
    auth: AuthContext = Depends(require_team_role("admin")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    await set_tenant_context(session, team_id, auth.user_id)
    if "project_slug" not in (body.action or {}):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="action.project_slug is required",
        )
    row = (
        await session.execute(
            text(
                "insert into control.automation_rules "
                "(team_id, name, enabled, trigger_source, match, action) "
                "values (:t, :name, :enabled, :src, cast(:match as jsonb), cast(:action as jsonb)) "
                "returning id, name, enabled, trigger_source, match, action, created_at, updated_at"
            ),
            {"t": str(team_id), "name": body.name, "enabled": body.enabled,
             "src": body.trigger_source, "match": json.dumps(body.match),
             "action": json.dumps(body.action)},
        )
    ).first()
    await session.commit()
    return _out({
        "id": row[0], "name": row[1], "enabled": row[2], "trigger_source": row[3],
        "match": row[4], "action": row[5], "created_at": row[6], "updated_at": row[7],
    })


@rule_router.get("")
async def list_rules(
    team_id: UUID,
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    await set_tenant_context(session, team_id, auth.user_id)
    rows = (
        await session.execute(
            text(
                "select id, name, enabled, trigger_source, match, action, created_at, updated_at "
                "from control.automation_rules where team_id = :t order by created_at desc"
            ),
            {"t": str(team_id)},
        )
    ).all()
    return {"rules": [_out({
        "id": r[0], "name": r[1], "enabled": r[2], "trigger_source": r[3],
        "match": r[4], "action": r[5], "created_at": r[6], "updated_at": r[7],
    }) for r in rows]}


@rule_router.get("/{rule_id}")
async def get_rule(
    team_id: UUID,
    rule_id: UUID,
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    await set_tenant_context(session, team_id, auth.user_id)
    row = (
        await session.execute(
            text(
                "select id, name, enabled, trigger_source, match, action, created_at, updated_at "
                "from control.automation_rules where id = :id and team_id = :t"
            ),
            {"id": str(rule_id), "t": str(team_id)},
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="rule not found")
    return _out({
        "id": row[0], "name": row[1], "enabled": row[2], "trigger_source": row[3],
        "match": row[4], "action": row[5], "created_at": row[6], "updated_at": row[7],
    })


@rule_router.put("/{rule_id}")
async def update_rule(
    team_id: UUID,
    rule_id: UUID,
    body: RuleUpdate,
    auth: AuthContext = Depends(require_team_role("admin")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    await set_tenant_context(session, team_id, auth.user_id)
    existing = (
        await session.execute(
            text("select id from control.automation_rules where id = :id and team_id = :t"),
            {"id": str(rule_id), "t": str(team_id)},
        )
    ).first()
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="rule not found")
    fields: dict[str, Any] = {}
    if body.name is not None:
        fields["name"] = body.name
    if body.enabled is not None:
        fields["enabled"] = body.enabled
    if body.trigger_source is not None:
        fields["trigger_source"] = body.trigger_source
    if body.match is not None:
        fields["match"] = json.dumps(body.match)
    if body.action is not None:
        fields["action"] = json.dumps(body.action)
    if not fields:
        return await get_rule(team_id, rule_id, auth, session)
    set_clause = ", ".join(f"{k} = :{k}" for k in fields)
    fields["id"] = str(rule_id)
    fields["t"] = str(team_id)
    await session.execute(
        text(
            f"update control.automation_rules set {set_clause}, updated_at = now() "
            f"where id = :id and team_id = :t"
        ),
        fields,
    )
    await session.commit()
    return await get_rule(team_id, rule_id, auth, session)


@rule_router.delete("/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_rule(
    team_id: UUID,
    rule_id: UUID,
    auth: AuthContext = Depends(require_team_role("admin")),
    session: AsyncSession = Depends(get_session),
) -> None:
    await set_tenant_context(session, team_id, auth.user_id)
    result = (
        await session.execute(
            text(
                "delete from control.automation_rules "
                "where id = :id and team_id = :t returning id"
            ),
            {"id": str(rule_id), "t": str(team_id)},
        )
    ).first()
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="rule not found")
    await session.commit()


@trigger_router.post("/triggers", status_code=status.HTTP_200_OK)
async def trigger(
    team_id: UUID,
    body: TriggerEvent,
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """归一化事件触发器。

    - `source` 必须合法；`rule_id` 显式指定时强制只跑该规则（manual 演示/自测）。
    - 命中规则解析到项目后建「待确认工单」（默认写入 pending 审批）。
    - 幂等：同 (team, user, source, external_id) 重复触发不会重复建单。
    """
    await set_tenant_context(session, team_id, auth.user_id)
    if body.source == "manual" and not body.external_id:
        external_id = str(uuid4())
    elif body.external_id:
        external_id = body.external_id
    else:
        external_id = str(uuid4(int=0))
    event = {
        "source": body.source,
        "external_id": external_id,
        "repo": body.repo, "title": body.title, "author": body.author,
        "labels": body.labels or [], "body": body.body, "meta": body.meta or {},
    }
    created = await run_triggers(
        session, team_id=team_id, user_id=auth.user_id, event=event,
        rule_id=body.rule_id)
    return {"matched": len(created), "tickets": created}
