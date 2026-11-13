"""daemon 的 WSS 客户端（D6-2）。

状态机：connect → challenge → hello(PoP) → hello_ack → heartbeat 任务 → 收帧循环。

offer 的严格顺序（不可调换）：
    record_offer(fsync) → claim → execute(run_once) → 事件 ack → assignment.final

收帧循环只做分发，执行放到独立 task，否则执行期间收不到 cancel.request。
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


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(text: str) -> bytes:
    return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)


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
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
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
                # 正常结束也要退避；goaway 用服务端指定的 reconnect_after_ms。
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
            # 收帧循环必须先跑起来：flush_outbox / _request 的响应都靠它来 resolve。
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
                for task in (heartbeat, receiver, drain_watcher):
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                for task in list(self._tasks):
                    task.cancel()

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
            # 服务端正在 drain，握手阶段就回 goaway：按指定延迟退避重连。
            self._goaway_info = ack
            self._reconnect_delay = max(
                0.5, float(ack.get("reconnect_after_ms", 1000)) / 1000.0
            )
            raise RuntimeError(f"server is draining: {ack.get('reason')}")
        if ack.get("type") != "hello_ack":
            raise RuntimeError(f"handshake rejected: {ack}")
        # 滚动发布时可能连到还没升版本的旧实例：它没有版本字段，按 v1 能力运行。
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
                self._goaway_info = message
                self._goaway.set()
            elif kind == "offer":
                # drain 之后不再接新任务；服务端此时也已被 dispatch_gate 拦住。
                if not self._draining:
                    self._spawn(self._handle_offer(ws, message))
            elif kind == "cancel.request":
                event = self._cancel_events.get(str(message.get("assignment_id") or ""))
                if event is not None:
                    event.set()
            elif kind in (
                "claim_ack", "ack_ack", "final_ack", "cancel_ack", "artifact_ack", "error"
            ):
                future = self._pending.pop(str(message.get("assignment_id") or ""), None)
                if future is not None and not future.done():
                    future.set_result(message)

    def _spawn(self, coro: Awaitable[None]) -> None:
        task = asyncio.create_task(coro)  # type: ignore[arg-type]
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # -- offer 处理 -----------------------------------------------------
    async def _handle_offer(self, ws: Any, offer: dict[str, Any]) -> None:
        assignment_id = str(offer["assignment_id"])
        epoch = int(offer.get("lease_epoch", 1))
        # 先 fsync 再 claim；重复 offer 仍要 claim（拿回旧 claim），但已终态的不要再执行。
        self.journal.record_offer(offer)
        existing = self.journal.load(assignment_id) or {}
        already_terminal = existing.get("state") in ("finished", "failed")
        cancel_event = asyncio.Event()
        self._cancel_events[assignment_id] = cancel_event
        try:
            claim = await self._request(
                ws,
                {"type": "claim", "assignment_id": assignment_id, "lease_epoch": epoch},
                assignment_id,
            )
            if claim.get("type") != "claim_ack" or already_terminal:
                return
            self.journal.mark(assignment_id, "claimed")

            events: list[dict[str, Any]] = []
            problems: list[str] = []

            # A0b canonical 工作区身份锁：offer 带的 identity_hash 必须与本机
            # canonical realpath 算出的值一致。不一致绝不碰本地代码，但仍走
            # claim→final(failed)，让服务端收敛，而不是留一个 OFFERED 僵尸。
            workspace_ok = self._workspace_guard.matches(
                offer.get("workspace_identity_hash")
            )
            if not workspace_ok:
                problems.append("workspace_identity_mismatch")
                succeeded = False
            else:

                def sink(event: object) -> None:
                    sequence = len(events) + 1
                    record = {
                        "event_id": str(uuid.uuid4()),
                        "sequence": sequence,
                        "source_sequence": sequence,
                        "type": "daemon.event",
                        "payload": event if isinstance(event, dict) else {"event": str(event)},
                    }
                    events.append(record)
                    self.journal.enqueue_event(assignment_id, record)

                before = snapshot(self.config.workspace, exclude=self.journal.root)
                try:
                    result = await execute_offer(
                        self.journal,
                        offer,
                        args_factory=self._args_factory,
                        runner=self._runner,
                        cancel_event=cancel_event,
                        event_sink=sink,
                        already_recorded=True,
                    )
                    succeeded = result.get("status") == "finished"
                except Exception:  # noqa: BLE001 - 执行异常也要走 final
                    succeeded = False

                # 执行期间工作区被替换（symlink 掉包 / 目录被换）时 diff 不可信，
                # 既不能上传也不能宣告成功。
                if not self._workspace_guard.verify_unchanged():
                    problems.append("workspace_changed_during_execution")
                    succeeded = False

                # 执行前后对比 workspace；有变化就作为 diff 工件上传（final 之前，
                # 此时 assignment 仍处于活跃状态，服务端才接受上传）。
                # 上传/事件回传失败绝不能继续宣告成功：否则服务端会记录一个
                # COMPLETED 的工单，但 Diff/事件其实从未落库。
                if "workspace_changed_during_execution" not in problems:
                    diff_text = collect_diff(
                        before, snapshot(self.config.workspace, exclude=self.journal.root)
                    )
                    if diff_text:
                        upload_request_id = uuid.uuid4().hex
                        uploaded = await self._upload_diff(
                            ws, assignment_id, epoch, diff_text, upload_request_id
                        )
                        if uploaded.get("type") != "artifact_ack" or uploaded.get("ok") is False:
                            # 同一 request_id 重试，服务端按 0005 幂等去重。
                            uploaded = await self._upload_diff(
                                ws, assignment_id, epoch, diff_text, upload_request_id
                            )
                        if uploaded.get("type") != "artifact_ack" or uploaded.get("ok") is False:
                            problems.append("artifact_upload_failed")

                if events and not await self._send_events(ws, assignment_id, epoch, events):
                    problems.append("event_ack_failed")
                if problems:
                    succeeded = False

            # cancel 后服务端已把 assignment 置 INTERRUPTED，此时再发 assignment.final
            # 会被 409 拒绝；必须走 cancel_ack 把状态收口成 CANCELLED。
            if cancel_event.is_set():
                ack = await self._request(
                    ws,
                    {"type": "cancel_ack", "assignment_id": assignment_id,
                     "lease_epoch": epoch},
                    assignment_id,
                )
                if ack.get("type") == "cancel_ack":
                    self.journal.mark(assignment_id, "cancelled")
                return

            final = await self._request(
                ws,
                {"type": "assignment.final", "assignment_id": assignment_id,
                 "lease_epoch": epoch, "succeeded": succeeded,
                 "summary": {"problems": problems} if problems else None},
                assignment_id,
            )
            if final.get("type") == "final_ack":
                self.journal.mark(assignment_id, "finished" if succeeded else "failed")
        finally:
            self._cancel_events.pop(assignment_id, None)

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
        """重连后按 outbox 顺序重发未 ack 事件。"""
        for record in self.journal.pending():
            assignment_id = str(record["assignment_id"])
            events = self.journal.pending_events(assignment_id)
            if not events:
                continue
            epoch = int(record.get("lease_epoch", 1))
            ack = await self._request(
                ws,
                {"type": "ack", "assignment_id": assignment_id, "lease_epoch": epoch,
                 "events": events},
                assignment_id,
            )
            if ack.get("type") == "ack_ack":
                for event in events:
                    self.journal.ack_event(assignment_id, int(event["sequence"]))

    # -- 发送 / 请求 ----------------------------------------------------
    async def _send(self, ws: Any, payload: dict[str, Any]) -> None:
        async with self._send_lock:
            await ws.send(json.dumps(payload))

    async def _request(
        self, ws: Any, payload: dict[str, Any], key: str
    ) -> dict[str, Any]:
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[key] = future
        try:
            await self._send(ws, payload)
            return await asyncio.wait_for(future, timeout=REQUEST_TIMEOUT_SECONDS)
        except TimeoutError:
            return {"type": "error", "code": 4408, "detail": "no response"}
        finally:
            self._pending.pop(key, None)
