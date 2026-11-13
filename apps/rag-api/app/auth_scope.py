"""RAG 身份绑定：把 API key 映射到团队作用域，禁止客户端自报 team_id。

- 平台 key（RAG_API_KEY，服务间使用）可选指定 team（control-api 会传）；
- 团队 key（rag_api_keys 表，只存 sha256）只能用自己团队；
- 两者都不匹配 → 401；团队 key 越界 → 403。
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from typing import Any, Literal

from fastapi import HTTPException, status
from sqlalchemy import text


@dataclass(frozen=True)
class ApiScope:
    kind: Literal["platform", "team"]
    team_id: str | None = None

    def resolve(self, requested: str | None, *, default: str = "legacy") -> str:
        values = (requested or "").strip()
        if self.kind == "platform":
            return values or default
        if values and values != self.team_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="team scope does not match API key",
            )
        return self.team_id or default


def hash_key(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _configured_key(settings: Any) -> str:
    value = getattr(settings, "api_key", "")
    reveal = getattr(value, "get_secret_value", None)
    if callable(reveal):
        value = reveal()
    return str(value or "")


async def authenticate(
    *,
    settings: Any,
    session_factory: Any,
    supplied: str | None,
) -> ApiScope:
    configured = _configured_key(settings)
    if configured:
        # 配置了平台 key 时，不再回落到 DB 团队 key：错 key 直接 401。
        if supplied and hmac.compare_digest(
            supplied.encode("utf-8"), configured.encode("utf-8")
        ):
            return ApiScope("platform")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid API key",
            headers={"WWW-Authenticate": "APIKey"},
        )
    if not supplied:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="API key required",
            headers={"WWW-Authenticate": "APIKey"},
        )
    # 只有需要查团队 key 时才解析 session factory，避免无 key 请求依赖未初始化的 DB。
    factory = session_factory() if callable(session_factory) else session_factory
    async with factory() as session:
        row = (
            await session.execute(
                text(
                    "select team_id from rag_api_keys "
                    "where key_hash = :h and status = 'active'"
                ),
                {"h": hash_key(supplied)},
            )
        ).first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid API key",
            headers={"WWW-Authenticate": "APIKey"},
        )
    return ApiScope("team", str(row[0]))
