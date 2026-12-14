"""Card Korean description on GET /skills items (korean-content-v2 local_skills.card).

attach_korean only reads: a strict fake store exposes list_local_korean_latest and nothing
else, so any model call, collector op or generation request would fail the test.
"""

from __future__ import annotations

from typing import Any

import pytest

from agentcenter.services import korean_generation as kg

D1 = "a" * 64
D2 = "b" * 64
KO = "마크다운 표를 정리하는 데모 스킬입니다."


class StrictStore:
    """Only the list read is allowed; every other attribute access fails."""

    def __init__(self, rows: list[dict[str, Any]]):
        self._rows = rows
        self.list_calls: list[tuple[str, str]] = []

    def list_local_korean_latest(self, organization_id: str, *, config_version: str):
        self.list_calls.append((organization_id, config_version))
        return [r for r in self._rows if r.get("organization_id", "org1") == organization_id]

    radar_rows: dict[str, dict[str, Any]] = {}

    def find_radar_skill_korean_by_digest(self, organization_id, package_sha256, config_version):
        row = self.radar_rows.get(package_sha256)
        return row if row and row.get("organization_id", "org1") == organization_id else None

    def get_asset_version(self, version_id: str):
        return {"id": version_id, "asset_id": "asset-" + version_id}

    def __getattr__(self, name: str):  # pragma: no cover - failure path
        raise AssertionError(f"unexpected store access: {name}")


def _row(**over: Any) -> dict[str, Any]:
    return {"id": "r1", "machine_id": "m1", "source_id": "claude", "name": "demo",
            "package_sha256": D1, "status": "completed", "description_ko": KO, **over}


def _item(**over: Any) -> dict[str, Any]:
    return {"machine_id": "m1", "source_id": "claude", "name": "demo",
            "package_sha256": D1, "description": "Formats Markdown tables.", **over}


@pytest.fixture()
def assets(monkeypatch):
    """Exact-digest Asset lookups; records every digest asked for."""
    stored: dict[str, dict[str, Any]] = {}
    calls: list[str] = []

    def _lookup(_store, _org, digest):
        calls.append(digest)
        return stored.get(digest)

    monkeypatch.setattr(kg, "_asset_match_content", _lookup)
    return stored, calls


def _attach(rows, items, org: str = "org1"):
    store = StrictStore(rows)
    kg.attach_korean(store, org, items)  # type: ignore[arg-type]
    return [i["korean"] for i in items]


def test_generated_description_bound_to_current_package(assets):
    [k] = _attach([_row()], [_item()])
    assert k["basis"] == "generated" and k["state"] == "completed"
    assert k["description_ko"] == KO and k["reason"] is None
    assert k["review_status"] == "needs_review"
    assert k["generation"] == {"status": "completed", "request_id": "r1"}
    assert assets[1] == []  # no Asset lookup when the own result is usable


def test_changed_package_is_stale_and_never_shown_as_current(assets):
    [k] = _attach([_row(package_sha256=D2)], [_item()])
    assert k["state"] == "stale" and k["description_ko"] is None
    assert k["reason"] == "source_changed_since_generation"


def test_unknown_package_hash_shows_nothing_and_skips_asset_lookup(assets):
    stored, calls = assets
    stored[""] = {"description_ko": KO, "content_state": "partial", "matched_asset_id": "x"}
    [k] = _attach([_row()], [_item(package_sha256="")])
    assert k["description_ko"] is None and k["state"] == "stale"
    assert k["reason"] == "package_hash_unavailable"
    [k] = _attach([], [_item(package_sha256="")])
    assert k["state"] == "missing" and k["reason"] == "package_hash_unavailable"
    assert calls == []


@pytest.mark.parametrize(
    ("status", "reason"),
    [("reading", "generation_in_progress"), ("queued", "generation_in_progress"),
     ("running", "generation_in_progress"), ("failed", "generation_failed")],
)
def test_pending_and_failed_are_not_presented_as_available(assets, status, reason):
    [k] = _attach([_row(status=status, description_ko=None)], [_item()])
    assert k["state"] == status and k["description_ko"] is None and k["reason"] == reason


