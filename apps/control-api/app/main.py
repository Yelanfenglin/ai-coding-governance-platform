from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import text

from .db import SessionLocal, app_role_state, engine, set_app_role
from .routes.auth import router as auth_router
from .settings import settings


@asynccontextmanager
async def lifespan(_app: FastAPI):
    yield
    await engine.dispose()


app = FastAPI(title="Control API", version="0.1.0", lifespan=lifespan)
app.include_router(auth_router)


@app.get("/health/live")
async def live() -> dict[str, object]:
    return {"status": "ok", "service": "control-api"}


@app.get("/health/ready")
async def ready() -> dict[str, object]:
    checks: dict[str, object] = {"database": False}
    try:
        async with SessionLocal() as session:
            await set_app_role(session)
            await session.execute(text("select 1"))
            checks.update(await app_role_state(session))
            row = (
                await session.execute(
                    text("select incarnation_id, dispatch_enabled from control.cluster_meta where id")
                )
            ).first()
        checks["database"] = True
        checks["incarnation_id"] = str(row[0]) if row else None
        checks["dispatch_enabled"] = bool(row[1]) if row else None

        # D3-0：登录角色若是超级用户/BYPASSRLS，RLS 全部失效，必须判为未就绪。
        if checks.get("privileged") or not checks.get("member"):
            return {"ready": False, "reason": "rls_bypass_risk", "checks": checks}
        expected = settings.expected_incarnation
        if expected and row and str(row[0]) != expected:
            return {"ready": False, "reason": "incarnation_mismatch", "checks": checks}
    except Exception as exc:  # 启动早期 DB 不可用是正常态，不抛 500
        return {"ready": False, "reason": type(exc).__name__, "checks": checks}
    return {"ready": True, "checks": checks}
