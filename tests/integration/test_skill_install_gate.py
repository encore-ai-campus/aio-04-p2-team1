"""skill-registration-v2 — end-to-end install gate on the change-operation path.

Own fixtures only: no Skill execution, external collection or real install. The approved
Skill version is built with real v2 evidence (no gate bypass); the connector side is
simulated by sending the package hash to authorize-write.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from helpers_ops import (
    _approve,
    _bind_targets,
    _claim,
    _conn_headers,
    _create_op,
    _dispatch,
    _headers,
    _make_world,
    _post,
)

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.services.extractor import ExtractedFile
from agentcenter.services.rules import RULE_SET_VERSION
from agentcenter.services.skill_evidence import POLICY
from agentcenter.services.skill_package import package_snapshot
from agentcenter.services.skill_registration import APPROVAL_METADATA, PUBLICATION_ENV
from agentcenter.store.db import Store

COMMIT = "a" * 40


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    monkeypatch.setenv(PUBLICATION_ENV, "1")
    store = Store(tmp_path / "agentcenter.db")
    settings = Settings(
        mode="debug",
        db_path=tmp_path / "agentcenter.db",
        artifact_root=tmp_path / "artifacts",
        command_lease_seconds=120,
        recovery_epoch=1,
    )
    app = create_app(settings=settings, store=store)
    yield store, app, settings
    store.close()


def _approved_skill_world(store: Store, *, approve: bool = True) -> dict:
    """Change-op world whose install target is a v2-approved Skill version."""
    w = _make_world(store, n_machines=1)
    org = w["org_id"]
    data = b"own install-gate fixture"
    asset = store.create_asset(organization_id=org, name="gated", asset_type="skill")
    package = package_snapshot([ExtractedFile("SKILL.md", data)])
    archive = hashlib.sha256(data).hexdigest()
    version = store.create_asset_version(
        asset_id=asset["id"],
        source_ref=COMMIT,
        content_hash=archive,
        manifest={
            "skill_package": package,
            "provenance": {
                "source_url": f"https://github.com/owner/fixture/archive/{COMMIT}.zip",
                "source_ref": COMMIT,
                "archive_sha256": archive,
            },
        },
    )
    report = store.create_scan_report(
        organization_id=org,
        asset_version_id=version["id"],
        content_hash=archive,
        rule_version=RULE_SET_VERSION,
        status="queued",
    )
    store.update_scan_report(report["id"], status="completed", risk="low", completeness="complete")
    store.upsert_capability_record(
        organization_id=org,
        client_family="",
        action="install",
        support_level="verified_auto",
        evidence_ref="it-evidence",
        verified=True,
    )
    link = store.create_skill_review_link(
        org,
        asset_version_id=version["id"],
        radar_repo="owner/fixture",
        skill_path="skills/demo",
        commit_sha=COMMIT,
        package_sha256=package["package_sha256"],
        radar_cache_sha256="radar-cache",
        created_by="fixture",
    )
    kinds = [
        ("source", {}, "", link["id"]),
        ("security", {}, report["id"], ""),
        ("license", {"license": "MIT", "scope": "fixture"}, "", ""),
    ]
    if approve:
        kinds.append(("approval", APPROVAL_METADATA, "", ""))
    for kind, metadata, report_id, link_id in kinds:
        _evidence(store, org, version, package, kind, "approved", metadata, report_id, link_id)
    w.update(version_id=str(version["id"]), package=package, version=version)
    return w


def _evidence(store, org, version, package, kind, decision, metadata, report_id="", link_id=""):
    store.append_skill_evidence(
        org,
        asset_version_id=version["id"],
        kind=kind,
        decision=decision,
        package_sha256=package["package_sha256"],
        archive_sha256=version["content_hash"],
        source_ref=version["source_ref"],
        policy_version=POLICY,
        note="install gate fixture",
        created_by="fixture-approver",
        scan_report_id=report_id,
        link_id=link_id,
        metadata=metadata,
        expires_at=(datetime.now(UTC) + timedelta(days=1)).isoformat()
        if decision == "approved"
        else "",
    )


def _to_awaiting(c, store, settings, w, key):
    op_id = _create_op(c, w, key)
    s = _post(c, f"/api/v1/operations/{op_id}/scan", {}, f"{key}-scan")
    assert s.status_code == 202, s.text
    _dispatch(store, settings)
    d = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
    assert d["status"] == "awaiting_approval", d
    return op_id


def _apply(c, op_id, approval, key):
    return _post(
        c,
        f"/api/v1/operations/{op_id}/apply",
        {"expected_version": approval["expected_version"], "approval_id": approval["id"]},
        f"{key}-apply",
    )


def _authorize(c, w, claim, op, package_sha256):
    target = w["targets_by_machine"][0]["target"]
    body = {
        "fencing_token": claim["fencing_token"],
        "plan_hash": op["plan_hash"],
        "purpose": "apply",
        "step_key": "install",
        "expected_configuration_hash": str(target["expected_configuration_hash"]),
        "recovery_epoch": 1,
    }
    if package_sha256 is not None:
        body["package_sha256"] = package_sha256
    return c.post(
        f"/api/v1/commands/{w['targets_by_machine'][0]['command_id']}/authorize-write",
        json=body,
        headers=_conn_headers(w, 0),
    )


def test_approved_skill_installs_only_with_matching_package_hash(env) -> None:
    store, app, settings = env
    w = _approved_skill_world(store)
    with TestClient(app) as c:
        op_id = _to_awaiting(c, store, settings, w, "gate-ok")
        approval = _approve(c, op_id, "gate-ok")
        ap = _apply(c, op_id, approval, "gate-ok")
        assert ap.status_code == 202, ap.text
        _bind_targets(store, w, op_id)
        claim = _claim(c, w, 0)
        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        for supplied in (None, "0" * 64):
            r = _authorize(c, w, claim, op, supplied)
            assert r.status_code == 409, r.text
            assert r.json()["error"]["code"] == "package_hash_mismatch"
        ok = _authorize(c, w, claim, op, w["package"]["package_sha256"])
        assert ok.status_code == 200, ok.text
        assert ok.json()["write_grant"]


def test_revocation_after_apply_blocks_claim_but_not_other_actions(env) -> None:
    store, app, settings = env
    w = _approved_skill_world(store)
    with TestClient(app) as c:
        op_id = _to_awaiting(c, store, settings, w, "gate-rev")
        approval = _approve(c, op_id, "gate-rev")
        assert _apply(c, op_id, approval, "gate-rev").status_code == 202
        _bind_targets(store, w, op_id)
        _evidence(store, w["org_id"], w["version"], w["package"], "approval", "rejected", {})
        cmd_id = w["targets_by_machine"][0]["command_id"]
        r = c.post(f"/api/v1/commands/{cmd_id}/claim", json={}, headers=_conn_headers(w, 0))
        assert r.status_code == 403, r.text
        assert r.json()["error"]["code"] == "skill_registration_blocked"
        # Revocation never deletes or disables: no other operation (remove/disable) exists.
        ops = c.get("/api/v1/operations", headers=_headers()).json()["items"]
        assert [o["id"] for o in ops] == [op_id]


@pytest.mark.parametrize("case", ["policy_disabled", "no_v2_approval"])
def test_apply_blocked_without_enabled_policy_or_v2_approval(env, monkeypatch, case) -> None:
    store, app, settings = env
    if case == "policy_disabled":
        monkeypatch.delenv(PUBLICATION_ENV)
    w = _approved_skill_world(store, approve=case != "no_v2_approval")
    with TestClient(app) as c:
        op_id = _to_awaiting(c, store, settings, w, f"gate-{case}")
        approval = _approve(c, op_id, f"gate-{case}")
        ap = _apply(c, op_id, approval, f"gate-{case}")
        assert ap.status_code == 403, ap.text
        assert ap.json()["error"]["code"] == "skill_registration_blocked"
        for t in store.list_operation_targets(w["org_id"], operation_id=op_id, limit=10):
            assert store.get_command_by_target(w["org_id"], str(t["id"])) is None
