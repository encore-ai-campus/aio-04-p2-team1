"""OIDC 로그인 보조 판정 — 미검증 이메일과 복귀 경로."""

from __future__ import annotations

from agentcenter.api.routers.auth import (
    _allowlist_denied,
    _login_email,
    _safe_login_next,
)


def test_allowlist_requires_an_email(monkeypatch) -> None:
    monkeypatch.setenv("AGENTCENTER_ALLOWED_EMAILS", "ops@example.com")
    assert _allowlist_denied("")
    assert not _allowlist_denied("ops@example.com")


def test_unverified_email_is_not_trusted_for_existing_user() -> None:
    check, stored = _login_email(
        {"email": "new@allowed.test", "email_verified": False},
        "old@example.com",
    )
    assert check == "old@example.com"
    assert stored == "old@example.com"


def test_verified_email_replaces_stored_and_is_checked() -> None:
    check, stored = _login_email(
        {"email": "New@Allowed.Test", "email_verified": True},
        "old@example.com",
    )
    assert check == "new@allowed.test"
    assert stored == "new@allowed.test"


def test_only_device_hash_route_is_accepted_as_next() -> None:
    assert _safe_login_next("#device?code=ABCD-2345") == "#device?code=ABCD-2345"
    for bad in (
        "",
        "https://evil.test",
        "#device?code=ABC",
        "#device?code=ABCD-2345&next=https://evil",
        "//evil.test",
    ):
        assert _safe_login_next(bad) == ""
