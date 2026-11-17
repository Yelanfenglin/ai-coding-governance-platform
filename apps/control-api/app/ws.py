"""设备 WSS 端点：challenge -> hello(PoP) -> hello_ack -> heartbeat（D5-2）。

帧序：
    server: {"type":"challenge","server_nonce":...,"expires_in":10}
    client: {"type":"hello","device_id":...,"client_nonce":...,"signature":...}
    server: {"type":"hello_ack", ...} | close(4401/4403/4408)

关闭码：4401 认证失败、4403 设备未配对/已撤销/无授权、4408 超时、4001 被新连接替换。
offer/claim/ack 留给 D5-3；这里对未知帧回 error 但不断连，便于后续协议扩展。
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from redis.exceptions import RedisError
from sqlalchemy import text

from .artifact_store import store_artifact
from .db import SessionLocal, set_app_role
from .dispatch_service import (
    ack_events,
    cancel_ack,
    claim_assignment,
    finalize_assignment,
    pending_cancels,
    pending_offers,
    renew_execution_leases,
)
from .pop import (
    CONNECT_TIMEOUT_SECONDS,
    NONCE_TTL_SECONDS,
    consume_server_nonce,
    issue_server_nonce,
    signing_payload,
    verify_signature,
)
from .protocol import (
    CAPABILITIES,
    CLOSE_PROTOCOL,
    MIN_SUPPORTED_PROTOCOL_VERSION,
    PROTOCOL_VERSION,
    negotiate,
)
from .registry import registry

router = APIRouter()
logger = logging.getLogger(__name__)

CLOSE_AUTH = 4401
CLOSE_DEVICE = 4403
CLOSE_TIMEOUT = 4408
CLOSE_GOAWAY = 4010
HEARTBEAT_INTERVAL_SECONDS = 20
HEARTBEAT_TIMEOUT_SECONDS = HEARTBEAT_INTERVAL_SECONDS * 3


async def _close(ws: WebSocket, code: int, reason: str) -> None:
    with suppress(Exception):
        await ws.close(code=code, reason=reason)


async def _load_device(session: Any, device_id: str) -> tuple[str, str] | None:
    row = (
        await session.execute(
            text("select public_key, status from control.devices where id = :d"),
            {"d": device_id},
        )
    ).first()
    return (str(row[0]), str(row[1])) if row else None


async def _has_active_grant(session: Any, device_id: str) -> bool:
    row = (
        await session.execute(
            text(
                "select 1 from control.device_team_grants "
                "where device_id = :d and status = 'active' limit 1"
            ),
            {"d": device_id},
        )
    ).first()
    return row is not None


def _request_id(message: dict[str, Any]) -> str:
    """Echoed on every ack/error frame so the daemon can correlate requests."""
    return str(message.get("request_id") or "")


@router.websocket("/ws/devices")
async def device_socket(ws: WebSocket) -> None:
    await ws.accept()
    nonce = issue_server_nonce()
    await ws.send_json(
        {"type": "challenge", "server_nonce": nonce, "expires_in": NONCE_TTL_SECONDS}
    )

    device_id: str | None = None
    try:
        try:
            hello = await asyncio.wait_for(
                ws.receive_json(), timeout=CONNECT_TIMEOUT_SECONDS
            )
        except (TimeoutError, WebSocketDisconnect):
            await _close(ws, CLOSE_TIMEOUT, "no hello before connect timeout")
            return

        # nonce 必须先消费：无论后续字段/签名是否合法，都不允许同一条 challenge 重试。
        if not consume_server_nonce(nonce):
            await _close(ws, CLOSE_AUTH, "invalid or expired server nonce")
            return
        if not isinstance(hello, dict) or hello.get("type") != "hello":
            await _close(ws, CLOSE_AUTH, "expected hello frame")
            return

        device_id = str(hello.get("device_id") or "")
        client_nonce = str(hello.get("client_nonce") or "")
        signature = str(hello.get("signature") or "")
        try:
            payload = signing_payload(nonce, client_nonce, device_id)
        except (ValueError, KeyError):
            await _close(ws, CLOSE_AUTH, "malformed hello payload")
            return

        async with SessionLocal() as session:
            await set_app_role(session)
            device = await _load_device(session, device_id)
            if device is None or device[1] != "active":
                await _close(ws, CLOSE_DEVICE, "device not paired or not active")
                return
            if not verify_signature(device[0], payload, signature):
                await _close(ws, CLOSE_AUTH, "signature verification failed")
                return
            if not await _has_active_grant(session, device_id):
                await _close(ws, CLOSE_DEVICE, "device has no active team grant")
                return
            # N-1 兼容：不带 protocol_version 的老 daemon 按 min_supported 接受；
            # 过老/过新/非法值必须在 PoP 验签之后拒绝，避免未认证探测。
            negotiated, reject = negotiate(hello.get("protocol_version"))
            if reject:
                await _close(ws, CLOSE_PROTOCOL, reject)
                return
            meta = (
                await session.execute(
                    text(
                        "select deployment_generation, incarnation_id, dispatch_enabled, "
                        "       draining from control.cluster_meta where id"
                    )
                )
            ).first()

        # 滚动发布期间拒绝新连接：PoP 验签之后才回 goaway，避免未认证探测。
        # 老测试 stub 只给三列，len 保护避免 IndexError。
        if registry.draining or (meta and len(meta) > 3 and bool(meta[3])):
            await ws.send_json(
                {"type": "goaway", "reason": "server_draining",
                 "reconnect_after_ms": 1000, "drain_timeout_seconds": 30,
                 "deployment_generation": int(meta[0])}
            )
            await _close(ws, CLOSE_GOAWAY, "server is draining")
            return

        await registry.register(device_id, ws)

        async def send(payload: dict[str, Any]) -> None:
            # 与 HTTP 路由（dispatch/cancel）的推送共用同一把连接锁，避免帧交错。
            if not await registry.send(str(device_id), payload, websocket=ws):
                await _close(ws, 4001, "connection replaced or routing unavailable")
                raise WebSocketDisconnect(code=4001)

        async def error(message: dict[str, Any], result: dict[str, Any]) -> None:
            # daemon 用 request_id + assignment_id 关联响应；缺任何一个都可能
            # 让明确失败退化成 30 秒超时或串到下一个请求。
            await send(
                {"type": "error",
                 "request_id": _request_id(message),
                 "assignment_id": str(message.get("assignment_id") or ""),
                 "code": result.get("code"), "detail": result.get("detail")}
            )

        await send(
            {
                "type": "hello_ack",
                "device_id": device_id,
                "deployment_generation": int(meta[0]) if meta else None,
                "incarnation_id": str(meta[1]) if meta else None,
                "dispatch_enabled": bool(meta[2]) if meta else None,
                "protocol_version": PROTOCOL_VERSION,
                "min_supported_protocol_version": MIN_SUPPORTED_PROTOCOL_VERSION,
                "negotiated_protocol_version": negotiated,
                "heartbeat_interval": HEARTBEAT_INTERVAL_SECONDS,
                "capabilities": list(CAPABILITIES),
            }
        )

        # 重连补偿：按 device 重发未过期的 offer（同一 command_key，daemon 去重）。
        async with SessionLocal() as session:
            await set_app_role(session)
            for offer in await pending_offers(session, device_id=device_id):
                await send(offer)
            # 离线取消也要补发；daemon 收到后回 cancel_ack 收口。
            for cancel in await pending_cancels(session, device_id=device_id):
                await send(cancel)

        while True:
            try:
                message = await asyncio.wait_for(
                    ws.receive_json(), timeout=HEARTBEAT_TIMEOUT_SECONDS
                )
            except TimeoutError:
                await _close(ws, CLOSE_TIMEOUT, "heartbeat timeout")
                return
            if not isinstance(message, dict):
                continue
            if not await registry.renew(str(device_id), ws):
                await _close(ws, 4001, "connection replaced or expired")
                return
            kind = message.get("type")
            if kind == "heartbeat":
                # 先续租再回 ack：ack 代表「本次心跳已生效」，客户端收到 ack 后
                # 立即读租约必须看到已延长，否则长任务仍可能被 reconcile 误判失联。
                with suppress(Exception):
                    async with SessionLocal() as hb_session:
                        await set_app_role(hb_session)
                        await renew_execution_leases(hb_session, device_id=device_id)
                await send(
                    {"type": "heartbeat_ack", "server_time": datetime.now(UTC).isoformat()}
                )
            elif kind == "claim":
                try:
                    async with SessionLocal() as session:
                        await set_app_role(session)
                        result = await claim_assignment(
                            session,
                            device_id=device_id,
                            assignment_id=str(message.get("assignment_id") or ""),
                            lease_epoch=int(message.get("lease_epoch") or 0),
                        )
                except (ValueError, TypeError):
                    result = {"ok": False, "code": 4400, "detail": "malformed claim"}
                if result.get("ok"):
                    await send({"type": "claim_ack",
                                "request_id": _request_id(message),
                                "assignment_id": str(message.get("assignment_id") or ""),
                                **result})
                else:
                    await error(message, result)
            elif kind == "ack":
                events = message.get("events")
                try:
                    async with SessionLocal() as session:
                        await set_app_role(session)
                        result = await ack_events(
                            session,
                            device_id=device_id,
                            assignment_id=str(message.get("assignment_id") or ""),
                            lease_epoch=int(message.get("lease_epoch") or 0),
                            events=events if isinstance(events, list) else [],
                        )
                except (ValueError, TypeError):
                    result = {"ok": False, "code": 4400, "detail": "malformed ack"}
                except Exception:  # noqa: BLE001 - 重发撞唯一约束也必须回帧，不能断 WSS
                    logger.exception("ack failed")
                    result = {"ok": False, "code": 4500, "detail": "ack failed"}
                if result.get("ok"):
                    await send(
                        {"type": "ack_ack",
                         "request_id": _request_id(message),
                         "assignment_id": str(message.get("assignment_id") or ""),
                         "ticket_sequences": result["ticket_sequences"]}
                    )
                else:
                    await error(message, result)
            elif kind == "cancel_ack":
                try:
                    async with SessionLocal() as session:
                        await set_app_role(session)
                        result = await cancel_ack(
                            session,
                            device_id=device_id,
                            assignment_id=str(message.get("assignment_id") or ""),
                            lease_epoch=int(message.get("lease_epoch") or 0),
                        )
                except (ValueError, TypeError):
                    result = {"ok": False, "code": 4400, "detail": "malformed cancel_ack"}
                if result.get("ok"):
                    # daemon 按 assignment_id resolve future，缺了它会一直等到超时。
                    await send({"type": "cancel_ack",
                                "request_id": _request_id(message),
                                "assignment_id": str(message.get("assignment_id") or ""),
                                **result})
                else:
                    await error(message, result)
            elif kind == "artifact.upload":
                try:
                    async with SessionLocal() as session:
                        await set_app_role(session)
                        result = await store_artifact(
                            session,
                            device_id=device_id,
                            assignment_id=str(message.get("assignment_id") or ""),
                            lease_epoch=int(message.get("lease_epoch") or 0),
                            kind=str(message.get("kind") or "diff"),
                            content_class=str(message.get("content_class") or "sensitive"),
                            content=str(message.get("content") or ""),
                            sha256=str(message.get("sha256") or ""),
                            size_bytes=int(message.get("size_bytes") or 0),
                            client_request_id=(
                                str(message.get("client_request_id"))
                                if message.get("client_request_id")
                                else None
                            ),
                        )
                except (ValueError, TypeError):
                    result = {"ok": False, "code": 4400,
                              "detail": "malformed artifact.upload"}
                except Exception:  # noqa: BLE001 - 上传失败必须回帧，不能打断 WSS 连接
                    logger.exception("artifact.upload failed")
                    result = {"ok": False, "code": 4500,
                              "detail": "artifact upload failed"}
                if result.get("ok"):
                    await send({"type": "artifact_ack",
                                "request_id": _request_id(message),
                                "assignment_id": str(message.get("assignment_id") or ""),
                                "client_request_id": message.get("client_request_id"),
                                **result})
                else:
                    await error(message, result)
            elif kind == "assignment.final":
                try:
                    async with SessionLocal() as session:
                        await set_app_role(session)
                        result = await finalize_assignment(
                            session,
                            device_id=device_id,
                            assignment_id=str(message.get("assignment_id") or ""),
                            lease_epoch=int(message.get("lease_epoch") or 0),
                            succeeded=bool(message.get("succeeded")),
                            summary=message.get("summary")
                            if isinstance(message.get("summary"), dict) else None,
                        )
                except (ValueError, TypeError):
                    result = {"ok": False, "code": 4400,
                              "detail": "malformed assignment.final"}
                except Exception:  # noqa: BLE001 - 终态帧失败必须回帧，不能断 WSS
                    logger.exception("assignment.final failed")
                    result = {"ok": False, "code": 4500,
                              "detail": "assignment final failed"}
                if result.get("ok"):
                    await send({"type": "final_ack",
                                "request_id": _request_id(message),
                                "assignment_id": str(message.get("assignment_id") or ""),
                                **result})
                else:
                    await error(message, result)
            elif kind == "hello":
                # 同一连接的 challenge 已消费，重复 hello 必须拒绝。
                await _close(ws, CLOSE_AUTH, "server nonce already consumed")
                return
            else:
                await error(message, {"code": 4400, "detail": "unsupported frame type"})
    except WebSocketDisconnect:
        pass
    except (RedisError, ConnectionError):
        await _close(ws, 1013, "device routing unavailable")
    finally:
        if device_id is not None:
            await registry.unregister(device_id, ws)
