from __future__ import annotations

import base64
import os

import pytest

from app import crypto
from app.settings import settings


@pytest.fixture(autouse=True)
def _test_key():
    old_key, old_version = settings.prompt_key, settings.prompt_key_version
    settings.prompt_key = base64.urlsafe_b64encode(os.urandom(32)).decode()
    settings.prompt_key_version = 1
    yield
    settings.prompt_key, settings.prompt_key_version = old_key, old_version


def test_roundtrip_with_unicode():
    plaintext = "修复 ADC 采样时序：检查 PWM 先于 USART 的初始化顺序。"
    ciphertext, nonce, version = crypto.encrypt_prompt(plaintext)
    assert ciphertext and nonce and version == 1
    assert crypto.decrypt_prompt(ciphertext, nonce, version) == plaintext


def test_ciphertext_differs_per_encryption():
    a = crypto.encrypt_prompt("same text")
    b = crypto.encrypt_prompt("same text")
    assert a[0] != b[0] and a[1] != b[1]


def test_wrong_key_version_rejected():
    ciphertext, nonce, version = crypto.encrypt_prompt("x")
    with pytest.raises(crypto.PromptCipherError):
        crypto.decrypt_prompt(ciphertext, nonce, version + 1)


def test_tampered_ciphertext_rejected():
    ciphertext, nonce, version = crypto.encrypt_prompt("x")
    tampered = bytes([ciphertext[0] ^ 0xFF]) + ciphertext[1:]
    with pytest.raises(crypto.PromptCipherError):
        crypto.decrypt_prompt(tampered, nonce, version)


def test_missing_key_fails_closed():
    settings.prompt_key = None
    with pytest.raises(crypto.PromptCipherError):
        crypto.encrypt_prompt("x")


def test_hash_is_stable():
    assert crypto.prompt_hash("abc") == crypto.prompt_hash("abc")
    assert len(crypto.prompt_hash("abc")) == 64
