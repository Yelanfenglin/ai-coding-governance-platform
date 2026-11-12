from __future__ import annotations

import pytest

from app.dispatch_gate import DispatchGateError, assert_dispatch_allowed, evaluate_dispatch_gate


class _Row:
    def __init__(self, enabled, incarnation):
        self._row = (enabled, incarnation) if enabled is not None else None

    def first(self):
        return self._row


class _StubSession:
    def __init__(self, row):
        self._row = row

    async def execute(self, *_args, **_kwargs):
        return _Row(*self._row)


async def test_gate_blocks_when_disabled():
    gate = await evaluate_dispatch_gate(_StubSession((False, "inc-1")), expected="inc-1")
    assert not gate.allowed and gate.reason == "dispatch_disabled"


async def test_gate_blocks_missing_external_expectation():
    gate = await evaluate_dispatch_gate(_StubSession((True, "inc-1")), expected="")
    assert not gate.allowed and gate.reason == "expected_incarnation_missing"


async def test_gate_blocks_incarnation_mismatch():
    gate = await evaluate_dispatch_gate(_StubSession((True, "inc-1")), expected="inc-2")
    assert not gate.allowed and gate.reason == "incarnation_mismatch"


async def test_gate_allows_matching_state():
    gate = await evaluate_dispatch_gate(_StubSession((True, "inc-1")), expected="inc-1")
    assert gate.allowed and gate.reason is None


async def test_gate_blocks_missing_cluster_meta():
    gate = await evaluate_dispatch_gate(_StubSession((None, None)), expected="inc-1")
    assert not gate.allowed and gate.reason == "missing_cluster_meta"


async def test_assert_raises_on_blocked():
    with pytest.raises(DispatchGateError) as exc:
        await assert_dispatch_allowed(_StubSession((False, "inc-1")), expected="inc-1")
    assert exc.value.reason == "dispatch_disabled"
