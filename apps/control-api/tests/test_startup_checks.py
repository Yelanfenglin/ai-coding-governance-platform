"""启动安全自检单测：占位配置必须 fail-closed。"""

from __future__ import annotations

import base64

import pytest

from app.startup_checks import assert_secure_configuration

ZERO_KEY = base64.urlsafe_b64encode(b"\x00" * 32).decode()
REAL_KEY = base64.urlsafe_b64encode(b"\x01" * 32).decode()
SAFE_URL = "postgresql+psycopg://control_api_app:strong-password@db:5432/control"


def test_zero_placeholder_prompt_key_is_rejected() -> None:
    with pytest.raises(RuntimeError, match="placeholder"):
        assert_secure_configuration(
            prompt_key=ZERO_KEY, app_database_url=SAFE_URL, allow_insecure=False
        )


def test_missing_prompt_key_is_rejected() -> None:
    with pytest.raises(RuntimeError, match="not set"):
        assert_secure_configuration(
            prompt_key=None, app_database_url=SAFE_URL, allow_insecure=False
        )


def test_placeholder_app_password_is_rejected() -> None:
    with pytest.raises(RuntimeError, match="placeholder password"):
        assert_secure_configuration(
            prompt_key=REAL_KEY,
            app_database_url="postgresql+psycopg://app:control-local-dev@db:5432/control",
            allow_insecure=False,
        )


def test_secure_configuration_passes() -> None:
    assert_secure_configuration(
        prompt_key=REAL_KEY, app_database_url=SAFE_URL, allow_insecure=False
    )


def test_insecure_allow_flag_is_explicit_escape_hatch() -> None:
    assert_secure_configuration(
        prompt_key=ZERO_KEY,
        app_database_url="postgresql+psycopg://app:control-local-dev@db:5432/control",
        allow_insecure=True,
    )
