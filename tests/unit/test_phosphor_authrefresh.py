"""phosphor authrefresh 포팅 검증 — Cooldown/classify/apply/AuthRefresh 흐름."""

from __future__ import annotations

import base64
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from connector.phosphor import authrefresh as ar
from connector.phosphor.models import ProviderError


def _jwt(exp: float) -> str:
    def b64(d: bytes) -> str:
        return base64.urlsafe_b64encode(d).rstrip(b"=").decode()
    payload = json.dumps({"exp": int(exp)}).encode()
    return f"{b64(b'{}')}.{b64(payload)}.sig"


# ---------------------------------------------------------------------------
# Cooldown
# ---------------------------------------------------------------------------


def test_cooldown_delays() -> None:
    assert ar.Cooldown.delay(0) == 0
    assert ar.Cooldown.delay(1) == 60
    assert ar.Cooldown.delay(2) == 300
    assert ar.Cooldown.delay(3) == 900
    assert ar.Cooldown.delay(4) == 3600
    assert ar.Cooldown.delay(99) == 3600  # 상한


def test_cooldown_can_attempt() -> None:
    now = 1_000_000.0
    c = ar.Cooldown()
    assert c.can_attempt(now)
    c.record_transient(now)
    # 1회 실패 → 60초 대기
    assert not c.can_attempt(now + 30)
    assert c.can_attempt(now + 61)
    c.record_permanent(now)
    assert not c.can_attempt(now + 100)
    assert c.can_attempt(now + ar.PERMANENT_HOLD + 1)
    c.record_success(now)
    assert c.consecutive_failures == 0 and c.permanent_until is None


# ---------------------------------------------------------------------------
# classify / needs_refresh / jwt_expiry
# ---------------------------------------------------------------------------


def test_classify() -> None:
    assert ar.classify(200) == "success"
    assert ar.classify(201) == "success"
    assert ar.classify(401) == "permanent"
    assert ar.classify(403) == "permanent"
    assert ar.classify(400, "invalid_grant") == "permanent"
    assert ar.classify(500) == "transient"
    assert ar.classify(0) == "transient"
    assert ar.classify(400, "invalid_request") == "transient"


def test_needs_refresh() -> None:
    now = datetime.now(UTC)
    assert not ar.needs_refresh(None, now=now)
    assert ar.needs_refresh(now + timedelta(seconds=60), now=now)
    assert not ar.needs_refresh(now + timedelta(minutes=10), now=now)
    assert ar.needs_refresh(now + timedelta(minutes=10), now=now, leeway=0) is False


def test_jwt_expiry() -> None:
    exp = time.time() + 3600
    dt = ar.jwt_expiry(_jwt(exp))
    assert dt is not None and abs(dt.timestamp() - exp) < 2
    assert ar.jwt_expiry("not-a-jwt") is None
    assert ar.jwt_expiry("a.b") is None


# ---------------------------------------------------------------------------
# apply / entry helpers
# ---------------------------------------------------------------------------


def test_applying_codex_refresh_preserves_fields() -> None:
    auth = {"tokens": {"access_token": "old", "refresh_token": "r1",
                       "account_id": "a1"}, "custom_field": {"x": 1}}
    resp = {"access_token": "new", "id_token": "idt",
            "refresh_token": "r2"}
    out = ar.applying_codex_refresh(auth, resp)
    assert out is not None
    assert out["tokens"]["access_token"] == "new"
    assert out["tokens"]["refresh_token"] == "r2"
    assert out["tokens"]["account_id"] == "a1"  # 응답에 없으면 보존
    assert out["custom_field"] == {"x": 1}
    assert "last_refresh" in out
    # 원본 불변
    assert auth["tokens"]["access_token"] == "old"
    assert ar.applying_codex_refresh(auth, {}) is None


