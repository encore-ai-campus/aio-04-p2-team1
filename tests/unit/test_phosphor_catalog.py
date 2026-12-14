"""phosphor catalog 포팅 검증 — ProviderSpec/Detector/ProviderSelection."""

from __future__ import annotations

from connector.phosphor.catalog import (
    PROVIDER_CATALOG,
    DataSource,
    Detector,
    ProviderSelection,
    StatusFeed,
    spec,
)


def test_catalog_has_native_providers() -> None:
    ids = {s.id for s in PROVIDER_CATALOG}
    for pid in ("claude", "codex", "antigravity", "grok", "grokbot",
                "copilot", "muse"):
        assert pid in ids
    assert len(PROVIDER_CATALOG) >= 28  # 원본 ~30종 포팅


def test_spec_lookup_and_keychain_service() -> None:
    s = spec("claude")
    assert s is not None and s.name == "Claude Code"
    assert s.keychain_service == "Phosphor: claude"
    assert spec("NOPE") is None
    assert spec("CLAUDE") is spec("claude")  # 소문자 정규화


def test_api_key_specs() -> None:
    or_spec = spec("openrouter")
    assert or_spec is not None
    assert DataSource.API_KEY in or_spec.sources
    assert or_spec.api_key_env == "OPENROUTER_API_KEY"
    gemini = spec("gemini-api")
    assert gemini is not None and gemini.api_key_env == "GEMINI_API_KEY"


class FakeProbe:
    def __init__(self, files: set[str], execs: set[str]) -> None:
        self._files = files
        self._execs = execs

    def exists(self, path: str) -> bool:
        return path in self._files

    def is_executable(self, path: str) -> bool:
        return path in self._execs


def test_detector_evidence_order() -> None:
    home = "/home/u"
    probe = FakeProbe(
        files={f"{home}/.codex", "/Applications/Cursor.app"},
        execs={"/opt/homebrew/bin/claude"},
    )
    det = Detector(home=home, environment_path="/usr/bin", probe=probe)
    # 바이너리 → "bin claude"
    assert det.evidence(spec("claude")) == "bin claude"
    # 홈 상대 경로 → "~/.codex"
    assert det.evidence(spec("codex")) == "~/.codex"
    # 앱 번들 → "app Cursor.app"
    assert det.evidence(spec("cursor")) == "app Cursor.app"
    # 아무것도 없으면 None
    assert det.evidence(spec("grok")) is None


def test_detector_detected_map() -> None:
    det = Detector(home="/home/u", environment_path="",
                   probe=FakeProbe(files=set(), execs={"/usr/bin/gemini"}))
    found = det.detected()
    assert found.get("gemini") == "bin gemini"
    assert "claude" not in found


def test_provider_selection_overrides() -> None:
    catalog = list(PROVIDER_CATALOG)
    detected = {"claude", "codex"}
    # override 없으면 detected만
    assert ProviderSelection.enabled(catalog, detected) == ["claude", "codex"] \
        or set(ProviderSelection.enabled(catalog, detected)) == {"claude", "codex"}
    # override true → 미설치도 활성, false → 설치돼도 비활성
    enabled = ProviderSelection.enabled(
        catalog, detected, {"claude": False, "grok": True})
    assert "claude" not in enabled
    assert "grok" in enabled
    assert "codex" in enabled


def test_status_ref_and_screen_only() -> None:
    s = spec("claude")
    assert s is not None and s.status is not None
    assert s.status.feed == StatusFeed.ANTHROPIC
    cursor = spec("cursor")
    assert cursor is not None and cursor.screen_only
