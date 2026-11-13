from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import text

from .db import SessionLocal, app_role_state, engine, set_app_role
from .dispatch_gate import evaluate_dispatch_gate
from .routes.artifacts import router as artifacts_router
from .routes.auth import router as auth_router
from .routes.conversations import router as conversations_router
from .routes.devices import pair_router as devices_pair_router
from .routes.devices import router as devices_router
from .routes.dispatch import router as dispatch_router
from .routes.events import router as events_router
from .routes.projects import router as projects_router
from .routes.teams import router as teams_router
from .routes.tickets import item_router as tickets_item_router
from .routes.tickets import list_router as tickets_list_router
from .settings import settings
from .ws import router as ws_router


@asynccontextmanager
async def lifespan(_app: FastAPI):
    yield
    await engine.dispose()


app = FastAPI(title="Control API", version="0.1.0", lifespan=lifespan)
app.include_router(auth_router)
app.include_router(artifacts_router)
app.include_router(teams_router)
app.include_router(projects_router)
app.include_router(conversations_router)
app.include_router(devices_router)
app.include_router(devices_pair_router)
app.include_router(dispatch_router)
app.include_router(tickets_list_router)
app.include_router(tickets_item_router)
app.include_router(events_router)
app.include_router(ws_router)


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
            # 门禁状态必须可见：否则「容器 healthy、派工却全被拒」会成为运维盲区。
            # 不改变 ready 语义——D6 接 offer/claim 之前不派工，容器仍应就绪。
            gate = await evaluate_dispatch_gate(session)
            checks["dispatch_gate"] = {"allowed": gate.allowed, "reason": gate.reason}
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
