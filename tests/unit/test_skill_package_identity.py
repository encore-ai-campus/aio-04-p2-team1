"""Local Skill package identity and exact Asset matching (2026-12-10 decisions).

Own fixtures only. No Skill execution, external collection or model use.
"""

from datetime import UTC, datetime, timedelta

import pytest
from connector import skill_inventory as si
from test_skill_review_workflow import env as env
from test_skill_review_workflow import skill

from agentcenter.api.routers.local_skills import _attach_asset_matches
from agentcenter.services.extractor import ExtractedFile
from agentcenter.services.local_skills import normalize_skill_row
from agentcenter.services.rules import RULE_SET_VERSION
from agentcenter.services.skill_candidates import recommend_representative
from agentcenter.services.skill_evidence import POLICY
from agentcenter.services.skill_package import package_snapshot
from agentcenter.services.skill_registration import APPROVAL_METADATA, PUBLICATION_ENV

FILES = {
    "SKILL.md": b"---\nname: demo\n---\nown fixture",
    "scripts/run.sh": b"echo never executed",
    "docs/안내.md": b"korean name",
}


def _write(root, files):
    for rel, data in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def test_connector_digest_matches_server_package_snapshot(tmp_path):
    root = tmp_path / "demo"
    _write(root, FILES)
    server = package_snapshot([ExtractedFile(p, d) for p, d in FILES.items()])
    assert si.package_digest(root) == server["package_sha256"]
    row = si.scan_skill_dir(root, enabled=True, relpath="demo")
    assert row["package_sha256"] == server["package_sha256"]


def test_connector_digest_changes_with_any_byte_and_is_unavailable_without_skill_md(tmp_path):
    root = tmp_path / "demo"
    _write(root, FILES)
    before = si.package_digest(root)
    (root / "scripts/run.sh").write_bytes(b"echo changed")
    assert si.package_digest(root) not in (None, before)
    plain = tmp_path / "plain"
    _write(plain, {"README.md": b"no skill root"})
    assert si.package_digest(plain) is None
    assert si.scan_skill_dir(plain, enabled=True, relpath="plain")["package_sha256"] == ""


def test_connector_digest_rejects_links(tmp_path):
    root = tmp_path / "demo"
    _write(root, {"SKILL.md": b"x"})
    try:
        (root / "link.md").symlink_to(root / "SKILL.md")
    except OSError:
        pytest.skip("symlink privilege unavailable on this host")
    assert si.package_digest(root) is None


def test_sync_row_keeps_only_well_formed_digest():
    base = {"name": "demo"}
    good = "a" * 64
    assert normalize_skill_row({**base, "package_sha256": good})["package_sha256"] == good
    for bad in ("A" * 64, "a" * 63, 123, None, "g" * 64):
        assert normalize_skill_row({**base, "package_sha256": bad})["package_sha256"] == ""


def test_asset_match_is_exact_digest_and_same_organization_only(env):
    store, org, foreign, *_rest = env
    asset, version, package = skill(store, org, name="demo")
    store.attach_skill_content(org, version["id"], package=package, artifact_ref_id="ref-own")
    other_asset, other_version, other_package = skill(store, foreign, name="demo")
    store.attach_skill_content(
        foreign, other_version["id"], package=other_package, artifact_ref_id="ref-foreign"
    )
    items = [
        {"name": "demo", "package_sha256": package["package_sha256"]},
        {"name": "demo", "package_sha256": ""},  # same name, no identity: never matched
        {"name": "other", "package_sha256": "b" * 64},
    ]
    _attach_asset_matches(store, org, items)
    assert [m["version_id"] for m in items[0]["asset_matches"]] == [version["id"]]
    assert items[0]["package_identity"] == "computed"
    assert items[0]["asset_matches"][0]["license_state"] == "unknown"  # undeclared, never guessed
    assert items[1]["asset_matches"] == [] and items[1]["package_identity"] == "unavailable"
    assert items[2]["asset_matches"] == []
    assert all(m["asset_id"] != other_asset["id"] for i in items for m in i["asset_matches"])
    assert items[0]["integrity"] == {
        "state": "matches_catalog",
        "basis": "skill-package-content-v1-exact",
    }
    assert items[1]["integrity"] == {"state": "no_reference", "basis": "none"}
    assert items[2]["integrity"] == {"state": "no_reference", "basis": "none"}


def test_integrity_modified_only_for_same_organization_catalog_install_name(env):
    store, org, foreign, *_rest = env
    _asset, version, package = skill(store, org, name="repo")
    store.attach_skill_content(org, version["id"], package=package, artifact_ref_id="ref-own")
    foreign_asset, foreign_version, foreign_package = skill(store, foreign, name="foreign-only")
    assert foreign_asset["id"] != version["asset_id"]
    store.attach_skill_content(
        foreign, foreign_version["id"], package=foreign_package, artifact_ref_id="ref-foreign"
    )

    items = [
        {"name": "repo", "package_sha256": "b" * 64},
        {"name": "foreign-only", "package_sha256": "c" * 64},
        {"name": "absent", "package_sha256": "d" * 64},
    ]
    _attach_asset_matches(store, org, items)
    assert items[0]["integrity"] == {"state": "modified", "basis": "catalog-install-name-v1"}
    assert items[1]["integrity"] == {"state": "no_reference", "basis": "none"}
    assert items[2]["integrity"] == {"state": "no_reference", "basis": "none"}