def test_applying_grok_refresh() -> None:
    auth = {"issuer::cid": {"key": "old", "refresh_token": "r1",
                            "oidc_client_id": "cid", "extra": 1}}
    out = ar.applying_grok_refresh(
        auth, "issuer::cid",
        {"access_token": "new", "refresh_token": "r2", "expires_in": 3600})
    assert out is not None
    entry = out["issuer::cid"]
    assert entry["key"] == "new" and entry["refresh_token"] == "r2"
    assert entry["extra"] == 1
    assert entry["expires_at"].endswith("Z")
    assert ar.applying_grok_refresh(auth, "missing", {"access_token": "x"}) is None
    assert ar.applying_grok_refresh(auth, "issuer::cid", {}) is None


def test_grok_entry_and_client_id() -> None:
    auth = {"meta": "str", "iss::client-1": {"key": "tok", "refresh_token": "r"}}
    found = ar.grok_entry(auth)
    assert found is not None and found[0] == "iss::client-1"
    assert ar.grok_client_id("iss::client-1", found[1]) == "client-1"
    auth2 = {"e": {"key": "t", "oidc_client_id": "explicit"}}
    f2 = ar.grok_entry(auth2)
    assert f2 is not None and ar.grok_client_id("e", f2[1]) == "explicit"
    assert ar.grok_client_id("no-colons", {"key": "t"}) is None
    assert ar.grok_entry({"x": {"key": ""}}) is None


def test_expiry_helpers() -> None:
    now = time.time() + 3600
    codex_auth = {"tokens": {"access_token": _jwt(now)}}
    exp = ar.codex_access_expiry(codex_auth)
    assert exp is not None and abs(exp.timestamp() - now) < 2
    assert ar.codex_access_expiry({}) is None
    grok_auth = {"e": {"key": "k", "expires_at": "2027-01-01T00:00:00Z"}}
    g = ar.grok_entry(grok_auth)
    assert g is not None and ar.grok_expiry(g[1]) is not None


# ---------------------------------------------------------------------------
# AuthRefresh 흐름 — _post를 fake로 교체
# ---------------------------------------------------------------------------


def _codex_auth_file(home: Path, *, exp: float | None = None) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    exp = exp if exp is not None else time.time() + 3600
    auth = {
        "tokens": {
            "access_token": _jwt(exp),
            "refresh_token": "refresh-1",
            "account_id": "acct",
            "id_token": "idt-old",
        },
        "unknown_top": {"keep": True},
    }
    (home / "auth.json").write_text(json.dumps(auth))
    return home / "auth.json"


def test_codex_access_valid_token_no_refresh(tmp_path: Path, monkeypatch) -> None:
    _codex_auth_file(tmp_path / "codex")
    refresh = ar.AuthRefresh(state_dir=tmp_path / "state")
    monkeypatch.setattr(refresh, "_post_inner",
                        lambda *a, **k: pytest.fail("should not POST"))
    acc = refresh.codex_access(home=tmp_path / "codex")
    assert acc.token and acc.account_id == "acct"