def test_partial_without_description_reports_reason(assets):
    [k] = _attach([_row(status="partial", description_ko=None)], [_item()])
    assert k["description_ko"] is None and k["reason"] == "description_not_generated"


def test_rows_of_other_machine_source_or_organization_are_not_reused(assets):
    rows = [_row(machine_id="m2"), _row(source_id="codex"), _row(organization_id="org2")]
    [k] = _attach(rows, [_item()])
    assert k["basis"] == "none" and k["description_ko"] is None
    assert k["reason"] == "not_generated"


def test_exact_asset_match_fills_card_once_per_digest(assets):
    stored, calls = assets
    stored[D1] = {"description_ko": KO, "content_state": "partial", "matched_asset_id": "asset1"}
    ks = _attach([], [_item(), _item(machine_id="m2"), _item(package_sha256=D2)])
    assert ks[0]["basis"] == ks[1]["basis"] == "asset_match"
    assert ks[0]["match_basis"] == "package-sha256-exact"
    assert ks[0]["matched_asset_id"] == "asset1" and ks[0]["description_ko"] == KO
    assert ks[0]["review_status"] == "needs_review"
    assert ks[2]["basis"] == "none" and ks[2]["description_ko"] is None
    assert calls == [D1, D2]  # cached per digest, never by name


def test_asset_match_is_a_fallback_for_stale_generation(assets):
    stored, _ = assets
    stored[D1] = {"description_ko": KO, "content_state": "partial", "matched_asset_id": "asset1"}
    [k] = _attach([_row(package_sha256=D2)], [_item()])
    assert k["basis"] == "asset_match" and k["description_ko"] == KO
    assert k["generation"]["status"] == "completed"


def test_asset_without_korean_description_is_ignored(assets):
    stored, _ = assets
    stored[D1] = {"description_ko": "  ", "content_state": "partial", "matched_asset_id": "a"}
    [k] = _attach([], [_item()])
    assert k["basis"] == "none" and k["description_ko"] is None


def test_original_korean_description_is_labelled_original_not_translation(assets):
    [k] = _attach([], [_item(description="표를 정리하는 스킬입니다. Markdown 지원.")])
    assert k["basis"] == "original_korean" and k["state"] == "original_korean"
    assert k["description_ko"].startswith("표를 정리하는")
    assert k["review_status"] == "not_applicable"


def test_english_original_is_not_passed_off_as_korean(assets):
    [k] = _attach([], [_item(description="Formats tables. 표")])
    assert k["basis"] == "none" and k["description_ko"] is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [("한국어 설명입니다", True), ("", False), ("표 정리", False),
     ("Markdown table formatter 한국어로", False), ("마크다운 표를 정리합니다 (CLI v2)", True)],
)
def test_is_korean_text(text, expected):
    assert kg.is_korean_text(text) is expected


def test_repeated_reads_make_no_side_effects(assets):
    store = StrictStore([_row()])
    for _ in range(3):
        items = [_item()]
        kg.attach_korean(store, "org1", items)  # type: ignore[arg-type]
    assert len(store.list_calls) == 3


def test_radar_description_of_the_same_digest_is_reused_for_an_installed_skill(assets):
    store = StrictStore([])
    store.radar_rows = {D1: {"asset_version_id": "v1", "status": "completed", "description_ko": KO}}
    items = [_item(), _item(name="other", package_sha256=D2)]
    kg.attach_korean(store, "org1", items)  # type: ignore[arg-type]
    first, other = (i["korean"] for i in items)
    assert (first["basis"], first["description_ko"]) == ("asset_match", KO)
    assert first["matched_asset_id"] == "asset-v1"
    assert first["match_basis"] == "package-sha256-exact"
    # A different digest never borrows it; other organizations never see it.
    assert other["description_ko"] is None and other["basis"] == "none"
    foreign: list[dict[str, Any]] = [_item()]
    kg.attach_korean(store, "org2", foreign)  # type: ignore[arg-type]
    assert foreign[0]["korean"]["description_ko"] is None
