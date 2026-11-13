from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .settings import settings


@dataclass(frozen=True)
class DispatchGate:
    allowed: bool
    reason: str | None
    dispatch_enabled: bool | None
    incarnation_id: str | None
    expected_incarnation: str | None


class DispatchGateError(RuntimeError):
    """派工被门禁拒绝；调用方（offer/claim 入口或 dispatcher）必须 fail-closed。"""

    def __init__(self, reason: str):
        super().__init__(f"dispatch blocked: {reason}")
        self.reason = reason


async def evaluate_dispatch_gate(
    session: AsyncSession, *, expected: str | None = None
) -> DispatchGate:
    """§3.4 双重门禁：dispatch_enabled 为真，且 DB incarnation 等于外部期望值。

    外部期望值来自环境变量 CONTROL_EXPECTED_INCARNATION，不能存 PG 或镜像：
    PITR 会把库内 incarnation 一起回滚，只有库外值才能证明"这是恢复后的新实例"。
    未配置外部期望值时按 fail-closed 处理（生产不允许裸奔）。
    """
    exp = settings.expected_incarnation if expected is None else expected
    row = (
        await session.execute(
            text(
                "select dispatch_enabled, incarnation_id, draining "
                "from control.cluster_meta where id"
            )
        )
    ).first()
    if row is None:
        return DispatchGate(False, "missing_cluster_meta", None, None, exp)
    enabled = bool(row[0])
    incarnation = str(row[1])
    # 老测试 stub 只给两列；len 保护让门禁逻辑与列数解耦。
    draining = bool(row[2]) if len(row) > 2 else False
    if draining:
        return DispatchGate(False, "draining", enabled, incarnation, exp)
    if not enabled:
        return DispatchGate(False, "dispatch_disabled", enabled, incarnation, exp)
    if not exp:
        return DispatchGate(False, "expected_incarnation_missing", enabled, incarnation, exp)
    if incarnation != exp:
        return DispatchGate(False, "incarnation_mismatch", enabled, incarnation, exp)
    return DispatchGate(True, None, enabled, incarnation, exp)


async def assert_dispatch_allowed(session: AsyncSession, *, expected: str | None = None) -> DispatchGate:
    gate = await evaluate_dispatch_gate(session, expected=expected)
    if not gate.allowed:
        raise DispatchGateError(gate.reason or "blocked")
    return gate
