"""A1b Git webhook：验签与事件归一化的纯函数测试。"""

from __future__ import annotations

from app.routes.git_webhooks import _normalized_event, sign_body, verify_signature


def test_sign_and_verify_gitea() -> None:
    body = b'{"hello": "world"}'
    signature = sign_body("secret-1234567890", body)
    assert verify_signature("secret-1234567890", body, signature, "gitea") is True
    assert verify_signature("wrong-secret", body, signature, "gitea") is False
    assert verify_signature("secret-1234567890", body, None, "gitea") is False


def test_verify_github_requires_sha256_prefix() -> None:
    body = b"{}"
    digest = sign_body("secret-1234567890", body)
    assert verify_signature("secret-1234567890", body, f"sha256={digest}", "github") is True
    assert verify_signature("secret-1234567890", body, digest, "github") is False


def test_normalized_event_extracts_pr_fields() -> None:
    payload = {
        "repository": {"full_name": "org/repo"},
        "pull_request": {
            "number": 7, "title": "fix boot", "body": "closes #1",
            "user": {"login": "alice"},
            "labels": [{"name": "bug"}],
        },
    }
    event = _normalized_event(payload, "pr_opened")
    assert event is not None
    assert event["repo"] == "org/repo"
    assert event["author"] == "alice"
    assert event["labels"] == ["bug"]
    assert event["external_id"] == "pr-7"


def test_non_pr_payload_is_ignored() -> None:
    assert _normalized_event({"repository": {}}, "pr_opened") is None