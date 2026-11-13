"""启动安全自检：占位密钥/口令在非显式开发模式下必须 fail-closed。"""

from __future__ import annotations

import base64

INSECURE_PASSWORD_MARKERS = ("change-me", "control-local-dev")


def _decode_prompt_key(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def assert_secure_configuration(
    *,
    prompt_key: str | None,
    app_database_url: str,
    allow_insecure: bool,
) -> None:
    """配置不安全且未显式允许时抛 RuntimeError，进程拒绝启动。"""

    if allow_insecure:
        return

    problems: list[str] = []
    if not prompt_key:
        problems.append("CONTROL_PROMPT_KEY is not set")
    else:
        try:
            raw = _decode_prompt_key(prompt_key)
        except Exception:  # noqa: BLE001 - 任何解码失败都视为配置错误
            problems.append("CONTROL_PROMPT_KEY is not valid base64url")
        else:
            if len(raw) != 32:
                problems.append("CONTROL_PROMPT_KEY must decode to 32 bytes")
            elif raw == b"\x00" * 32:
                problems.append("CONTROL_PROMPT_KEY is the all-zero placeholder")

    lowered = app_database_url.lower()
    for marker in INSECURE_PASSWORD_MARKERS:
        if marker in lowered:
            problems.append(f"CONTROL_APP_DATABASE_URL uses placeholder password '{marker}'")
            break

    if problems:
        raise RuntimeError("insecure configuration: " + "; ".join(problems))
