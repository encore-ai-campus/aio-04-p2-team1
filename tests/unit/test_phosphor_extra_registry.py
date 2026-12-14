"""extra_sources.py + registry.py 테스트 — 전부 주입, 네트워크/실제 바이너리 없음."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from connector.phosphor import _core as core
from connector.phosphor import extra_sources as xs
from connector.phosphor import registry as rg


def _snap_state(snaps: list) -> tuple[str, str | None, str | None]:
    s = snaps[0]
    return s.state, s.state_message, s.plan


class TestInstalled:
    def test_screen_only_web_message(self):
        spec = core.catalog_spec("warp")
        snaps = xs.fetch_extra(spec)
        state, msg, _ = _snap_state(snaps)
        assert state == "idle" and "Web only" in (msg or "")

    def test_evidence_installed(self):
        spec = core.catalog_spec("warp")
        snaps = xs.fetch_extra(spec, evidence="app Warp.app")
        state, msg, _ = _snap_state(snaps)
        assert state == "idle" and "Installed" in (msg or "")

    def test_billing_screens_evidence(self):
        spec = core.catalog_spec("cursor")
        snaps = xs.fetch_extra(spec, evidence="billing-screens.json")
        state, msg, _ = _snap_state(snaps)
        assert state == "idle" and "billing screen" in (msg or "")

    def test_not_found_unavailable(self):
        spec = core.ProviderSpec(
            id="custom-x",
            name="X",
            monogram="X",
            color_hex="#fff",
            category="cli",
            sources=frozenset(),
        )
        snaps = xs.fetch_extra(spec)
        state, msg, _ = _snap_state(snaps)
        assert state == "unavailable" and "not found" in (msg or "")


class TestLogUsage:
    def test_tokens_reported(self):
        spec = core.catalog_spec("cline")
        logs = {
            "scanned_at": "2026-01-20T00:00:00Z",
            "today": {"cline": {"tokens": 500}},
            "week": {"cline": {"tokens": 9000, "cost": 1.23}},
        }
        snaps = xs.fetch_extra(spec, logs=logs)
        s = snaps[0]
        assert s.state == "ok"
        labels = [w.label for w in s.windows]
        assert labels == ["TODAY", "7D", "7D EST"]

    def test_empty_logs_idle(self):
        spec = core.catalog_spec("roo")
        snaps = xs.fetch_extra(spec, logs={"scanned_at": "x"}, evidence="ext")
        state, msg, _ = _snap_state(snaps)
        assert state == "idle" and "no token usage" in (msg or "")

    def test_not_scanned_unavailable(self):
        spec = core.catalog_spec("gemini")
        snaps = xs.fetch_extra(spec, logs={})
        state, _, _ = _snap_state(snaps)
        assert state == "unavailable"


class TestLmStudio:
    def test_models_count(self):
        src = xs.ExtraSource(
            spec=core.catalog_spec("lmstudio"),
            http_get=lambda url, **kw: {"data": [{"id": "a"}, {"id": "b"}]},
            env={},
        )
        snaps = src.fetch()
        assert snaps[0].state == "ok"
        assert snaps[0].windows[0].measure.used == 2

    def test_down(self):
        src = xs.ExtraSource(
            spec=core.catalog_spec("lmstudio"),
            http_get=lambda url, **kw: (_ for _ in ()).throw(RuntimeError()),
            env={},
        )
        assert _snap_state(src.fetch())[0] == "idle"


class TestApiKeySources:
    def test_openrouter(self, monkeypatch):
        monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")

        def get(url, **kw):
            if url.endswith("/credits"):
                return {"data": {"total_credits": 100, "total_usage": 30}}
            return {
                "data": {
                    "limit": 50,
                    "limit_remaining": 20,
                    "usage_daily": 1.5,
                    "usage_monthly": 10.0,
                    "is_free_tier": False,
                }
            }

        src = xs.ExtraSource(spec=core.catalog_spec("openrouter"), http_get=get, env={})
        snaps = src.fetch()
        s = snaps[0]
        assert s.state == "ok" and s.plan == "Pay as you go"
        labels = [w.label for w in s.windows]
        assert labels == ["CREDIT", "KEY", "1D", "30D"]
        credit = s.windows[0]
        assert credit.measure.left == pytest.approx(70.0)

    def test_openrouter_no_key(self, monkeypatch):
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        src = xs.ExtraSource(
            spec=core.catalog_spec("openrouter"), http_get=lambda *a, **k: {}, env={}
        )
        state, _, _ = _snap_state(src.fetch())
        assert state == "unavailable"

    def test_openai_cost_month(self, monkeypatch):
        monkeypatch.setenv("OPENAI_ADMIN_KEY", "sk-admin")

        def get(url, **kw):
            return {
                "data": [{"results": [{"amount": {"value": 1.5}}, {"amount": {"value": 2.5}}]}],
                "has_more": False,
                "next_page": None,
            }

        src = xs.ExtraSource(spec=core.catalog_spec("openai-api"), http_get=get, env={})
        snaps = src.fetch()
        s = snaps[0]
        assert s.state == "ok" and s.plan == "API · this month"
        assert s.windows[0].label == "MONTH"
        assert s.windows[0].measure.used == pytest.approx(4.0)

    def test_anthropic_cost_cents(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_ADMIN_KEY", "sk-ant")

        def get(url, **kw):
            return {
                "data": [{"results": [{"amount": "1234"}, {"amount": "66"}]}],
                "has_more": False,
                "next_page": None,
            }

        src = xs.ExtraSource(spec=core.catalog_spec("anthropic-api"), http_get=get, env={})
        snaps = src.fetch()
        assert snaps[0].windows[0].measure.used == pytest.approx(13.0)

    def test_openai_pagination_cap(self, monkeypatch):
        monkeypatch.setenv("OPENAI_ADMIN_KEY", "k")
        pages = iter(
            [
                {
                    "data": [{"results": [{"amount": {"value": 1}}]}],
                    "has_more": True,
                    "next_page": f"p{i}",
                }
                for i in range(10)
            ]
        )

        def get(url, **kw):
            return next(pages)

        src = xs.ExtraSource(spec=core.catalog_spec("openai-api"), http_get=get, env={})
        snaps = src.fetch()
        # 5페이지 상한
        assert snaps[0].windows[0].measure.used == pytest.approx(5.0)

    def test_gemini_api_key_works(self, monkeypatch):
        monkeypatch.setenv("GEMINI_API_KEY", "g-key")
        src = xs.ExtraSource(
            spec=core.catalog_spec("gemini-api"),
            http_get=lambda url, **kw: {"models": [{}, {}, {}]},
            env={},
        )
        state, msg, _ = _snap_state(src.fetch())
        assert state == "idle" and "3 models" in (msg or "")

    def test_gemini_api_no_key(self, monkeypatch):
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        src = xs.ExtraSource(
            spec=core.catalog_spec("gemini-api"), http_get=lambda *a, **k: {}, env={}
        )
        assert _snap_state(src.fetch())[0] == "unavailable"


class TestVertex:
    def test_no_gcloud(self):
        src = xs.ExtraSource(
            spec=core.catalog_spec("vertex"), shell_which=lambda n, e=None: None, env={}
        )
        state, msg, _ = _snap_state(src.fetch())
        assert state == "unavailable" and "gcloud" in (msg or "")

    def test_no_project(self):
        src = xs.ExtraSource(
            spec=core.catalog_spec("vertex"),
            shell_which=lambda n, e=None: "/usr/bin/gcloud",
            shell_run=lambda p, a, timeout=20.0: "(unset)",
            env={},
        )
        state, msg, _ = _snap_state(src.fetch())
        assert state == "idle" and "no project" in (msg or "")

    def test_project_set_idle_note(self):
        src = xs.ExtraSource(
            spec=core.catalog_spec("vertex"),
            shell_which=lambda n, e=None: "/usr/bin/gcloud",
            shell_run=lambda p, a, timeout=20.0: "my-proj",
            env={},
        )
        state, msg, _ = _snap_state(src.fetch())
        assert state == "idle" and "BigQuery" in (msg or "")


class TestSafeError:
    def test_redacts_secrets(self):
        e = RuntimeError(
            "401 Unauthorized: Authorization: Bearer sk-abcdef1234567890 "
            "api_key=ghp_ABCDEFGHIJKLMNOP token=tok_12345 "
            "github_pat_11ABCDEFG0_abcdefghijklmnop "
            "anthropic sk-ant-api03-XXXXXXXXXXXXXXXXXXXXXXXX"
        )
        out = core.safe_error(e)
        for secret in (
            "sk-abcdef1234567890",
            "ghp_ABCDEFGHIJKLMNOP",
            "tok_12345",
            "github_pat_11ABCDEFG0_abcdefghijklmnop",
            "sk-ant-api03-XXXXXXXXXXXXXXXXXXXXXXXX",
        ):
            assert secret not in out
        assert "Bearer" in out  # 키 이름은 남기고 값만 가린다
        assert "401" in out
        # ProviderError 경로도 같은 스크러빙을 거친다
        snap = core.single(
            core.provider_info("warp"),
            lambda: (_ for _ in ()).throw(
                core.ProviderError.parse("Authorization: Bearer sk-ant-secret99")
            ),
        )
        assert "sk-ant-secret99" not in snap[0].state_message

    def test_normal_message_untouched(self):
        assert core.safe_error(ValueError("bad json")) == "bad json"
        assert core.safe_error("monkey=banana token expired") == "monkey=banana token expired"


# ---------------------------------------------------------------------------
# registry.py
# ---------------------------------------------------------------------------


class _Probe:
    """exists/is_executable만 구현하는 가짜 Detector probe."""

    def __init__(self, exists: set[str], execs: set[str] | None = None):
        self._exists = exists
        self._execs = execs or set()

    def exists(self, path: str) -> bool:
        return path in self._exists

    def is_executable(self, path: str) -> bool:
        return path in self._execs


@pytest.fixture
def registry(tmp_path: Path, monkeypatch) -> rg.ProviderRegistry:
    monkeypatch.setattr(core, "_security_find", lambda *a, **k: None)  # 키체인 조회 차단
    r = rg.ProviderRegistry(home=tmp_path, config_dir=tmp_path / "cfg", env={})
    return r


class TestRegistry:
    def test_extras_exclude_natives(self, registry: rg.ProviderRegistry):
        ids = {s.id for s in registry.extras}
        assert ids and not (ids & rg.NATIVE_PROVIDERS)
        assert "cursor" in ids and "lmstudio" in ids

    def test_is_enabled_and_toggle(self, registry: rg.ProviderRegistry):
        detected = {"cursor": "app Cursor.app"}
        assert registry.is_enabled("cursor", detected=detected)
        assert not registry.is_enabled("kimi", detected=detected)
        ov = registry.toggle("cursor", {}, detected)
        assert ov == {"cursor": False}
        assert registry.is_enabled("cursor", overrides=ov, detected=detected) is False
        # 원본 불변
        assert registry.toggle("cursor", ov, detected) == {"cursor": True}

    def test_enabled_extras(self, registry: rg.ProviderRegistry):
        registry.detected = {"cursor": "app", "lmstudio": "bin lms"}
        on = {s.id for s in registry.enabled_extras()}
        assert on == {"cursor", "lmstudio"}
        on = {s.id for s in registry.enabled_extras({"lmstudio": False, "kimi": True})}
        assert on == {"cursor", "kimi"}

    def test_rescan_detects_and_screens(
        self, registry: rg.ProviderRegistry, tmp_path: Path, monkeypatch
    ):
        home = tmp_path
        # ~/.kimi-code 경로 존재 → kimi 감지
        (home / ".kimi-code").mkdir()
        registry._probe = _Probe(exists={f"{home}/.kimi-code"})
        # billing-screens.json → cursor 감지
        cfg = tmp_path / "cfg"
        cfg.mkdir()
        (cfg / "billing-screens.json").write_text(
            json.dumps({"cursor": {"checkedAt": "2026-01-19T00:00:00Z", "plan": "Pro"}})
        )
        found = registry.rescan(now="2026-01-20")
        assert found["kimi"] == "~/.kimi-code"
        assert found["cursor"] == "billing-screens.json"
        assert registry.detected_at == "2026-01-20"

    def test_rescan_env_api_key(self, registry: rg.ProviderRegistry, monkeypatch):
        registry.env = {"OPENROUTER_API_KEY": "sk-x"}
        found = registry.rescan()
        assert found["openrouter"] == "$OPENROUTER_API_KEY"

    def test_report_shape(self, registry: rg.ProviderRegistry, tmp_path: Path):
        accts = tmp_path / "cfg"
        accts.mkdir()
        (accts / "accounts.json").write_text(
            json.dumps({"profiles": [{"provider": "codex", "name": "Work", "home": "~/.codex-w"}]})
        )
        registry.load_profiles()
        registry.detected = {"cursor": "app"}
        rep = registry.report()
        assert rep["detected"] == {"cursor": "app"}
        assert rep["enabled_extras"] == ["cursor"]
        assert rep["profiles"][0]["id"] == "codex@work"
        assert rep["profile_problems"] == []
