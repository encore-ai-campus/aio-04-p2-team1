"""US3/T041 — capability 게이트 단위 테스트 (UT-004, UT-005).

- 조합별(client, version, os, asset_type, action) 판정 — verified_auto
  정확 조합만 쓰기 허용.
- guided/manual/investigating/unsupported·버전 미확인·증거 부재는
  쓰기 거부 + 안내 경로만.
- 문서 확인만으로 verified_auto 부여 불가 — evidence_ref 필수.
"""

from __future__ import annotations

import pytest

from agentcenter.services.capability_exp import (
    CapabilityRecordError,
    evaluate_capability,
    record_capability_experiment,
)
from agentcenter.store.db import Store


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "cap.db")
    yield s
    s.close()


def _experiment(**overrides):
    base = {
        "service": "claude",
        "client": "claude-code",
        "version": "1.0.0",
        "os": "windows",
        "asset_type": "skill",
        "action": "install",
        "support_level": "verified_auto",
        "official_reference": "https://docs.example.com/skills#install",
        "evidence_ref": "experiments/IT-022_windows_skill.md#run-1",
        "reviewer": "qa",
    }
    base.update(overrides)
    return base


def _record(store: Store, **overrides):
    return record_capability_experiment(store, _experiment(**overrides))


# ---------- 기록 경로 (T044, US3 AC-5) ----------


def test_record_verified_auto_requires_evidence(store):
    """문서 확인만으로 verified_auto 부여 불가 — evidence_ref 없으면 거부."""
    with pytest.raises(CapabilityRecordError):
        _record(store, evidence_ref="")


def test_record_missing_required_fields_rejected(store):
    with pytest.raises(CapabilityRecordError):
        record_capability_experiment(store, {"client": "claude-code"})


def test_record_unknown_support_level_rejected(store):
    with pytest.raises(CapabilityRecordError):
        _record(store, support_level="yolo_auto")


def test_record_persists_section8_fields(store):
    out = _record(store)
    row = out["record"]
    assert row["client_family"] == "claude-code"
    assert row["action"] == "install"
    assert row["os"] == "windows"
    assert row["asset_type"] == "skill"
    assert row["support_level"] == "verified_auto"
    assert row["version_range"] == "1.0.0"  # 정확 버전이 기본 범위
    assert row["evidence_ref"].startswith("experiments/IT-022")
    assert row["verified_at"]
    exp = out["experiment"]
    # §8 항목이 정규화 레코드에 보존된다
    assert exp["service"] == "claude"
    assert exp["official_reference"].startswith("https://")
    assert exp["record_format"].startswith("19_플랫폼")


def test_normalize_keeps_guided_without_evidence(store):
    """guided 등 비자동 레벨은 evidence 없이도 기록 가능(verified=False)."""
    out = _record(store, support_level="guided", evidence_ref="")
    assert out["record"]["support_level"] == "guided"
    assert not out["record"]["verified_at"]


# ---------- 조합별 판정 (UT-004) ----------


def test_verified_auto_exact_combo_allowed(store):
    _record(store)
    verdict = evaluate_capability(
        store,
        client_family="claude-code",
        action="install",
        version="1.0.0",
        os="windows",
        asset_type="skill",
    )
    assert verdict["allowed"] is True
    assert verdict["mode"] == "auto"
    assert verdict["matched_record"]["support_level"] == "verified_auto"


def test_version_mismatch_denied(store):
    """정확 버전이 다르면 미검증 — 버전 미확인 쓰기 거부(UT-004)."""
    _record(store)
    verdict = evaluate_capability(
        store,
        client_family="claude-code",
        action="install",
        version="2.0.0",
        os="windows",
        asset_type="skill",
    )
    assert verdict["allowed"] is False
    assert verdict["mode"] == "unverified"


def test_os_asset_action_mismatch_denied(store):
    _record(store)
    for kwargs in (
        {"os": "linux"},
        {"asset_type": "mcp"},
        {"action": "remove"},
    ):
        base = {
            "client_family": "claude-code",
            "action": "install",
            "version": "1.0.0",
            "os": "windows",
            "asset_type": "skill",
        }
        base.update(kwargs)
        verdict = evaluate_capability(store, **base)
        assert verdict["allowed"] is False, kwargs


