"""UsageHudCollector 검증 — payload 조립·report·백오프·enable 스위치."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from connector.phosphor import keychain
from connector.phosphor.catalog import PROVIDER_CATALOG
from connector.phosphor.collector import UsageHudCollector
from connector.phosphor.models import ProviderInfo, ProviderSnapshot, UsageWindow


@pytest.fixture(autouse=True)
def _isolate_provider_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    """프로바이더 API 키 감지를 호스트 환경에서 격리한다(PT-03).

    ``UsageHudCollector._detected()``는 Detector 결과에 더해 카탈로그 프로바이더의
    API 키 환경변수와 키체인 보유 여부를 합친다. 개발자 PC의 실제 키나 다른 테스트가
    남긴 환경변수가 있으면 ``detected`` 단언이 순서·환경에 따라 깨지므로, 이 파일의
    모든 테스트에서 해당 변수를 제거하고 키체인 조회를 막는다.
    """
    for spec in PROVIDER_CATALOG:
        if spec.api_key_env:
            monkeypatch.delenv(spec.api_key_env, raising=False)
    monkeypatch.setattr(keychain, "api_key_exists", lambda spec: False)


class FakeHTTP:
    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.posts: list[tuple[str, dict[str, Any]]] = []

    def post_json(self, path: str, payload: dict[str, Any]):
        self.posts.append((path, payload))
        return self.status, {"accepted": True}


class FakeDetector:
    def __init__(self, found: dict[str, str]) -> None:
        self._found = found

    def detected(self, specs=None) -> dict[str, str]:
        return dict(self._found)


class FakeSource:
    def __init__(self, snapshots: list[ProviderSnapshot]) -> None:
        self._snapshots = snapshots
        self.calls = 0

    def fetch(self) -> list[ProviderSnapshot]:
        self.calls += 1
        return self._snapshots


def _ok_snapshot(pid: str = "claude") -> ProviderSnapshot:
    return ProviderSnapshot(
        info=ProviderInfo.lookup(pid),
        state="ok",
        windows=[UsageWindow(label="5H", used_percent=50)],
        plan="Pro",
    )


def _collector(
    tmp_path: Path, *, http=None, detected=None, sources=None, data_enabled: bool = False, **kw
) -> UsageHudCollector:
    interval = kw.pop("interval_seconds", 180)
    return UsageHudCollector(
        http or FakeHTTP(),
        state_dir=tmp_path / "hud",
        interval_seconds=interval,
        detector=FakeDetector(detected if detected is not None else {"claude": "bin claude"}),
        sources=sources,
        data_enabled=data_enabled,
        **kw,
    )


def test_detection_isolated_from_host_env(tmp_path: Path) -> None:
    """호스트 API 키 환경변수·키체인이 detected에 섞이지 않는다(PT-03)."""
    c = _collector(tmp_path, sources={"claude": FakeSource([_ok_snapshot()]), "__custom__": None})
    assert c._detected() == {"claude": "bin claude"}


def test_detection_includes_api_key_env_when_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """격리 픽스처가 동작을 바꾸지 않는다 — API 키 환경변수가 있으면 감지된다."""
    spec = next(s for s in PROVIDER_CATALOG if s.api_key_env and s.id != "claude")
    monkeypatch.setenv(spec.api_key_env, "dummy-value")
    c = _collector(tmp_path, sources={"claude": FakeSource([_ok_snapshot()]), "__custom__": None})
    found = c._detected()
    assert found.get(spec.id) == f"${spec.api_key_env}"


def test_payload_shape(tmp_path: Path) -> None:
    src = FakeSource([_ok_snapshot()])
    c = _collector(tmp_path, sources={"claude": src, "__custom__": None})
    payload = c.build_payload()
    assert payload["agent_version"] == "011-connector"
    assert payload["detected"] == {"claude": "bin claude"}
    assert payload["snapshots"][0]["instance"] == "claude"
    assert payload["snapshots"][0]["state"] == "ok"
    assert payload["snapshots"][0]["windows"][0]["label"] == "5H"
    # 데이터 모듈 비활성(테스트 기본) — 빈 섹션은 키 자체를 생략한다.
    for key in ("token_daily", "accounts", "billing_screens", "devstats"):
        assert key not in payload
    # 자격증명/토큰 필드가 payload에 없어야 한다
    blob = json.dumps(payload)
    for forbidden in (
        "accessToken",
        "access_token",
        "refresh_token",
        "refreshToken",
        "Authorization",
        "Bearer",
    ):
        assert forbidden not in blob


def test_report_once_success_persists(tmp_path: Path) -> None:
    http = FakeHTTP(status=200)
    c = _collector(
        tmp_path, http=http, sources={"claude": FakeSource([_ok_snapshot()]), "__custom__": None}
    )
    assert c.report_once() is True
    assert http.posts[0][0] == "/api/v1/connectors/self/usage/report"
    state = json.loads((tmp_path / "hud" / "usage-hud.json").read_text())
    assert state["payload"]["snapshots"][0]["instance"] == "claude"
    assert c.last_error == "" and c._fails == 0


def test_report_once_http_failure_backoff(tmp_path: Path) -> None:
    http = FakeHTTP(status=500)
    c = _collector(
        tmp_path, http=http, sources={"claude": FakeSource([_ok_snapshot()]), "__custom__": None}
    )
    assert c.report_once() is False
    assert c._fails == 1 and c.last_error == "HTTP 500"
    # 상태 파일은 성공 시에만 기록된다
    assert not (tmp_path / "hud" / "usage-hud.json").exists()


def test_report_once_network_error(tmp_path: Path) -> None:
    class BadHTTP:
        def post_json(self, path, payload):
            raise OSError("conn refused")

    c = _collector(
        tmp_path,
        http=BadHTTP(),
        sources={"claude": FakeSource([_ok_snapshot()]), "__custom__": None},
    )
    assert c.report_once() is False
    assert "conn refused" in c.last_error


def test_disabled_skips_in_run_but_collect_works(tmp_path: Path) -> None:
    c = _collector(tmp_path, sources={"claude": FakeSource([_ok_snapshot()]), "__custom__": None})
    c.set_enabled(False)
    assert not c.enabled
    # build_payload는 enabled와 무관하게 동작(수동 호출)
    assert c.build_payload()["snapshots"]


def test_undetected_provider_not_fetched(tmp_path: Path) -> None:
    src = FakeSource([_ok_snapshot("codex")])
    c = _collector(
        tmp_path, detected={"codex": "bin codex"}, sources={"codex": src, "__custom__": None}
    )
    payload = c.build_payload()
    assert [s["instance"] for s in payload["snapshots"]] == ["codex"]
    assert src.calls == 1


def test_source_crash_isolated(tmp_path: Path) -> None:
    class Boom:
        def fetch(self):
            raise RuntimeError("boom")

    good = FakeSource([_ok_snapshot("codex")])
    c = _collector(
        tmp_path,
        detected={"claude": "x", "codex": "y"},
        sources={"claude": Boom(), "codex": good, "__custom__": None},
    )
    payload = c.build_payload()
    assert [s["instance"] for s in payload["snapshots"]] == ["codex"]


def test_custom_source_always_runs(tmp_path: Path) -> None:
    custom = FakeSource([_ok_snapshot("perplexity")])
    c = _collector(tmp_path, detected=set(), sources={"__custom__": custom})
    payload = c.build_payload()
    assert payload["snapshots"][0]["instance"] == "perplexity"


def test_run_loop_starts_and_stops(tmp_path: Path) -> None:
    http = FakeHTTP()
    c = _collector(
        tmp_path,
        http=http,
        interval_seconds=30,
        sources={"claude": FakeSource([_ok_snapshot()]), "__custom__": None},
    )
    c.start()
    try:
        import time

        deadline = time.time() + 5
        while not http.posts and time.time() < deadline:
            time.sleep(0.05)
        assert http.posts, "first report should happen immediately"
    finally:
        c.stop(timeout=5)
    assert not c._thread or not c._thread.is_alive()


def test_payload_data_sections_wired(tmp_path: Path, monkeypatch) -> None:
    """data_enabled=True면 token_daily/slow 섹션이 payload에 실린다."""
    import connector.phosphor.collector as coll

    monkeypatch.setattr(
        coll,
        "_token_daily_rows",
        lambda state_dir: [
            {
                "day": "2026-01-01",
                "source": "claude",
                "model": "m",
                "input": 1,
                "output": 2,
                "cache_read": 0,
                "cache_write": 0,
                "logged_cost": "0.01",
            }
        ],
    )
    monkeypatch.setattr(
        coll,
        "_slow_sections",
        lambda state_dir, detected, overrides: {
            "accounts": [
                {
                    "instance": "claude",
                    "provider": "claude",
                    "account": {"plan": "Pro", "source": "t"},
                }
            ],
            "billing_screens": {"claude": {"plan": "Pro"}},
            "devstats": {"login": "octocat", "merged_today": 1},
            "extra_snapshots": [_ok_snapshot("gemini")],
            "detected": {"claude": "bin claude", "ollama": "port 11434"},
        },
    )
    c = _collector(
        tmp_path,
        data_enabled=True,
        sources={"claude": FakeSource([_ok_snapshot()]), "__custom__": None},
    )
    payload = c.build_payload()
    assert payload["token_daily"][0]["day"] == "2026-01-01"
    assert payload["accounts"][0]["instance"] == "claude"
    assert payload["billing_screens"]["claude"]["plan"] == "Pro"
    assert payload["devstats"]["login"] == "octocat"
    # registry detected가 기본 detected에 병합된다
    assert payload["detected"]["ollama"] == "port 11434"
    # extra 소스 스냅샷이 snapshots에 합산된다
    assert {s["instance"] for s in payload["snapshots"]} == {"claude", "gemini"}


def test_payload_slow_sections_cached(tmp_path: Path, monkeypatch) -> None:
    """slow 섹션은 SLOW_INTERVAL 내 재수집하지 않고 캐시를 재전송한다."""
    import connector.phosphor.collector as coll

    calls = {"n": 0}

    def fake_slow(state_dir, detected, overrides):
        calls["n"] += 1
        return {"devstats": {"login": "octocat", "n": calls["n"]}}

    monkeypatch.setattr(coll, "_token_daily_rows", lambda state_dir: [])
    monkeypatch.setattr(coll, "_slow_sections", fake_slow)
    c = _collector(
        tmp_path,
        data_enabled=True,
        sources={"claude": FakeSource([_ok_snapshot()]), "__custom__": None},
    )
    p1 = c.build_payload()
    p2 = c.build_payload()
    assert calls["n"] == 1
    assert p1["devstats"]["n"] == 1 and p2["devstats"]["n"] == 1


def test_clean_screen_reading_strips_secrets() -> None:
    """billing_screens는 허용 키만 남기고 api_key 등 비밀값을 버린다."""
    from connector.phosphor.collector import _clean_screen_reading

    reading = {
        "checkedAt": "2026-01-01T00:00:00Z",
        "plan": "Pro",
        "monthlyPrice": 20.0,
        "api_key": "sk-secret",
        "Authorization": "Bearer x",
        "credits": [{"title": "reset", "amount": "5", "expires": "...", "token": "leak"}],
    }
    out = _clean_screen_reading(reading)
    assert out is not None
    assert out["plan"] == "Pro" and out["monthlyPrice"] == 20.0
    assert "api_key" not in out and "Authorization" not in out
    assert out["credits"] == [{"title": "reset", "amount": "5", "expires": "..."}]
    assert _clean_screen_reading("not-a-dict") is None


def test_token_daily_budget_trims_oldest(tmp_path: Path, monkeypatch) -> None:
    """직렬화 예산 초과 시 가장 오래된 행부터 버린다."""
    import connector.phosphor.collector as coll
    from connector.phosphor import logscanner

    rows = [
        {
            "day": f"2026-01-{d:02d}",
            "source": "claude",
            "model": "m" * 50,
            "input": 10**12,
            "output": 10**12,
            "cache_read": 0,
            "cache_write": 0,
            "logged_cost": None,
        }
        for d in range(1, 29)
    ]
    # 예산을 강제로 낮춰 trim 경로를 결정론적으로 만든다.
    monkeypatch.setattr(coll, "_TOKEN_DAILY_BUDGET", 3000)
    monkeypatch.setattr(logscanner, "to_report_rows", lambda ledger, **kw: rows)
    monkeypatch.setattr(logscanner, "scan_if_due", lambda **kw: object())
    out = coll._token_daily_rows(tmp_path)
    assert len(out) < len(rows)
    assert out[-1]["day"] == "2026-01-28"  # 최신 행은 유지
    assert all(r["day"] >= out[0]["day"] for r in out)


def test_stop_keeps_thread_reference_while_alive(tmp_path: Path) -> None:
    """수집이 길어 join이 타임아웃돼도 _thread 참조를 유지해 이중 기동을 막는다."""
    import threading

    c = _collector(tmp_path, sources={"__custom__": None})
    ev = threading.Event()
    t = threading.Thread(target=ev.wait, daemon=True)
    t.start()
    c._thread = t
    c.stop(timeout=0.05)
    assert c._thread is t and t.is_alive()
    ev.set()
    t.join(2)


def test_apply_log_fallback_replaces_unavailable(tmp_path: Path, monkeypatch) -> None:
    """claude unavailable + localLogs 보유 → 로그 미터 스냅샷으로 교체."""
    import connector.phosphor.collector as coll
    import connector.phosphor.extra_sources as extra_sources
    from connector.phosphor.models import ProviderSnapshot

    unavailable = ProviderSnapshot(
        info=ProviderInfo.lookup("claude"), state="unavailable",
        state_message="Claude Code not logged in",
    )
    ok_other = _ok_snapshot("codex")
    logs = {"today": {"claude": {"tokens": 10}}, "week": {"claude": {"tokens": 100, "cost": 0.5}}}
    calls: list[str] = []

    def fake_fetch(spec, evidence=None, logs=None, **kw):
        calls.append(spec.id)
        return [ProviderSnapshot(info=ProviderInfo.lookup("claude"), state="ok",
                                 windows=[UsageWindow(label="TODAY")])]

    monkeypatch.setattr(extra_sources, "fetch_extra", fake_fetch)
    out = coll._apply_log_fallback([unavailable, ok_other], {"claude": "~/x"}, logs)
    assert calls == ["claude"]
    assert [s.info.id for s in out] == ["claude", "codex"]
    assert out[0].state == "ok"


def test_apply_log_fallback_keeps_error_when_fallback_empty(
    tmp_path: Path, monkeypatch
) -> None:
    """폴백이 ok 데이터를 못 만들면 원래 error 상태를 유지 — 서버 last-good 보호."""
    import connector.phosphor.collector as coll
    import connector.phosphor.extra_sources as extra_sources
    from connector.phosphor.models import ProviderSnapshot

    errored = ProviderSnapshot(
        info=ProviderInfo.lookup("claude"), state="error",
        state_message="HTTP 503",
    )

    def fake_fetch(spec, evidence=None, logs=None, **kw):
        return [ProviderSnapshot(
            info=ProviderInfo.lookup("claude"), state="unavailable",
            state_message="no token usage in its logs",
        )]

    monkeypatch.setattr(extra_sources, "fetch_extra", fake_fetch)
    out = coll._apply_log_fallback([errored], {"claude": "~/x"}, {"week": {}})
    assert len(out) == 1
    assert out[0] is errored


def test_apply_log_fallback_keeps_ok_and_non_logspec(tmp_path: Path, monkeypatch) -> None:
    """ok 스냅샷·localLogs 없는 프로바이더는 건드리지 않는다."""
    import connector.phosphor.collector as coll
    import connector.phosphor.extra_sources as extra_sources

    monkeypatch.setattr(
        extra_sources, "fetch_extra",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not be called")),
    )
    snaps = [_ok_snapshot("claude"), _ok_snapshot("codex")]
    assert coll._apply_log_fallback(snaps, {}, {"x": 1}) == snaps
