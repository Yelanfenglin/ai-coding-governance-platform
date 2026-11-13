"""A0b N-1 协议兼容：版本协商与 capabilities 基线回归。"""

from __future__ import annotations

import pytest

from app.protocol import (
    BASELINE_CAPABILITIES,
    CAPABILITIES,
    MIN_SUPPORTED_PROTOCOL_VERSION,
    PROTOCOL_VERSION,
    capabilities_are_compatible,
    negotiate,
)


def test_n1_client_without_version_field_is_accepted() -> None:
    version, reason = negotiate(None)
    assert reason is None
    assert version == MIN_SUPPORTED_PROTOCOL_VERSION


@pytest.mark.parametrize("version", [MIN_SUPPORTED_PROTOCOL_VERSION, PROTOCOL_VERSION])
def test_supported_versions_are_accepted(version: int) -> None:
    assert negotiate(version) == (version, None)


@pytest.mark.parametrize("version", [0, -1, PROTOCOL_VERSION + 1, 99])
def test_unsupported_versions_are_rejected(version: int) -> None:
    negotiated, reason = negotiate(version)
    assert reason is not None and "protocol version" in reason
    assert negotiated == version


@pytest.mark.parametrize("raw", ["abc", "", "1.5", [], {}])
def test_malformed_version_is_rejected_not_silently_downgraded(raw: object) -> None:
    _, reason = negotiate(raw)
    assert reason == "malformed protocol_version"


def test_capabilities_keep_n1_baseline() -> None:
    """升级协议时只能新增能力；删掉基线里的任何一个都会打断 N-1 daemon。"""
    assert capabilities_are_compatible(CAPABILITIES)
    assert BASELINE_CAPABILITIES <= set(CAPABILITIES)
    assert "goaway" in CAPABILITIES


@pytest.mark.parametrize("caps", [None, "heartbeat", ["heartbeat"], {"heartbeat", "offer"}])
def test_capabilities_compat_detects_regression(caps: object) -> None:
    assert capabilities_are_compatible(caps) is False
