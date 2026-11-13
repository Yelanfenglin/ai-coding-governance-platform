"""A1b Git webhook：Gitea/GitHub 验签 + delivery 去重 + PR → 待确认工单。

- 集成注册（admin）：provider/repo/secret；secret 用 prompt 密钥 AES-GCM 加密后落库。
- webhook 入口（无会话）：按 repo 查集成 → 解密密文 → HMAC 验签 → delivery 去重 →
  归一化事件 → 复用 automation_service.run_triggers（默认 pending 审批）。
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..automation_service import run_triggers
from ..crypto import PromptCipherError, decrypt_prompt, encrypt_prompt
from ..db import SessionLocal, get_session, set_app_role, set_tenant_context
from ..deps import AuthContext, require_team_role

team_router = APIRouter(
    prefix="/api/v1/teams/{team_id}/git-integrations", tags=["git"]
)
webhook_router = APIRouter(prefix="/api/v1/webhooks/git", tags=["git"])

Provider = Literal["gitea", "github"]


class IntegrationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    provider: Provider
    project_id: UUID
    external_repo_id: str = Field(min_length=1, max_length=200)
    webhook_secret: str = Field(min_length=16, max_length=200)


def sign_body(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def verify_signature(secret: str, body: bytes, signature: str | None, provider: str) -> bool:
    if not signature:
        return False
    expected = sign_body(secret, body)
    if provider == "github":
        return hmac.compare_digest(signature, f"sha256={expected}")
    return hmac.compare_digest(signature, expected)


@team_router.post("", status_code=status.HTTP_201_CREATED)
async def create_integration(
    team_id: UUID,
    body: IntegrationCreate,
    auth: AuthContext = Depends(require_team_role("admin")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    await set_tenant_context(session, team_id, auth.user_id)
    project = (
        await session.execute(
            text("select id from control.projects where id = :p and team_id = :t"),
            {"p": str(body.project_id), "t": str(team_id)},
        )
    ).first()
    if project is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="project not found")
    existing = (
        await session.execute(
            text(
                "select team_id from control.git_integrations "
                "where provider = :provider and external_repo_id = :repo"
            ),
            {"provider": body.provider, "repo": body.external_repo_id},
        )
    ).first()
    if existing is not None and str(existing[0]) != str(team_id):
        # 跨团队抢注同一个仓库会改绑 secret；直接拒绝，不做静默覆盖。
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="repository is already registered by another team",
        )
    try:
        ciphertext, nonce, version = encrypt_prompt(body.webhook_secret)
    except PromptCipherError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="webhook secret encryption is unavailable",
        ) from exc
    row = (
        await session.execute(
            text(
                "insert into control.git_integrations "
                "(team_id, project_id, provider, external_repo_id, "
                " webhook_secret_ct, webhook_secret_nonce, key_version) "
                "values (:t, :p, :provider, :repo, :ct, :nonce, :v) "
                "on conflict (provider, external_repo_id) do update "
                "set team_id = excluded.team_id, project_id = excluded.project_id, "
                "    webhook_secret_ct = excluded.webhook_secret_ct, "
                "    webhook_secret_nonce = excluded.webhook_secret_nonce, "
                "    key_version = excluded.key_version "
                "returning id"
            ),
            {"t": str(team_id), "p": str(body.project_id), "provider": body.provider,
             "repo": body.external_repo_id, "ct": ciphertext, "nonce": nonce, "v": version},
        )
    ).first()
    await session.commit()
    return {"id": str(row[0]), "provider": body.provider,
            "external_repo_id": body.external_repo_id}


@team_router.get("")
async def list_integrations(
    team_id: UUID,
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    await set_tenant_context(session, team_id, auth.user_id)
    rows = (
        await session.execute(
            text(
                "select id, project_id, provider, external_repo_id, created_at "
                "from control.git_integrations where team_id = :t order by created_at desc"
            ),
            {"t": str(team_id)},
        )
    ).all()
    return {
        "integrations": [
            {"id": str(r[0]), "project_id": str(r[1]), "provider": r[2],
             "external_repo_id": r[3],
             "created_at": r[4].isoformat() if hasattr(r[4], "isoformat") else str(r[4])}
            for r in rows
        ]
    }


def _normalized_event(payload: dict[str, Any], source: str) -> dict[str, Any] | None:
    pull = payload.get("pull_request")
    if not isinstance(pull, dict):
        return None
    labels = [
        str(item.get("name") or "")
        for item in pull.get("labels") or []
        if isinstance(item, dict)
    ]
    user = pull.get("user") or {}
    return {
        "source": source,
        "repo": str((payload.get("repository") or {}).get("full_name") or ""),
        "author": str(user.get("login") or ""),
        "title": str(pull.get("title") or ""),
        "body": str(pull.get("body") or ""),
        "labels": labels,
        "external_id": f"pr-{pull.get('number')}",
        "number": pull.get("number"),
    }


@webhook_router.post("/{provider}")
async def receive_webhook(
    provider: Provider,
    request: Request,
) -> dict[str, object]:
    raw = await request.body()
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="invalid json"
        ) from exc
    event_type = request.headers.get("x-gitea-event") or request.headers.get("x-github-event") or ""
    if event_type != "pull_request":
        return {"ignored": True, "event": event_type}
    repo = str((payload.get("repository") or {}).get("full_name") or "")
    if not repo:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="missing repository")

    async with SessionLocal() as session:
        await set_app_role(session)
        integration = (
            await session.execute(
                text(
                    "select i.team_id, i.project_id, i.webhook_secret_ct, "
                    "       i.webhook_secret_nonce, i.key_version, p.owner_id "
                    "from control.git_integrations i "
                    "join control.projects p on p.id = i.project_id "
                    "where i.provider = :provider and i.external_repo_id = :repo"
                ),
                {"provider": provider, "repo": repo},
            )
        ).first()
        if integration is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="integration not found")
        team_id, project_id, ciphertext, nonce, version, owner_id = integration
        try:
            secret = decrypt_prompt(bytes(ciphertext), bytes(nonce), int(version))
        except PromptCipherError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="webhook secret decryption failed",
            ) from exc
        signature = (
            request.headers.get("x-hub-signature-256")
            if provider == "github"
            else request.headers.get("x-gitea-signature")
        )
        if not verify_signature(secret, raw, signature, provider):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid signature"
            )

        delivery = (
            request.headers.get("x-github-delivery")
            or request.headers.get("x-gitea-delivery")
            or ""
        )
        if not delivery:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="missing delivery id"
            )
        claimed = (
            await session.execute(
                text(
                    "insert into control.git_deliveries (delivery_id, provider) "
                    "values (:d, :p) on conflict (delivery_id) do nothing returning delivery_id"
                ),
                {"d": delivery, "p": provider},
            )
        ).first()
        if claimed is None:
            await session.rollback()
            return {"duplicate": True, "delivery_id": delivery}

        pull = payload.get("pull_request") or {}
        action = str(pull.get("action") or payload.get("action") or "")
        merged = bool(pull.get("merged"))
        if action == "opened":
            source = "pr_opened"
        elif action == "closed" and merged:
            source = "pr_merged"
        else:
            await session.commit()
            return {"ignored": True, "event": event_type, "action": action}

        event = _normalized_event(payload, source)
        await set_tenant_context(session, team_id, owner_id)
        created = await run_triggers(
            session, team_id=team_id, user_id=owner_id, event=event or {}
        )
        await session.commit()
        return {
            "duplicate": False,
            "delivery_id": delivery,
            "source": source,
            "project_id": str(project_id),
            "created": len(created),
            "tickets": [item.get("ticket_id") for item in created],
        }