def test_integrity_modified_uses_selected_skill_path_as_install_identity(env):
    store, org, *_rest = env
    asset = store.create_asset(organization_id=org, name="repo", asset_type="skill")
    package = package_snapshot([ExtractedFile("SKILL.md", b"selected fixture")])
    version = store.create_asset_version(
        asset_id=asset["id"],
        source_ref="a" * 40,
        content_hash="archive",
        manifest={
            "skill_package": package,
            "provenance": {"selected_skill_path": "skills/demo"},
        },
    )
    store.attach_skill_content(org, version["id"], package=package, artifact_ref_id="ref-selected")
    items = [
        {"name": "demo", "package_sha256": "b" * 64},
        {"name": "repo", "package_sha256": "c" * 64},
    ]
    _attach_asset_matches(store, org, items)
    assert items[0]["integrity"] == {"state": "modified", "basis": "catalog-install-name-v1"}
    assert items[1]["integrity"] == {"state": "no_reference", "basis": "none"}


def _approve_all(store, org, version, package):
    report = store.create_scan_report(
        organization_id=org,
        asset_version_id=version["id"],
        content_hash=version["content_hash"],
        rule_version=RULE_SET_VERSION,
        status="queued",
    )
    store.update_scan_report(report["id"], status="completed", risk="low", completeness="complete")
    link = store.create_skill_review_link(
        org,
        asset_version_id=version["id"],
        radar_repo="owner/fixture",
        skill_path="skills/demo",
        commit_sha=version["source_ref"],
        package_sha256=package["package_sha256"],
        radar_cache_sha256="radar-cache",
        created_by="fixture",
    )
    for kind, metadata, report_id, link_id in (
        ("source", {}, "", link["id"]),
        ("security", {}, report["id"], ""),
        ("license", {"license": "MIT", "scope": "fixture"}, "", ""),
        ("approval", APPROVAL_METADATA, "", ""),
    ):
        store.append_skill_evidence(
            org,
            asset_version_id=version["id"],
            kind=kind,
            decision="approved",
            package_sha256=package["package_sha256"],
            archive_sha256=version["content_hash"],
            source_ref=version["source_ref"],
            policy_version=POLICY,
            note="representative fixture",
            created_by="fixture",
            scan_report_id=report_id,
            link_id=link_id,
            metadata=metadata,
            expires_at=(datetime.now(UTC) + timedelta(days=1)).isoformat(),
        )


def test_representative_members_reflect_v2_registration_state(env, monkeypatch):
    monkeypatch.setenv(PUBLICATION_ENV, "1")
    store, org, *_rest = env
    _a1, approved, package = skill(store, org, name="approved")
    _a2, pending, _p2 = skill(store, org, name="pending", data=b"other fixture")
    _approve_all(store, org, approved, package)
    result = recommend_representative(store, org, [approved["id"], pending["id"]])
    states = {m["version_id"]: m["registration_state"] for m in result["members"]}
    assert states == {approved["id"]: "approved", pending["id"]: "blocked"}
    # Representative is a review recommendation, never a publication decision.
    assert result["service_catalog_eligible"] is False
    assert result["service_representative_version_id"] is None


def test_representative_stays_unpublished_when_policy_disabled(env, monkeypatch):
    monkeypatch.delenv(PUBLICATION_ENV, raising=False)
    store, org, *_rest = env
    _a1, version, package = skill(store, org, name="approved")
    _approve_all(store, org, version, package)
    member = recommend_representative(store, org, [version["id"]])["members"][0]
    assert member["registration_state"] == "review_ready"
    assert member["service_catalog_eligible"] is False


def test_digest_prefix_is_package_policy_domain():
    # Guards accidental drift between connector and server constants.
    from agentcenter.services.skill_package import PACKAGE_POLICY

    assert si.PACKAGE_POLICY == PACKAGE_POLICY


def test_integrity_exact_digest_of_unrelated_catalog_skill_is_not_origin_match(env):
    """동명이 아닌 다른 카탈로그 스킬과 digest가 우연히 같아도 원본 일치가 아니다."""
    store, org, *_rest = env
    _asset, version, package = skill(store, org, name="catalog")
    store.attach_skill_content(org, version["id"], package=package, artifact_ref_id="ref-x")
    items = [{"name": "unrelated", "package_sha256": package["package_sha256"]}]
    _attach_asset_matches(store, org, items)
    assert items[0]["integrity"]["state"] != "matches_catalog"


def test_integrity_unicode_install_name_reference(env):
    """한글 등 비ASCII 설치 이름은 manifest의 \\uXXXX 이스케이프 저장과도 매칭된다."""
    import json as _json

    store, org, *_rest = env
    asset = store.create_asset(organization_id=org, name="repo", asset_type="skill")
    package = package_snapshot([ExtractedFile("SKILL.md", b"unicode fixture")])
    manifest = {
        "skill_package": package,
        "provenance": {"selected_skill_path": "skills/한국어"},
    }
    # 저장 계층이 ensure_ascii로 직렬화한 것과 동일한 상태를 재현
    assert "\\u" in _json.dumps(manifest["provenance"])
    version = store.create_asset_version(
        asset_id=asset["id"], source_ref="b" * 40, content_hash="archive", manifest=manifest,
    )
    store.attach_skill_content(org, version["id"], package=package, artifact_ref_id="ref-u")
    items = [{"name": "한국어", "package_sha256": "c" * 64}]
    _attach_asset_matches(store, org, items)
    assert items[0]["integrity"] == {"state": "modified", "basis": "catalog-install-name-v1"}
