"""集群运维端点（A0b 滚动发布 drain）。

drain 是**库内全局事实**，不是进程内标志：多副本必须看到同一个「停止派工」状态。
`cluster_meta` 对最小权限应用角色只有 SELECT，因此状态写入复用 retention 的
平台级连接（rag），绝不把 UPDATE 开给 control_api_app——否则应用角色就能改
`dispatch_enabled` / `incarnation_id`，门禁直接失效。

变更端点是高危操作，走 `require_csrf`；并要求调用者是至少一个团队的 admin。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..deps import AuthContext, require_csrf
from ..registry import registry
from ..retention import _platform_session_factory

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])

GOAWAY_RECONNECT_MS = 1000
GOAWAY_DRAIN_TIMEOUT_SECONDS = 30


class DrainRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(default="rolling_deploy", max_length=100)
    reconnect_after_ms: int = Field(default=GOAWAY_RECONNECT_MS, ge=100, le=60_000)
    drain_timeout_seconds: int = Field(default=GOAWAY_DRAIN_TIMEOUT_SECONDS, ge=1, le=300)


def goaway_frame(body: DrainRequest, generation: int) -> dict[str, Any]:
    return {
        "type": "goaway",
        "reason": body.reason,
        "reconnect_after_ms": body.reconnect_after_ms,
        "drain_timeout_seconds": body.drain_timeout_seconds,
        "deployment_generation": generation,
    }


async def _require_cluster_admin(auth: AuthContext, session: AsyncSession) -> None:
    """drain 是集群级操作：只认显式平台管理员，不认任意团队 admin。"""

    row = (
        await session.execute(
            text(
                "select is_platform_admin from control.users where id = :u"
            ),
            {"u": str(auth.user_id)},
        )
    ).first()
    if row is None or not bool(row[0]):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="platform admin required")


async def _set_draining(value: bool, note: str | None) -> int:
    """平台级连接写 cluster_meta；返回当前 deployment_generation。"""
    engine, factory = _platform_session_factory()
    try:
        async with factory() as session:
            row = (
                await session.execute(
                    text(
                        "update control.cluster_meta set draining = :v, note = :n "
                        "where id returning deployment_generation"
                    ),
                    {"v": value, "n": note},
                )
            ).first()
            await session.commit()
            if row is None:
                raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                                    detail="cluster_meta missing")
            return int(row[0])
    finally:
        await engine.dispose()


@router.post("/drain")
async def start_drain(
    body: DrainRequest,
    auth: AuthContext = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """进入 drain：先落库（全局停派工 + ready=false），再广播 goaway。"""
    await _require_cluster_admin(auth, session)
    generation = await _set_draining(True, f"drain: {body.reason}")
    frame = goaway_frame(body, generation)
    notified = await registry.broadcast(frame, cluster=True)
    return {"draining": True, "notified": notified, "goaway": frame}


@router.delete("/drain")
async def release_drain(
    auth: AuthContext = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """解除 drain；新实例接管后调用，恢复派工与 ready。"""
    await _require_cluster_admin(auth, session)
    await _set_draining(False, None)
    return {"draining": False}
