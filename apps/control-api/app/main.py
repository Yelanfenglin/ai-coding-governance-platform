from __future__ import annotations

from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Response
from sqlalchemy import text

from .db import SessionLocal, app_role_state, engine, set_app_role
from .dispatch_gate import evaluate_dispatch_gate
from .registry import registry
from .routes.admin import router as admin_router
from .routes.analytics import router as analytics_router
from .routes.approvals import decide_router as approvals_decide_router
from .routes.approvals import ticket_router as approvals_ticket_router
from .routes.artifacts import router as artifacts_router
from .routes.auth import router as auth_router
from .routes.automation import rule_router as automation_rule_router
from .routes.automation import trigger_router as automation_trigger_router
from .routes.conversations import router as conversations_router
from .routes.devices import pair_router as devices_pair_router
from .routes.devices import router as devices_router
from .routes.dispatch import router as dispatch_router
from .routes.events import router as events_router
from .routes.git_webhooks import team_router as git_integrations_router
from .routes.git_webhooks import webhook_router as git_webhook_router
from .routes.projects import router as projects_router
from .routes.team_admin import router as team_admin_router
from .routes.teams import router as teams_router
from .routes.tickets import item_router as tickets_item_router
from .routes.tickets import list_router as tickets_list_router
from .settings import settings
from .startup_checks import assert_secure_configuration
from .telemetry import HTTPMetricsMiddleware, api_metrics
from .ws import router as ws_router


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # 占位密钥/口令默认 fail-closed；本地 compose 显式允许，生产必须注入真实 secret。
    assert_secure_configuration(
        prompt_key=settings.prompt_key,
        app_database_url=settings.app_database_url,
        allow_insecure=settings.allow_insecure_defaults,
    )
    await registry.start(settings.device_routing_redis_url, settings.device_routing_namespace)
    yield
    # 正常入口 app.run 在 Uvicorn 关 WS 前排空；这里保留幂等清理。
    with suppress(Exception):
        await registry.drain()
    await engine.dispose()
    await registry.stop()


app = FastAPI(title="Control API", version="0.1.0", lifespan=lifespan)
app.add_middleware(HTTPMetricsMiddleware)
app.add_api_route("/metrics", api_metrics, include_in_schema=False)
app.include_router(auth_router)
app.include_router(admin_router)
app.include_router(artifacts_router)
app.include_router(teams_router)
app.include_router(team_admin_router)
app.include_router(projects_router)
app.include_router(conversations_router)
app.include_router(devices_router)
app.include_router(devices_pair_router)
app.include_router(dispatch_router)
app.include_router(tickets_list_router)
app.include_router(tickets_item_router)
app.include_router(approvals_ticket_router)
app.include_router(approvals_decide_router)
app.include_router(automation_rule_router)
app.include_router(automation_trigger_router)
app.include_router(events_router)
app.include_router(git_integrations_router)
app.include_router(git_webhook_router)
app.include_router(ws_router)
app.include_router(analytics_router)


@app.get("/health/live")
async def live() -> dict[str, object]:
    return {"status": "ok", "service": "control-api"}


@app.get("/health/ready")
async def ready(response: Response) -> dict[str, object]:
    # HTTP 探针只看状态码；所有未就绪分支必须返回 503。
    response.status_code = 503
    checks: dict[str, object] = {"database": False}
    try:
        if registry.draining:
            return {"ready": False, "reason": "server_draining", "checks": checks}
        checks["device_routing"] = await registry.routing_ready()
        if not checks["device_routing"]:
            return {"ready": False, "reason": "device_routing_unavailable", "checks": checks}
        async with SessionLocal() as session:
            await set_app_role(session)
            await session.execute(text("select 1"))
            checks.update(await app_role_state(session))
            row = (
                await session.execute(
                    text(
                        "select incarnation_id, dispatch_enabled, draining "
                        "from control.cluster_meta where id"
                    )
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
        # 滚动发布 drain 期间必须被摘流量：不再接新派工，也不再报 ready。
        if row and len(row) > 2 and bool(row[2]):
            return {"ready": False, "reason": "draining", "checks": checks}
        expected = settings.expected_incarnation
        if expected and row and str(row[0]) != expected:
            return {"ready": False, "reason": "incarnation_mismatch", "checks": checks}
    except Exception as exc:  # 启动早期 DB 不可用是正常态，不抛 500
        return {"ready": False, "reason": type(exc).__name__, "checks": checks}
    response.status_code = 200
    return {"ready": True, "checks": checks}
