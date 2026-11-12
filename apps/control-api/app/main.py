from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import text

from .db import SessionLocal, engine
from .settings import settings


@asynccontextmanager
async def lifespan(_app: FastAPI):
    yield
    await engine.dispose()


app = FastAPI(title="Control API", version="0.1.0", lifespan=lifespan)


@app.get("/health/live")
async def live() -> dict[str, object]:
    return {"status": "ok", "service": "control-api"}


@app.get("/health/ready")
async def ready() -> dict[str, object]:
    checks: dict[str, object] = {"database": False}
    try:
        async with SessionLocal() as session:
            await session.execute(text("select 1"))
            row = (
                await session.execute(
                    text("select incarnation_id, dispatch_enabled from control.cluster_meta where id")
                )
            ).first()
        checks["database"] = True
        checks["incarnation_id"] = str(row[0]) if row else None
        checks["dispatch_enabled"] = bool(row[1]) if row else None
        expected = settings.expected_incarnation
        if expected and row and str(row[0]) != expected:
            return {"ready": False, "reason": "incarnation_mismatch", "checks": checks}
    except Exception as exc:  # 启动早期 DB 不可用是正常态，不抛 500
        return {"ready": False, "reason": type(exc).__name__, "checks": checks}
    return {"ready": True, "checks": checks}