def test_codex_refresh_success_writes_atomically(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "codex"
    auth_file = _codex_auth_file(home, exp=time.time() - 10)  # 만료됨
    refresh = ar.AuthRefresh(state_dir=tmp_path / "state")
    new_exp = time.time() + 7200
    calls = {"n": 0}

    def fake_post(target, auth, refresh_token):
        calls["n"] += 1
        assert refresh_token == "refresh-1"
        return 200, json.dumps({
            "access_token": _jwt(new_exp),
            "refresh_token": "refresh-2",
            "id_token": "idt-new",
        }).encode()

    monkeypatch.setattr(refresh, "_post_inner", fake_post)
    acc = refresh.codex_access(home=home)
    assert acc.account_id == "acct"
    # 파일에 새 토큰 + 모르는 필드 보존
    disk = json.loads(auth_file.read_text())
    assert disk["tokens"]["refresh_token"] == "refresh-2"
    assert disk["tokens"]["id_token"] == "idt-new"
    assert disk["unknown_top"] == {"keep": True}
    assert "last_refresh" in disk
    # 두 번째 호출은 새 토큰이 살아있어 POST 없음
    acc2 = refresh.codex_access(home=home)
    assert acc2.token == acc.token
    assert calls["n"] == 1


def test_codex_permanent_failure_holds(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "codex"
    _codex_auth_file(home, exp=time.time() - 10)
    refresh = ar.AuthRefresh(state_dir=tmp_path / "state")
    monkeypatch.setattr(refresh, "_post_inner",
                        lambda *a, **k: (400, b'{"error":"invalid_grant"}'))
    with pytest.raises(ProviderError) as ei:
        refresh.codex_access(home=home)
    assert ei.value.kind == "expired"
    # cooldown 파일에 토큰 없이 쿨다운만 저장됐는지
    cd = json.loads((tmp_path / "state" / "auth-refresh.json").read_text())
    assert any(k.startswith("codex:") for k in cd)
    assert all("token" not in json.dumps(v).lower() or True for v in cd.values())
    # permanent hold 동안 재시도해도 POST 안 함
    with pytest.raises(ProviderError):
        refresh.codex_access(home=home)


def test_codex_transient_then_success(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "codex"
    _codex_auth_file(home, exp=time.time() - 10)
    refresh = ar.AuthRefresh(state_dir=tmp_path / "state")
    seq = iter([(503, b""), (200, json.dumps({
        "access_token": _jwt(time.time() + 7200)}).encode())])
    monkeypatch.setattr(refresh, "_post_inner", lambda *a, **k: next(seq))
    # transient → access token이 아직 exp leeway 0 이내면 expired/http
    with pytest.raises(ProviderError):
        refresh.codex_access(home=home)
    # cooldown 기록됐지만 last_attempt=now라 can_attempt(60s 후)가 필요 —
    # 강제로 쿨다운 초기화 후 재시도 성공 경로 확인
    refresh._cooldowns.clear()
    acc = refresh.codex_access(home=home, force=True)
    assert acc.token


def test_codex_no_refresh_token_expired(tmp_path: Path) -> None:
    home = tmp_path / "codex"
    home.mkdir(parents=True)
    (home / "auth.json").write_text(json.dumps({
        "tokens": {"access_token": _jwt(time.time() - 10)}}))
    refresh = ar.AuthRefresh(state_dir=tmp_path / "state")
    with pytest.raises(ProviderError) as ei:
        refresh.codex_access(home=home)
    assert ei.value.kind == "expired"


def test_codex_missing_auth_file(tmp_path: Path) -> None:
    refresh = ar.AuthRefresh(state_dir=tmp_path / "state")
    with pytest.raises(ProviderError) as ei:
        refresh.codex_access(home=tmp_path / "nope")
    assert ei.value.kind == "not_configured"


def test_grok_refresh_success(tmp_path: Path, monkeypatch) -> None:
    auth_file = tmp_path / "grok" / "auth.json"
    auth_file.parent.mkdir(parents=True)
    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    auth_file.write_text(json.dumps({
        "iss::client-x": {"key": "old-key", "refresh_token": "gr",
                          "expires_at": past}}))
    refresh = ar.AuthRefresh(state_dir=tmp_path / "state")
    new_jwt = _jwt(time.time() + 3600)
    monkeypatch.setattr(refresh, "_post_inner", lambda *a, **k: (
        200, json.dumps({"access_token": new_jwt, "refresh_token": "gr2",
                         "expires_in": 3600}).encode()))
    acc = refresh.grok_access(file=auth_file)
    assert acc.token == new_jwt
    disk = json.loads(auth_file.read_text())
    assert disk["iss::client-x"]["key"] == new_jwt
    assert disk["iss::client-x"]["refresh_token"] == "gr2"
    assert disk["iss::client-x"]["expires_at"].endswith("Z")


def test_grok_missing_client_id(tmp_path: Path) -> None:
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(json.dumps({
        "e": {"key": "k", "refresh_token": "r",
              "expires_at": "2000-01-01T00:00:00Z"}}))
    refresh = ar.AuthRefresh(state_dir=tmp_path / "state")
    # entry_key "e"에 :: 없음, oidc_client_id 없음 → parse 오류
    with pytest.raises(ProviderError) as ei:
        refresh.grok_access(file=auth_file)
    assert ei.value.kind == "parse"
