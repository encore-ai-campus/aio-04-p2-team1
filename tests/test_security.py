"""보안 유틸 스모크 테스트 — Fernet 암호화·토큰 해시·loopback 판정."""

from __future__ import annotations

from agentcenter import security


def test_encrypt_decrypt_roundtrip(monkeypatch) -> None:
    monkeypatch.setenv("AGENTCENTER_ENCRYPTION_KEY", "test-key-material-12345")
    enc = security.encrypt_str("sensitive-value")
    assert enc.startswith("enc:v1:")
    assert security.decrypt_str(enc) == "sensitive-value"
    # 평문은 그대로 통과
    assert security.decrypt_str("plain") == "plain"


def test_encrypt_passthrough_without_key(monkeypatch) -> None:
    for k in (
        "AGENTCENTER_ENCRYPTION_KEYS",
        "AGENTCENTER_ENCRYPTION_KEY",
        "AGENTCENTER_API_KEY",
        "CRON_SECRET",
        "AGENTCENTER_CRON_SECRET",
    ):
        monkeypatch.delenv(k, raising=False)
    assert security.encrypt_str("plain") == "plain"


def test_hash_token_deterministic() -> None:
    assert security.hash_token("abc") == security.hash_token("abc")
    assert security.hash_token("abc") != security.hash_token("abd")
    assert len(security.hash_token("abc")) == 64


def test_is_loopback_host() -> None:
    assert security.is_loopback_host("127.0.0.1")
    assert security.is_loopback_host("::1")
    assert security.is_loopback_host("localhost")
    assert security.is_loopback_host("::ffff:127.0.0.1")
    assert not security.is_loopback_host("8.8.8.8")
    assert not security.is_loopback_host("evil.com")
    assert not security.is_loopback_host("")


def test_production_mode(monkeypatch) -> None:
    monkeypatch.setenv("AGENTCENTER_MODE", "release")
    assert security.production_mode()
    monkeypatch.setenv("AGENTCENTER_MODE", "debug")
    assert not security.production_mode()
