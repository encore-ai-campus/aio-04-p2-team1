"""phosphor native sources 포팅 검증 — 각 프로바이더 응답 파싱 + 에러 경로."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from connector.phosphor import http as ph_http
from connector.phosphor import shell
from connector.phosphor.models import (
    ProviderError,
    ProviderInfo,
    ProviderSnapshot,
)
from connector.phosphor.sources import native as nat

NOW = datetime.now(UTC)
FUTURE = (NOW + timedelta(hours=2)).isoformat().replace("+00:00", "Z")


def _snap(snapshots: list[ProviderSnapshot]) -> ProviderSnapshot:
    assert len(snapshots) == 1
    return snapshots[0]


# ---------------------------------------------------------------------------
# Claude
# ---------------------------------------------------------------------------


def _claude_creds(tmp_path: Path, *, expires_in: float = 7200,
                  refresh: bool = True) -> Path:
    d = tmp_path / ".claude"
    d.mkdir(parents=True, exist_ok=True)
    exp_ms = (NOW.timestamp() + expires_in) * 1000
    oauth: dict[str, Any] = {
        "accessToken": "tok-abc",
        "expiresAt": exp_ms,
        "subscriptionType": "max",
    }
    if refresh:
        oauth["refreshToken"] = "rt"
    (d / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": oauth}), encoding="utf-8")
    return d


def test_claude_windows_from() -> None:
    obj = {
        "five_hour": {"utilization": 62, "resets_at": FUTURE},
        "seven_day": {"utilization": 41, "resets_at": FUTURE},
        "seven_day_opus": {"utilization": 10, "resets_at": FUTURE},
        "limits": [
            {"kind": "weekly_scoped", "percent": 33, "resets_at": FUTURE,
             "scope": {"model": {"display_name": "Sonnet"}}},
            {"kind": "other", "percent": 99},
        ],
    }
    ws = nat.ClaudeSource.windows_from(obj)
    labels = [w.label for w in ws]
    assert labels == ["5H", "7D", "7D OPUS", "7D SONNET"]
    assert ws[0].used_percent == pytest.approx(62)
    assert ws[0].active_session


def test_claude_five_hour_null_is_inactive() -> None:
    ws = nat.ClaudeSource.windows_from({"five_hour": None})
    assert ws[0].label == "5H" and ws[0].used_percent == 0
    assert not ws[0].active_session


def test_claude_credentials_and_fetch(tmp_path: Path, monkeypatch) -> None:
    d = _claude_creds(tmp_path)
    src = nat.ClaudeSource(config_dir=d)
    seen: dict[str, str] = {}

    def fake_get(url: str, *, headers=None, timeout=15):
        seen["auth"] = headers["Authorization"]
        assert headers["anthropic-beta"] == "oauth-2025-04-20"
        return {"five_hour": {"utilization": 10, "resets_at": FUTURE}}

    monkeypatch.setattr(ph_http, "json_get", fake_get)
    snap = _snap(src.fetch())
    assert snap.state == "ok" and snap.plan == "Max"
    assert seen["auth"] == "Bearer tok-abc"
    assert snap.windows[0].label == "5H"


def test_claude_expired_with_refresh_is_idle(tmp_path: Path, monkeypatch) -> None:
    d = _claude_creds(tmp_path, expires_in=-3600, refresh=True)
    src = nat.ClaudeSource(config_dir=d)
    snap = _snap(src.fetch())
    assert snap.state == "idle"
    assert snap.state_message is not None
    assert nat.ClaudeSource.is_waiting(snap.state_message)


def test_claude_expired_without_refresh_is_expired(tmp_path: Path) -> None:
    d = _claude_creds(tmp_path, expires_in=-3600, refresh=False)
    src = nat.ClaudeSource(config_dir=d)
    snap = _snap(src.fetch())
    assert snap.state == "error"
    assert "expired" in (snap.state_message or "")


def test_claude_not_logged_in(tmp_path: Path, monkeypatch) -> None:
    import connector.phosphor.keychain as kc

    monkeypatch.setattr(kc, "claude_credentials", lambda *a, **k: None)
    src = nat.ClaudeSource(config_dir=tmp_path / "empty")
    snap = _snap(src.fetch())
    assert snap.state == "unavailable"


def test_claude_401_retries_once(tmp_path: Path, monkeypatch) -> None:
    d = _claude_creds(tmp_path)
    src = nat.ClaudeSource(config_dir=d)
    calls = {"n": 0}

    def fake_get(url, *, headers=None, timeout=15):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ProviderError.expired("login expired")
        return {"seven_day": {"utilization": 5, "resets_at": FUTURE}}

    monkeypatch.setattr(ph_http, "json_get", fake_get)
    # 두 번째 credentials() 호출부터 새 토큰을 반환하도록 자격증명 파일을 회전.
    orig_cred = src._credentials
    cred_calls = {"n": 0}

    def rotated():
        cred_calls["n"] += 1
        if cred_calls["n"] > 1:
            src._cached = None
            f = d / ".credentials.json"
            obj = json.loads(f.read_text())
            obj["claudeAiOauth"]["accessToken"] = "tok-new"
            f.write_text(json.dumps(obj))
        return orig_cred()

    src._credentials = rotated  # type: ignore[method-assign]
    snap = _snap(src.fetch())
    assert snap.state == "ok"
    assert calls["n"] == 2


# ---------------------------------------------------------------------------
# Codex
# ---------------------------------------------------------------------------


def _jwt(exp: float) -> str:
    import base64

    def b64(d: bytes) -> str:
        return base64.urlsafe_b64encode(d).rstrip(b"=").decode()

    payload = json.dumps({"exp": int(exp)}).encode()
    return f"{b64(b'{}')}.{b64(payload)}.sig"


def test_codex_windows(monkeypatch) -> None:
    from connector.phosphor.authrefresh import Access

    class AR:
        def codex_access(self, *, home, force=False):
            return Access(token=_jwt(NOW.timestamp() + 3600), account_id="acct-1")

    monkeypatch.setattr(nat, "AUTH_REFRESH", AR())
    seen: dict[str, str] = {}

    def fake_get(url, *, headers=None, timeout=15):
        seen.update(headers)
        return {
            "plan_type": "pro",
            "rate_limit": {
                "primary_window": {"used_percent": 25,
                                   "limit_window_seconds": 18000,
                                   "reset_at": FUTURE},
                "secondary_window": {"used_percent": 60,
                                     "limit_window_seconds": 604800,
                                     "reset_after_seconds": 100000},
            },
        }

    monkeypatch.setattr(ph_http, "json_get", fake_get)
    snap = _snap(nat.CodexSource(home="fake-home").fetch())
    assert snap.state == "ok" and snap.plan == "Pro"
    assert seen["ChatGPT-Account-Id"] == "acct-1"
    labels = [w.label for w in snap.windows]
    assert labels == ["5H", "7D"]
    assert snap.windows[1].resets_at is not None


def test_codex_null_window_inserts_inactive_5h(monkeypatch) -> None:
    from connector.phosphor.authrefresh import Access

    class AR:
        def codex_access(self, *, home, force=False):
            return Access(token="t", account_id=None)

    monkeypatch.setattr(nat, "AUTH_REFRESH", AR())
    # primary가 null이고 secondary만 유효 — 5H 비활성 행이 앞에 삽입된다.
    # (둘 다 null이면 windows가 비어 parse 오류 — Swift와 동일)
    monkeypatch.setattr(ph_http, "json_get", lambda *a, **k: {
        "rate_limit": {
            "primary_window": None,
            "secondary_window": {"used_percent": 30,
                                 "limit_window_seconds": 604800,
                                 "reset_at": FUTURE},
        }})
    snap = _snap(nat.CodexSource(home="fake-home").fetch())
    assert snap.state == "ok"
    w5 = snap.windows[0]
    assert w5.label == "5H" and not w5.active_session and w5.used_percent == 0
    assert snap.windows[1].label == "7D"


# ---------------------------------------------------------------------------
# Antigravity
# ---------------------------------------------------------------------------


def test_antigravity_parse(monkeypatch) -> None:
    payload = {
        "status": "SUCCESS",
        "command": {"name": "usage", "data": {"groups": [
            {"name": "Gemini Models", "buckets": [
                {"window": "5h", "remaining_fraction": 0.65,
                 "reset_time": "2027-01-01T00:00:00Z"},
                {"window": "weekly", "remaining_fraction": 0.9,
                 "reset_time": "1970-01-01T00:00:00Z"},
            ]},
            {"name": "Claude and GPT models", "buckets": [
                {"window": "5h", "remaining_fraction": 0.5,
                 "reset_time": "2027-01-01T00:00:00Z"},
            ]},
        ]}},
    }
    monkeypatch.setattr(shell, "which", lambda *a, **k: "/usr/bin/agy")
    monkeypatch.setattr(shell, "run", lambda *a, **k: json.dumps(payload))
    snap = _snap(nat.AntigravitySource().fetch())
    assert snap.state == "ok"
    labels = [w.label for w in snap.windows]
    assert labels == ["5H", "7D", "5H CL·GPT"]
    assert snap.windows[0].used_percent == pytest.approx(35.0)
    # 1970 리셋은 미시작 윈도우 → resets_at 제거
    assert snap.windows[1].resets_at is None


def test_antigravity_not_signed_in(monkeypatch) -> None:
    monkeypatch.setattr(shell, "which", lambda *a, **k: "/usr/bin/agy")
    def boom(*a, **k):
        raise ProviderError.not_configured("x exited 1")

    monkeypatch.setattr(shell, "run", boom)
    snap = _snap(nat.AntigravitySource().fetch())
    assert snap.state == "unavailable"
    assert "not signed in" in (snap.state_message or "")


def test_antigravity_not_installed(monkeypatch) -> None:
    monkeypatch.setattr(shell, "which", lambda *a, **k: None)
    snap = _snap(nat.AntigravitySource().fetch())
    assert snap.state == "unavailable"


# ---------------------------------------------------------------------------
# Grok
# ---------------------------------------------------------------------------


def test_grok_billing_parse(monkeypatch) -> None:
    class AR:
        def grok_access(self, *, file, force=False):
            from connector.phosphor.authrefresh import Access
            return Access(token="gt", account_id=None)

    monkeypatch.setattr(nat, "AUTH_REFRESH", AR())
    monkeypatch.setattr(ph_http, "json_get", lambda *a, **k: {
        "subscription_tier": "supergrok",
        "config": {
            "creditUsagePercent": 42.5,
            "currentPeriod": {"start": "2026-01-01T00:00:00Z",
                              "end": "2026-01-08T00:00:00Z"},
        },
    })
    snap = _snap(nat.GrokSource().fetch())
    assert snap.state == "ok" and snap.plan == "Supergrok"
    w = snap.windows[0]
    assert w.used_percent == pytest.approx(42.5)
    assert w.resets_at is not None


def test_grok_ondemand_fallback_and_early_period(monkeypatch) -> None:
    class AR:
        def grok_access(self, *, file, force=False):
            from connector.phosphor.authrefresh import Access
            return Access(token="gt")

    monkeypatch.setattr(nat, "AUTH_REFRESH", AR())
    now = NOW
    monkeypatch.setattr(ph_http, "json_get", lambda *a, **k: {
        "config": {
            "onDemandUsed": {"val": 30}, "onDemandCap": {"val": 100},
            "currentPeriod": {
                "start": (now - timedelta(days=1)).isoformat(),
                "end": (now + timedelta(days=6)).isoformat(),
            },
        },
    })
    snap = _snap(nat.GrokSource().fetch())
    assert snap.windows[0].used_percent == pytest.approx(30.0)


def test_grok_early_period_zero(monkeypatch) -> None:
    class AR:
        def grok_access(self, *, file, force=False):
            from connector.phosphor.authrefresh import Access
            return Access(token="gt")

    monkeypatch.setattr(nat, "AUTH_REFRESH", AR())
    now = NOW
    monkeypatch.setattr(ph_http, "json_get", lambda *a, **k: {
        "config": {"currentPeriod": {
            "start": (now - timedelta(hours=1)).isoformat(),
            "end": (now + timedelta(days=6)).isoformat()}}})
    snap = _snap(nat.GrokSource().fetch())
    assert snap.windows[0].used_percent == 0.0


# ---------------------------------------------------------------------------
# Grok Bot
# ---------------------------------------------------------------------------


def _b32(s: str) -> str:
    # 테스트용 인코더 — 표준 base32
    import base64
    return base64.b32encode(s.encode()).decode().rstrip("=")


def test_base32_decode() -> None:
    assert nat.base32_decode(_b32("sand.client.slice.weekly-usage.cache")) == \
        "sand.client.slice.weekly-usage.cache"
    assert nat.base32_decode("!!!") is None


def test_grokbot_parse() -> None:
    obj = {"value": {"kind": "present", "reading": {"usage": {
        "percentUsed": 23.5,
        "nextResetMs": (NOW.timestamp() + 86400) * 1000,
        "onDemand": {"usedCents": 500, "limitCents": 1000},
        "grokPlanLabel": "Grok Bot Pro Plan",
        "isSandTrial": True,
    }}}}
    ws, plan = nat.GrokBotSource.parse(obj)
    assert ws[0].label == "7D" and ws[0].used_percent == pytest.approx(23.5)
    assert ws[1].label == "EXTRA"
    assert ws[1].measure.kind == "balance"
    assert plan is not None and "Pro" in plan and "Trial" in plan


def test_grokbot_stale_reset_returns_zero() -> None:
    obj = {"value": {"kind": "present", "reading": {"usage": {
        "percentUsed": 80, "nextResetMs": (NOW.timestamp() - 100) * 1000}}}}
    ws, _ = nat.GrokBotSource.parse(obj)
    assert ws[0].used_percent == 0.0 and ws[0].resets_at is None


def test_grokbot_usage_file_slot_match(tmp_path: Path, monkeypatch) -> None:
    folder = tmp_path / "sand-client-persistence"
    folder.mkdir(parents=True)
    # account-slot blob + 두 계정의 usage blob
    (folder / (_b32("sand.client.slice.client-meta.account-slot") + ".blob")).write_text(
        json.dumps({"value": "acctB"}))
    key_a = "sand.client.slice.account.acctA.weekly-usage.cache"
    key_b = "sand.client.slice.account.acctB.weekly-usage.cache"
    (folder / (_b32(key_a) + ".blob")).write_text("{}")
    (folder / (_b32(key_b) + ".blob")).write_text("{}")
    monkeypatch.setattr(nat.GrokBotSource, "folder", staticmethod(lambda: folder))
    f = nat.GrokBotSource.usage_file()
    assert f is not None
    # slot 매칭 → acctB 파일
    assert nat.base32_decode(f.name[:-5]) == key_b


# ---------------------------------------------------------------------------
# Copilot
# ---------------------------------------------------------------------------


def test_copilot_quota(monkeypatch) -> None:
    monkeypatch.setattr(shell, "which", lambda *a, **k: "/usr/bin/gh")
    monkeypatch.setattr(shell, "run", lambda *a, **k: "gh-token")
    monkeypatch.setattr(ph_http, "json_get", lambda *a, **k: {
        "access_type_sku": "copilot_business",
        "copilot_plan": "individual",
        "quota_reset_date_utc": FUTURE,
        "quota_snapshots": {
            "premium_interactions": {"entitlement": 300, "percent_remaining": 40},
            "chat": {"entitlement": 300, "percent_remaining": 90},
            "completions": {"entitlement": 0, "percent_remaining": 100},
        },
    })
    snap = _snap(nat.CopilotSource().fetch())
    assert snap.state == "ok" and snap.plan == "Individual"
    labels = [w.label for w in snap.windows]
    assert labels == ["PREMIUM", "CHAT"]  # entitlement 0은 제외
    assert snap.windows[0].used_percent == pytest.approx(60.0)


def test_copilot_not_logged_in(monkeypatch) -> None:
    monkeypatch.setattr(shell, "which", lambda *a, **k: None)
    snap = _snap(nat.CopilotSource().fetch())
    assert snap.state == "unavailable"


# ---------------------------------------------------------------------------
# Muse
# ---------------------------------------------------------------------------


def test_muse_allowance(monkeypatch) -> None:
    monkeypatch.setattr(shell, "which", lambda *a, **k: "/usr/bin/muse")
    payload = {"schemaVersion": 1, "reason": None, "allowance": {
        "tier": "Muse Code Power Usage",
        "window": {"usedPercent": 25, "resetsAtMs": (NOW.timestamp() + 3600) * 1000},
        "weekly": {"usedPercent": 75, "resetsAtMs": (NOW.timestamp() + 86400) * 1000},
    }}
    monkeypatch.setattr(shell, "run", lambda *a, **k: json.dumps(payload))
    snap = _snap(nat.MuseSource().fetch())
    assert snap.state == "ok" and snap.plan == "Power"
    assert [w.label for w in snap.windows] == ["5H", "7D"]


def test_muse_no_allowance_signed_out(monkeypatch, monkeypatch_home) -> None:
    monkeypatch.setattr(shell, "which", lambda *a, **k: "/usr/bin/muse")
    monkeypatch.setattr(shell, "run",
                        lambda *a, **k: json.dumps({"allowance": None, "reason": "no_allowance"}))
    snap = _snap(nat.MuseSource().fetch())
    assert snap.state == "unavailable"


def test_muse_balance_or_meter() -> None:
    ws = nat.MuseSource.balance_or_meter(
        {"balance": {"remaining": 1200, "total": 5000, "unit": "credits"}}
    )
    assert ws[0].measure.kind == "balance" and ws[0].measure.left == 1200
    ws = nat.MuseSource.balance_or_meter({"usage": {"tokens": 820000, "unit": "tokens"}})
    assert ws[0].measure.kind == "meter"
    assert nat.MuseSource.balance_or_meter({}) == []


@pytest.fixture
def monkeypatch_home(tmp_path, monkeypatch):
    monkeypatch.setattr(nat, "HOME", tmp_path)
    return tmp_path


# ---------------------------------------------------------------------------
# Custom
# ---------------------------------------------------------------------------


def test_custom_source(tmp_path: Path, monkeypatch) -> None:
    cfg = tmp_path / "providers.json"
    cfg.write_text(json.dumps([
        {"id": "perplexity", "name": "Perplexity", "color": "#20B8CD",
         "command": "echo '{\"plan\":\"Pro\",\"windows\":[{\"label\":\"1D\",\"used\":42}]}'"},
        {"id": "bad", "command": "echo 'not json'"},
        {"no_id": True},
    ]))
    def fake_run(path, args, **kw):
        cmd = args[-1] if args else ""
        if "not json" in cmd:
            return "not json"
        return json.dumps({"plan": "Pro", "windows": [{"label": "1D", "used": 42}]})

    monkeypatch.setattr(shell, "run", fake_run)
    src = nat.CustomSource(cfg)
    snaps = src.fetch()
    assert len(snaps) == 2
    ok = snaps[0]
    assert ok.info.name == "Perplexity" and ok.state == "ok"
    assert ok.windows[0].used_percent == pytest.approx(42)
    bad = snaps[1]
    assert bad.state == "error"


def test_native_source_registry() -> None:
    assert nat.native_source("claude") is not None
    assert nat.native_source("nonexistent") is None
    assert set(nat.native_ids()) == {"claude", "codex", "antigravity", "grok",
                                   "grokbot", "copilot", "muse"}


def test_single_helper_error_mapping() -> None:
    snaps = nat.single(ProviderInfo.lookup("x"),
                       lambda: (_ for _ in ()).throw(ProviderError.http(500)))
    assert snaps[0].state == "error"
    snaps = nat.single(ProviderInfo.lookup("x"), lambda: (_ for _ in ()).throw(ValueError("boom")))
    assert snaps[0].state == "error"
