"""daemon 的 WSS 客户端（D6-2 / A0b）。

状态机：connect → challenge → hello(PoP) → hello_ack → heartbeat → 收帧循环。

可靠性约束：
- 每个请求带唯一 `request_id`，响应必须带相同 ID 且类型匹配；迟到帧不会串台；
- final / cancel_ack 先写独立 control outbox，收到 ack 才删除，重连自动补发；
- 同一 assignment 并发 offer 只执行一次；
- 工作区快照和执行入口都使用启动时固化的 canonical 路径。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import secrets
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, is_dataclass
from typing import Any

import websockets
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .config import DaemonConfig
from .diff import collect_diff, snapshot
from .executor import ArgsFactory, Runner, execute_offer
from .journal import Journal
from .protocol import CLIENT_CAPABILITIES, PROTOCOL_VERSION
from .workspace_guard import WorkspaceGuard

MAX_BACKOFF_SECONDS = 30.0
REQUEST_TIMEOUT_SECONDS = 30.0

ACK_TYPES = frozenset(
    {"claim_ack", "ack_ack", "final_ack", "cancel_ack", "artifact_ack", "error"}
)
EXPECTED_RESPONSES: dict[str, frozenset[str]] = {
    "claim": frozenset({"claim_ack", "error"}),
    "ack": frozenset({"ack_ack", "error"}),
    "artifact.upload": frozenset({"artifact_ack", "error"}),
    "assignment.final": frozenset({"final_ack", "error"}),
    "cancel_ack": frozenset({"cancel_ack", "error"}),
}


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(text: str) -> bytes:
    return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)


@dataclass
class _PendingRequest:
    future: asyncio.Future[dict[str, Any]]
    expected: frozenset[str]
    assignment_id: str


class DeviceClient:
    def __init__(
        self,
        config: DaemonConfig,
        journal: Journal,
        *,
        runner: Runner,
        args_factory: ArgsFactory,
        connect: Callable[..., Any] | None = None,
    ) -> None:
        self.config = config
        self.journal = journal
        # 启动时固化 canonical 工作区；身份不匹配时后续 offer 一律拒绝执行。
        self._workspace_guard = WorkspaceGuard(config.workspace, config.device_id)
        self._runner = runner
        self._args_factory = args_factory
        self._connect = connect or websockets.connect
        self._send_lock = asyncio.Lock()
        self._pending: dict[str, _PendingRequest] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._inflight: set[str] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._heartbeat_interval = 20.0
        self.hello_ack: dict[str, Any] | None = None
        self.negotiated_protocol_version = PROTOCOL_VERSION
        # A0b drain：goaway 到达后停止接新 offer，等在途任务收口再重连。
        self._goaway = asyncio.Event()
        self._goaway_info: dict[str, Any] = {}
        self._draining = False
        self._reconnect_delay = 0.0

    # -- 生命周期 -------------------------------------------------------
    async def run_forever(self) -> None:
        backoff = 1.0
        while True:
            try:
                await self.run_session()
                delay = max(backoff, self._reconnect_delay)
                self._reconnect_delay = 0.0
                await asyncio.sleep(delay)
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 断线重连不该打死进程
                await asyncio.sleep(max(backoff, self._reconnect_delay))
                self._reconnect_delay = 0.0
                backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)

    async def run_session(self) -> None:
        async with self._connect(self.config.ws_url) as ws:
            self._goaway = asyncio.Event()
            self._goaway_info = {}
            self._draining = False
            await self._handshake(ws)
            heartbeat = asyncio.create_task(self._heartbeat_loop(ws))
            receiver = asyncio.create_task(self._receive_loop(ws))
            drain_watcher = asyncio.create_task(self._drain_on_goaway(ws, receiver))
            try:
                await self._flush_outbox(ws)
                await asyncio.wait(
                    {receiver, drain_watcher}, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                heartbeat.cancel()
                receiver.cancel()
                drain_watcher.cancel()
                # A broken transport makes receiver raise as well. Its exception
                # must not skip cancellation and cleanup of local execution.
                await asyncio.gather(heartbeat, receiver, drain_watcher, return_exceptions=True)
                in_flight = list(self._tasks)
                for task in in_flight:
                    task.cancel()
                await asyncio.gather(*in_flight, return_exceptions=True)

    async def _drain_on_goaway(self, ws: Any, receiver: asyncio.Task) -> None:
        """goaway：停止接新 offer -> 等在途任务收口 -> 主动关连接 -> 重连。"""
        await self._goaway.wait()
        self._draining = True
        info = self._goaway_info
        self._reconnect_delay = max(
            0.5, float(info.get("reconnect_after_ms", 1000)) / 1000.0
        )
        in_flight = [task for task in list(self._tasks) if not task.done()]
        if in_flight:
            _done, pending = await asyncio.wait(
                in_flight, timeout=float(info.get("drain_timeout_seconds", 30))
            )
            for task in pending:
                task.cancel()
        with contextlib.suppress(Exception):
            await ws.close(code=4000, reason="goaway acknowledged")
        receiver.cancel()

    # -- 握手 / 心跳 ----------------------------------------------------
    async def _handshake(self, ws: Any) -> dict[str, Any]:
        challenge = json.loads(await ws.recv())
        if challenge.get("type") != "challenge":
            raise RuntimeError("expected challenge frame")
        client_nonce = _b64url(secrets.token_bytes(32))
        payload = (
            _b64url_decode(challenge["server_nonce"])
            + _b64url_decode(client_nonce)
            + uuid.UUID(self.config.device_id).bytes
        )
        key = Ed25519PrivateKey.from_private_bytes(self.config.private_key)
        await self._send(ws, {
            "type": "hello",
            "device_id": self.config.device_id,
            "client_nonce": client_nonce,
            "signature": _b64url(key.sign(payload)),
            "protocol_version": PROTOCOL_VERSION,
            "capabilities": list(CLIENT_CAPABILITIES),
        })
        ack = json.loads(await ws.recv())
        if ack.get("type") == "goaway":
            self._goaway_info = ack
            self._reconnect_delay = max(
                0.5, float(ack.get("reconnect_after_ms", 1000)) / 1000.0
            )
            raise RuntimeError(f"server is draining: {ack.get('reason')}")
        if ack.get("type") != "hello_ack":
            raise RuntimeError(f"handshake rejected: {ack}")
        if "protocol_version" in ack:
            server_version = int(ack["protocol_version"])
            min_supported = int(ack.get("min_supported_protocol_version") or 1)
            if not min_supported <= PROTOCOL_VERSION <= server_version:
                raise RuntimeError(
                    f"protocol incompatibility: client={PROTOCOL_VERSION}, "
                    f"server={server_version}, min_supported={min_supported}"
                )
            self.negotiated_protocol_version = int(
                ack.get("negotiated_protocol_version") or PROTOCOL_VERSION
            )
        else:
            self.negotiated_protocol_version = 1
        self._heartbeat_interval = float(ack.get("heartbeat_interval") or 20)
        self.hello_ack = ack
        return ack

    async def _heartbeat_loop(self, ws: Any) -> None:
        while True:
            await asyncio.sleep(self._heartbeat_interval)
            await self._send(ws, {"type": "heartbeat"})

    # -- 收帧 -----------------------------------------------------------
    async def _receive_loop(self, ws: Any) -> None:
        async for raw in ws:
            try:
                message = json.loads(raw)
            except (TypeError, ValueError):
                continue
            kind = message.get("type")
            if kind == "goaway":
                # 收帧即停接单，不能等 watcher 调度后才设置（下一帧可能已经是 offer）。
                self._draining = True
                self._goaway_info = message
                self._goaway.set()
            elif kind == "offer":
                assignment_id = str(message.get("assignment_id") or "")
                if not self._draining and assignment_id not in self._inflight:
                    self._spawn(self._handle_offer(ws, message))
            elif kind == "cancel.request":
                self._spawn(self._handle_cancel(ws, message))
            elif kind in ACK_TYPES:
                self._resolve_response(message)

    def _resolve_response(self, message: dict[str, Any]) -> None:
        kind = str(message.get("type") or "")
        request_id = str(message.get("request_id") or "")
        assignment_id = str(message.get("assignment_id") or "")
        pending = self._pending.get(request_id) if request_id else None
        if pending is not None and kind in pending.expected:
            self._pending.pop(request_id, None)
            if not pending.future.done():
                pending.future.set_result(message)
            return
        if request_id:
            # 迟到、重复或伪造的 request_id 一律忽略，不让它串到当前请求。
            return
        # 兼容不回显 request_id 的 v1 服务端：只按 assignment_id + 期望帧类型匹配。
        for key, candidate in list(self._pending.items()):
            if candidate.assignment_id == assignment_id and kind in candidate.expected:
                self._pending.pop(key, None)
                if not candidate.future.done():
                    candidate.future.set_result(message)
                return

    def _spawn(self, coro: Awaitable[None]) -> None:
        task = asyncio.create_task(coro)  # type: ignore[arg-type]
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # -- offer 处理 -----------------------------------------------------
    async def _handle_offer(self, ws: Any, offer: dict[str, Any]) -> None:
        assignment_id = str(offer["assignment_id"])
        if assignment_id in self._inflight:
            return
        epoch = int(offer.get("lease_epoch", 1))
        self.journal.record_offer(offer)
        existing = self.journal.load(assignment_id) or {}
        if existing.get("state") in ("finished", "failed", "cancelled"):
            return
        self._inflight.add(assignment_id)
        cancel_event = asyncio.Event()
        self._cancel_events[assignment_id] = cancel_event
        try:
            claim = await self._request(
                ws,
                {"type": "claim", "assignment_id": assignment_id, "lease_epoch": epoch},
                assignment_id,
            )
            if claim.get("type") != "claim_ack":
                return
            self.journal.mark(assignment_id, "claimed")

            events: list[dict[str, Any]] = []
            problems: list[str] = []
            workspace = self._workspace_guard.canonical
            exclude = (
                self.journal.assignment_dir,
                self.journal.outbox_dir,
                self.journal.control_dir,
                self.journal.root / "state",
            )
            canonical_offer = {**offer, "workspace": str(workspace)}

            if not self._workspace_guard.matches(offer.get("workspace_identity_hash")):
                problems.append("workspace_identity_mismatch")
                succeeded = False
            else:
                def sink(event: object) -> None:
                    sequence = len(events) + 1
                    payload = ({"type": type(event).__name__, **asdict(event)}
                               if is_dataclass(event) and not isinstance(event, type) else
                               event if isinstance(event, dict) else {"event": str(event)})
                    record = {
                        "event_id": str(uuid.uuid4()),
                        "sequence": sequence,
                        "source_sequence": sequence,
                        "type": "daemon.event",
                        "payload": payload,
                    }
                    events.append(record)
                    self.journal.enqueue_event(assignment_id, record)

                before = snapshot(workspace, exclude=exclude)
                try:
                    result = await execute_offer(
                        self.journal,
                        canonical_offer,
                        args_factory=self._args_factory,
                        runner=self._runner,
                        cancel_event=cancel_event,
                        event_sink=sink,
                        already_recorded=True,
                    )
                    succeeded = result.get("status") == "finished"
                except Exception:  # noqa: BLE001 - 执行异常也要走 final
                    succeeded = False

                if not self._workspace_guard.verify_unchanged():
                    problems.append("workspace_changed_during_execution")
                    succeeded = False

                # 执行结果先可靠落盘：在任何网络交付（diff/events/final）之前把终态写入
                # control outbox。上传/回传期间连接断开也不会丢终态；succeeded 先按保守
                # 值 false 落盘，交付全部成功后再覆盖为真实结果。
                if cancel_event.is_set():
                    self._queue_cancel(assignment_id, epoch)
                else:
                    self.journal.enqueue_control(
                        assignment_id,
                        "final",
                        {
                            "type": "assignment.final",
                            "assignment_id": assignment_id,
                            "lease_epoch": epoch,
                            "succeeded": False,
                            "summary": {
                                "problems": (problems or []) + ["delivery_pending"],
                            },
                        },
                    )

                if "workspace_changed_during_execution" not in problems:
                    diff_text = collect_diff(before, snapshot(workspace, exclude=exclude))
                    if diff_text:
                        upload_request_id = uuid.uuid4().hex
                        uploaded = await self._upload_diff(
                            ws, assignment_id, epoch, diff_text, upload_request_id
                        )
                        if uploaded.get("type") != "artifact_ack" or uploaded.get("ok") is False:
                            uploaded = await self._upload_diff(
                                ws, assignment_id, epoch, diff_text, upload_request_id
                            )
                        if uploaded.get("type") != "artifact_ack" or uploaded.get("ok") is False:
                            problems.append("artifact_upload_failed")

                if events and not await self._send_events(ws, assignment_id, epoch, events):
                    problems.append("event_ack_failed")
                if problems:
                    succeeded = False

            if cancel_event.is_set():
                frame = self._queue_cancel(assignment_id, epoch)
                await self._send_control(ws, assignment_id, "cancel", frame)
                return

            frame = {
                "type": "assignment.final",
                "assignment_id": assignment_id,
                "lease_epoch": epoch,
                "succeeded": succeeded,
                "summary": {"problems": problems} if problems else None,
            }
            self.journal.enqueue_control(assignment_id, "final", frame)
            await self._send_control(ws, assignment_id, "final", frame)
        except asyncio.CancelledError:
            # Session shutdown has awaited the runner's cleanup. Persist that local
            # execution stopped so reconnect can finish final/cancel acknowledgement.
            record = self.journal.load(assignment_id) or {}
            if record.get("state") in ("claimed", "running"):
                self.journal.mark(assignment_id, "failed", error="session_interrupted")
                if cancel_event.is_set():
                    self._queue_cancel(assignment_id, epoch)
                else:
                    self.journal.enqueue_control(assignment_id, "final", {
                        "type": "assignment.final", "assignment_id": assignment_id,
                        "lease_epoch": epoch, "succeeded": False,
                        "summary": {"problems": ["session_interrupted"]},
                    })
            raise
        finally:
            self._cancel_events.pop(assignment_id, None)
            self._inflight.discard(assignment_id)

    def _queue_cancel(self, assignment_id: str, epoch: int) -> dict[str, Any]:
        self.journal.ack_control(assignment_id, "final")
        frame = {
            "type": "cancel_ack", "assignment_id": assignment_id, "lease_epoch": epoch,
        }
        self.journal.enqueue_control(assignment_id, "cancel", frame)
        return frame

    async def _handle_cancel(self, ws: Any, message: dict[str, Any]) -> None:
        assignment_id = str(message.get("assignment_id") or "")
        record = self.journal.load(assignment_id)
        if not record or int(message.get("lease_epoch", 1)) != int(record.get("lease_epoch", 1)):
            return
        event = self._cancel_events.get(assignment_id)
        if event is not None:
            event.set()
        elif record.get("state") in ("finished", "failed", "cancelled"):
            frame = self._queue_cancel(assignment_id, int(record.get("lease_epoch", 1)))
            await self._send_control(ws, assignment_id, "cancel", frame)

    async def _send_control(
        self, ws: Any, assignment_id: str, kind: str, frame: dict[str, Any]
    ) -> bool:
        ack = await self._request(ws, frame, assignment_id)
        expected = "cancel_ack" if kind == "cancel" else "final_ack"
        if ack.get("type") != expected or ack.get("ok") is False:
            return False
        self.journal.ack_control(assignment_id, kind)
        if kind == "cancel":
            self.journal.mark(assignment_id, "cancelled")
        else:
            state = "finished" if bool(frame.get("succeeded")) else "failed"
            self.journal.mark(assignment_id, state)
        return True

    async def _upload_diff(
        self, ws: Any, assignment_id: str, epoch: int, diff_text: str, client_request_id: str
    ) -> dict[str, Any]:
        content = diff_text.encode("utf-8")
        return await self._request(
            ws,
            {
                "type": "artifact.upload",
                "assignment_id": assignment_id,
                "lease_epoch": epoch,
                "client_request_id": client_request_id,
                "kind": "diff",
                "content_class": "sensitive",
                "content": diff_text,
                "sha256": hashlib.sha256(content).hexdigest(),
                "size_bytes": len(content),
            },
            assignment_id,
        )

    async def _send_events(
        self, ws: Any, assignment_id: str, epoch: int, events: list[dict[str, Any]]
    ) -> bool:
        ack = await self._request(
            ws,
            {"type": "ack", "assignment_id": assignment_id, "lease_epoch": epoch,
             "events": events},
            assignment_id,
        )
        if ack.get("type") != "ack_ack":
            return False
        for event in events:
            self.journal.ack_event(assignment_id, int(event["sequence"]))
        return True

    async def _flush_outbox(self, ws: Any) -> None:
        """重连后先补事件，再补 final/cancel_ack；两者都以服务端 ack 为准。

        事件补发必须扫描 outbox 全量（含终态 assignment）：执行结束后 journal 已是
        finished/failed，只看 `pending()` 会漏掉「事件未 ack 但 final 已发」的情况。
        先发事件再发 final，保证服务端在 assignment 仍活跃时接收事件。
        """
        for assignment_id in self.journal.outbox_assignments():
            events = self.journal.pending_events(assignment_id)
            if not events:
                continue
            record = self.journal.load(assignment_id) or {}
            epoch = int(record.get("lease_epoch") or events[0].get("lease_epoch") or 1)
            await self._send_events(ws, assignment_id, epoch, events)
        for assignment_id, kind, frame in self.journal.pending_controls():
            await self._send_control(ws, assignment_id, kind, frame)

    # -- 发送 / 请求 ----------------------------------------------------
    async def _send(self, ws: Any, payload: dict[str, Any]) -> None:
        async with self._send_lock:
            await ws.send(json.dumps(payload))

    async def _request(
        self, ws: Any, payload: dict[str, Any], key: str
    ) -> dict[str, Any]:
        request_id = uuid.uuid4().hex
        frame = {**payload, "request_id": request_id}
        expected = EXPECTED_RESPONSES.get(
            str(payload.get("type") or ""), ACK_TYPES
        )
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = _PendingRequest(future, expected, key)
        try:
            await self._send(ws, frame)
            return await asyncio.wait_for(future, timeout=REQUEST_TIMEOUT_SECONDS)
        except TimeoutError:
            return {"type": "error", "code": 4408, "detail": "no response"}
        finally:
            self._pending.pop(request_id, None)