def test_no_record_denied(store):
    verdict = evaluate_capability(
        store,
        client_family="chatgpt-web",
        action="install",
        version="",
        os="web",
        asset_type="skill",
    )
    assert verdict["allowed"] is False
    assert verdict["mode"] == "unverified"
    assert verdict["guidance"]["write_issued"] is False


def test_verified_auto_without_verified_at_denied(store):
    """upsert 직접 호출로 verified_at 없는 verified_auto → 쓰기 거부."""
    store.upsert_capability_record(
        client_family="claude-code",
        action="install",
        support_level="verified_auto",
        version_range="1.0.0",
        os="windows",
        asset_type="skill",
        evidence_ref="some-ref",
        verified=False,
    )
    verdict = evaluate_capability(
        store,
        client_family="claude-code",
        action="install",
        version="1.0.0",
        os="windows",
        asset_type="skill",
    )
    assert verdict["allowed"] is False
    assert "verification_evidence_missing" in verdict["reasons"]


# ---------- 안내·수동 분리 (UT-005) ----------


@pytest.mark.parametrize(
    ("level", "mode", "path"),
    [
        ("guided", "guided", "guided_steps"),
        ("manual", "manual", "manual_registration"),
        ("investigating", "investigating", "investigation_pending"),
        ("unsupported", "unsupported", "not_supported"),
    ],
)
def test_non_auto_levels_guidance_only(store, level, mode, path):
    """guided/manual/investigating/unsupported 모두 쓰기 거부 + 안내."""
    _record(store, support_level=level, evidence_ref="")
    verdict = evaluate_capability(
        store,
        client_family="claude-code",
        action="install",
        version="1.0.0",
        os="windows",
        asset_type="skill",
    )
    assert verdict["allowed"] is False
    assert verdict["mode"] == mode
    assert verdict["guidance"]["write_issued"] is False
    assert verdict["guidance"]["path"] == path


def test_version_range_matching(store):
    """version_range '>=1.0,<2.0' — 범위 안 버전만 매칭."""
    _record(store, version="1.5.0", version_range=">=1.0,<2.0")
    ok = evaluate_capability(
        store,
        client_family="claude-code",
        action="install",
        version="1.5.2",
        os="windows",
        asset_type="skill",
    )
    assert ok["allowed"] is True
    bad = evaluate_capability(
        store,
        client_family="claude-code",
        action="install",
        version="2.1.0",
        os="windows",
        asset_type="skill",
    )
    assert bad["allowed"] is False


def test_org_record_overrides_global(store):
    """동일 자연키에서 조직 레코드가 전역을 덮어쓴다."""
    org = store.create_organization("OrgCap")
    org_id = str(org["id"])
    _record(store, support_level="manual", evidence_ref="", organization_id="")
    _record(
        store,
        support_level="verified_auto",
        organization_id=org_id,
    )
    verdict = evaluate_capability(
        store,
        client_family="claude-code",
        action="install",
        version="1.0.0",
        os="windows",
        asset_type="skill",
        organization_id=org_id,
    )
    assert verdict["allowed"] is True
    # 다른 조직 컨텍스트에서는 전역 manual만 보인다
    other = evaluate_capability(
        store,
        client_family="claude-code",
        action="install",
        version="1.0.0",
        os="windows",
        asset_type="skill",
        organization_id="org-other",
    )
    assert other["allowed"] is False
    assert other["mode"] == "manual"


def test_wildcard_os_asset_type_records(store):
    """os/asset_type '*' 레코드는 와일드카드로 저장·매칭된다."""
    _record(store, os="*", asset_type="*")
    verdict = evaluate_capability(
        store,
        client_family="claude-code",
        action="install",
        version="1.0.0",
        os="macos",
        asset_type="plugin",
    )
    assert verdict["allowed"] is True
