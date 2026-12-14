"""Own-fixture coverage of review readiness, selected imports, CAS and reconciliation."""

import hashlib
import io
import uuid
import zipfile
from datetime import UTC, datetime, timedelta

import pytest
from connector.skill_ops import SkillOpsEngine, SkillOpsRunner
from fastapi.testclient import TestClient
from test_skill_review_workflow import LocalHTTP, link_body, skill
from test_skill_review_workflow import env as env

from agentcenter.artifacts.local import LocalArtifactStore
from agentcenter.config import Settings
from agentcenter.security import SESSION_COOKIE, hash_token
from agentcenter.services.catalog import AssetImportError, enqueue_import, run_import
from agentcenter.services.catalog.enqueue import _decode_request
from agentcenter.services.fetcher import FetchResult
from agentcenter.services.rules import RULE_SET_VERSION
from agentcenter.services.skill_candidates import recommend_representative
from agentcenter.services.skill_evidence import POLICY, evidence_states
from agentcenter.services.skill_registration import (
    APPROVAL_METADATA,
    PUBLICATION_ENV,
    InstallBlocked,
    verify_install_authorization,
)


def approver(store, org):
    user = store.upsert_oidc_user("https://fixture.invalid", "governance-approver")
    store.ensure_membership(org, user["id"], role="approver")
    token = "review-" + uuid.uuid4().hex
    store.create_session(user["id"], hash_token(token), org_id=org)
    return {"Cookie": f"{SESSION_COOKIE}={token}"}


def evidence_body(version, package, kind, **extra):
    return {
        "version_id": version["id"],
        "kind": kind,
        "decision": "approved",
        "expected_archive_sha256": version["content_hash"],
        "expected_package_sha256": package["package_sha256"],
        "policy_version": POLICY,
        "note": "Own fixture review, never publication authorization",
        "expires_at": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
        **extra,
    }


def post_evidence(client, asset, headers, body):
    return client.post(
        f"/api/v1/assets/{asset['id']}/review-evidence",
        json=body,
        headers={**headers, "Idempotency-Key": uuid.uuid4().hex},
    )


def approval_body(version, package, **extra):
    return evidence_body(version, package, "approval", metadata=APPROVAL_METADATA, **extra)


def enable_publication(monkeypatch):
    monkeypatch.setenv(PUBLICATION_ENV, "1")


def approve_prerequisites(client, store, org, asset, version, package, report, headers, reviewer):
    linked = client.post(
        f"/api/v1/assets/{asset['id']}/review-links",
        json=link_body(version, package),
        headers={**headers["operator"], "Idempotency-Key": uuid.uuid4().hex},
    ).json()["link"]
    for body in (
        evidence_body(version, package, "source", link_id=linked["id"]),
        evidence_body(version, package, "security", scan_report_id=report["id"]),
        evidence_body(version, package, "license", metadata={"license": "MIT", "scope": "fixture"}),
    ):
        assert post_evidence(client, asset, reviewer, body).status_code == 201


def catalog_items(client, headers):
    return client.get("/api/v1/assets?service_catalog=true", headers=headers["viewer"]).json()[
        "items"
    ]


def test_publication_policy_is_off_by_default_even_with_v2_approval(env, monkeypatch):
    monkeypatch.delenv(PUBLICATION_ENV, raising=False)
    store, org, _foreign, app, headers, _machine, _cred, _tmp = env
    asset, version, package, report = prepared(store, org, app, headers)
    reviewer = approver(store, org)
    with TestClient(app) as client:
        approve_prerequisites(
            client, store, org, asset, version, package, report, headers, reviewer
        )
        response = post_evidence(client, asset, reviewer, approval_body(version, package))
        assert response.status_code == 201
        assert response.json()["service_catalog_eligible"] is False
        assert response.json()["registration_state"] == "review_ready"
        assert catalog_items(client, headers) == []


def test_legacy_approval_records_are_never_converted_or_published(env, monkeypatch):
    enable_publication(monkeypatch)
    store, org, _foreign, app, headers, _machine, _cred, _tmp = env
    asset, version, package, report = prepared(store, org, app, headers)
    reviewer = approver(store, org)
    with TestClient(app) as client:
        approve_prerequisites(
            client, store, org, asset, version, package, report, headers, reviewer
        )
        # Pre-v2 shaped approval written directly (no v2 contract marker): must not publish.
        for legacy in ({}, {"scope": "catalog"}):
            store.append_skill_evidence(
                org,
                asset_version_id=version["id"],
                kind="approval",
                decision="approved",
                package_sha256=package["package_sha256"],
                archive_sha256=version["content_hash"],
                source_ref=version["source_ref"],
                policy_version=POLICY,
                note="legacy approval fixture",
                created_by="legacy",
                metadata=legacy,
                expires_at=(datetime.now(UTC) + timedelta(days=1)).isoformat(),
            )
            review = client.get(
                f"/api/v1/assets/{asset['id']}/review", headers=headers["viewer"]
            ).json()
            assert review["service_catalog_eligible"] is False
            assert review["registration_state"] == "review_ready"
            assert catalog_items(client, headers) == []
        # Only an explicit new v2 approval publishes.
        assert (
            post_evidence(client, asset, reviewer, approval_body(version, package)).status_code
            == 201
        )
        assert len(catalog_items(client, headers)) == 1


def prepared(store, org, app, headers):
    asset, version, package = skill(store, org)
    report = store.create_scan_report(
        organization_id=org,
        asset_version_id=version["id"],
        content_hash=version["content_hash"],
        rule_version=RULE_SET_VERSION,
        status="queued",
    )
    store.update_scan_report(report["id"], status="completed", risk="low", completeness="complete")
    return asset, version, package, report


def test_approval_requires_prerequisites_scope_and_bounded_expiry(env, monkeypatch):
    enable_publication(monkeypatch)
    store, org, _foreign, app, headers, _machine, _cred, _tmp = env
    asset, version, package, report = prepared(store, org, app, headers)
    reviewer = approver(store, org)
    with TestClient(app) as client:
        early = post_evidence(client, asset, reviewer, approval_body(version, package))
        assert early.status_code == 409
        assert early.json()["error"]["code"] == "approval_prerequisites_missing"
        linked = client.post(
            f"/api/v1/assets/{asset['id']}/review-links",
            json=link_body(version, package),
            headers={**headers["operator"], "Idempotency-Key": "source-pre"},
        ).json()["link"]
        for body in (
            evidence_body(version, package, "source", link_id=linked["id"]),
            evidence_body(version, package, "security", scan_report_id=report["id"]),
            evidence_body(
                version, package, "license", metadata={"license": "MIT", "scope": "fixture"}
            ),
        ):
            assert post_evidence(client, asset, reviewer, body).status_code == 201
        no_scope = evidence_body(version, package, "approval")
        assert post_evidence(client, asset, reviewer, no_scope).status_code == 422
        too_long = approval_body(
            version,
            package,
            expires_at=(datetime.now(UTC) + timedelta(days=31)).isoformat(),
        )
        assert post_evidence(client, asset, reviewer, too_long).status_code == 422
        ok = post_evidence(client, asset, reviewer, approval_body(version, package))
        assert ok.status_code == 201
        assert ok.json()["service_catalog_eligible"] is True
        assert ok.json()["registration_state"] == "approved"


def test_catalog_lists_only_currently_approved_versions_and_revocation_removes(env, monkeypatch):
    enable_publication(monkeypatch)
    store, org, _foreign, app, headers, _machine, _cred, _tmp = env
    asset, version, package, report = prepared(store, org, app, headers)
    reviewer = approver(store, org)
    with TestClient(app) as client:
        assert (
            client.get("/api/v1/assets?service_catalog=true", headers=headers["viewer"]).json()[
                "items"
            ]
            == []
        )
        linked = client.post(
            f"/api/v1/assets/{asset['id']}/review-links",
            json=link_body(version, package),
            headers={**headers["operator"], "Idempotency-Key": "source-cat"},
        ).json()["link"]
        bodies = [
            evidence_body(version, package, "source", link_id=linked["id"]),
            evidence_body(version, package, "security", scan_report_id=report["id"]),
            evidence_body(
                version, package, "license", metadata={"license": "MIT", "scope": "fixture"}
            ),
            approval_body(version, package),
        ]
        for body in bodies[:3]:
            assert post_evidence(client, asset, reviewer, body).status_code == 201
        listed = client.get("/api/v1/assets?service_catalog=true", headers=headers["viewer"])
        assert listed.json()["items"] == []  # prerequisites alone never publish
        assert post_evidence(client, asset, reviewer, bodies[3]).status_code == 201
        items = client.get(
            "/api/v1/assets?service_catalog=true", headers=headers["viewer"]
        ).json()["items"]
        assert [i["asset_version_id"] for i in items] == [version["id"]]
        assert items[0]["service_catalog_eligible"] is True
        rejected = approval_body(version, package, decision="rejected")
        assert post_evidence(client, asset, reviewer, rejected).status_code == 201
        assert (
            client.get("/api/v1/assets?service_catalog=true", headers=headers["viewer"]).json()[
                "items"
            ]
            == []
        )


def test_review_records_complete_publishes_only_with_scoped_approval_and_rejection_revokes(
    env, monkeypatch
):
    enable_publication(monkeypatch)
    store, org, _foreign, app, headers, machine, _cred, _tmp = env
    asset, version, package = skill(store, org)
    reviewer = approver(store, org)
    report = store.create_scan_report(
        organization_id=org,
        asset_version_id=version["id"],
        content_hash=version["content_hash"],
        rule_version=RULE_SET_VERSION,
        status="queued",
    )
    store.update_scan_report(report["id"], status="completed", risk="low", completeness="complete")
    with TestClient(app) as client:
        linked = client.post(
            f"/api/v1/assets/{asset['id']}/review-links",
            json=link_body(version, package),
            headers={**headers["operator"], "Idempotency-Key": "source"},
        ).json()["link"]
        requests = [
            evidence_body(version, package, "source", link_id=linked["id"]),
            evidence_body(version, package, "security", scan_report_id=report["id"]),
            evidence_body(
                version, package, "license", metadata={"license": "MIT", "scope": "fixture"}
            ),
            approval_body(version, package),
        ]
        assert post_evidence(client, asset, headers["viewer"], requests[0]).status_code == 403
        for body in requests:
            response = post_evidence(client, asset, reviewer, body)
            assert response.status_code == 201, response.text
            # Only the scoped approval, after all prerequisites, makes the version eligible.
            assert response.json()["service_catalog_eligible"] is (body["kind"] == "approval")
        review = client.get(
            f"/api/v1/assets/{asset['id']}/review", headers=headers["viewer"]
        ).json()
        assert review["review_readiness"] == "approved_publishable"
        assert review["missing_review_conditions"] == []
        assert review["registration_block_reasons"] == []
        assert (
            review["registration_state"] == "approved"
            and review["service_catalog_eligible"] is True
        )
        install = client.post(
            "/api/v1/radar/repos/owner/fixture/skill-actions",
            json={"action": "install", "machine_id": machine},
            headers={**headers["operator"], "Idempotency-Key": "still-blocked"},
        )
        assert install.status_code == 403
        rejected = evidence_body(version, package, "approval", decision="rejected")
        assert post_evidence(client, asset, reviewer, rejected).status_code == 201
        latest = client.get(
            f"/api/v1/assets/{asset['id']}/review-evidence", headers=headers["viewer"]
        ).json()
        assert latest["states"]["approval"]["state"] == "rejected"
        assert len(latest["history"]) == 5
        review = client.get(
            f"/api/v1/assets/{asset['id']}/review", headers=headers["viewer"]
        ).json()
        assert "service_approval_unavailable" in review["missing_review_conditions"]
        assert review["registration_state"] == "review_ready"
        assert review["service_catalog_eligible"] is False
        bad = evidence_body(version, package, "approval", expected_archive_sha256="0" * 64)
        assert post_evidence(client, asset, reviewer, bad).status_code == 409
        bad = evidence_body(version, package, "approval", policy_version="obsolete")
        assert post_evidence(client, asset, reviewer, bad).status_code == 409


def test_expired_and_stale_records_do_not_reuse_older_approval(env):
    store, org, _foreign, _app, _headers, _machine, _cred, _tmp = env
    _asset, version, package = skill(store, org)
    row = {
        "id": "record",
        "kind": "approval",
        "decision": "approved",
        "asset_version_id": version["id"],
        "archive_sha256": version["content_hash"],
        "package_sha256": package["package_sha256"],
        "source_ref": version["source_ref"],
        "policy_version": POLICY,
        "expires_at": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
    }
    expired = {
        **row,
        "id": "latest",
        "expires_at": (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
    }
    assert evidence_states(version, [expired, row])["approval"]["state"] == "expired"
    stale = {**row, "package_sha256": "0" * 64}
    assert evidence_states(version, [stale, row])["approval"]["state"] == "stale_binding"


def archive_bytes(comment=b"one"):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("repo/skills/demo/SKILL.md", b"own selected fixture")
        archive.writestr("repo/skills/other/SKILL.md", b"other fixture")
        archive.writestr("repo/README.md", b"original repository evidence")
        archive.comment = comment
    return output.getvalue()


def selected_import(store, org, tmp, data, **over):
    url = "https://github.com/owner/fixture/archive/" + "a" * 40 + ".zip"
    values = {"skill_path": "skills/demo", "radar_repo": "owner/fixture", **over}
    return run_import(
        store,
        Settings(artifact_root=tmp / "artifacts"),
        organization_id=org,
        source_url=url,
        ref="a" * 40,
        requested_by="fixture-operator",
        fetch_fn=lambda *a, **k: FetchResult(
            data=data, final_url=url, content_type="application/zip", status_code=200
        ),
        **values,
    )


def test_selected_import_reuses_queue_and_materializes_one_content_preserving_origins(env):
    store, org, _foreign, app, headers, _machine, _cred, tmp = env
    store.create_source(organization_id=org, source_url="https://github.com", allowed=True)
    url = "https://github.com/owner/fixture/archive/" + "a" * 40 + ".zip"
    settings = Settings(artifact_root=tmp / "artifacts")
    first_job = enqueue_import(
        store,
        settings,
        organization_id=org,
        source_url=url,
        ref="a" * 40,
        skill_path="skills/demo",
        radar_repo="owner/fixture",
    )
    same_job = enqueue_import(
        store,
        settings,
        organization_id=org,
        source_url=url,
        ref="a" * 40,
        skill_path="skills/demo",
        radar_repo="owner/fixture",
    )
    other_job = enqueue_import(
        store,
        settings,
        organization_id=org,
        source_url=url,
        ref="a" * 40,
        skill_path="skills/other",
        radar_repo="owner/fixture",
    )
    assert same_job["job"]["id"] == first_job["job"]["id"]
    assert other_job["job"]["id"] != first_job["job"]["id"]
    assert _decode_request(first_job["job"]["resource_id"])["skill_path"] == "skills/demo"
    first_data, second_data = archive_bytes(), archive_bytes(b"two")
    first = selected_import(store, org, tmp, first_data)
    second = selected_import(store, org, tmp, second_data)
    assert first["canonical_content_id"] == second["canonical_content_id"]
    assert first["asset_version_id"] != second["asset_version_id"]
    assert first["content_hash"] != second["content_hash"]
    assert first["radar_link"]["skill_path_status"] == "selected_from_import"
    assert [f["path"] for f in first["skill_package"]["files"]] == ["SKILL.md"]
    assert store._conn.execute("SELECT COUNT(*) FROM skill_contents").fetchone()[0] == 1
    for result, data in ((first, first_data), (second, second_data)):
        row = store.get_asset_version(result["asset_version_id"])
        ref = store.get_artifact_ref(row["artifact_ref_id"])
        assert LocalArtifactStore(tmp / "artifacts").read(org, ref["storage_key"]) == data
    with TestClient(app) as client:
        response = client.get(
            f"/api/v1/assets/{first['asset_id']}/content?version_id={first['asset_version_id']}",
            headers=headers["viewer"],
        )
        assert response.status_code == 200
        assert len(response.json()["origins"]) == 2
        assert response.json()["original_archives_preserved"] is True
        assert response.json()["service_catalog_eligible"] is False


def test_selected_hash_mismatch_stops_before_registration(env):
    store, org, _foreign, _app, _headers, _machine, _cred, tmp = env
    store.create_source(organization_id=org, source_url="https://github.com", allowed=True)
    with pytest.raises(AssetImportError, match="hash mismatch"):
        selected_import(store, org, tmp, archive_bytes(), expected_package_sha256="0" * 64)
    assert store.list_assets(org) == []
    assert store._conn.execute("SELECT COUNT(*) FROM skill_contents").fetchone()[0] == 0
    with pytest.raises(AssetImportError):
        selected_import(store, org, tmp, archive_bytes(), skill_path="../escape")


def test_representative_uses_reviewed_facts_and_invalidates_changed_radar_snapshot(env):
    store, org, _foreign, app, headers, _machine, _cred, _tmp = env
    _first_asset, first, _first_package = skill(store, org, name="first")
    asset, version, package = skill(store, org, name="reviewed")
    reviewer = approver(store, org)
    with TestClient(app) as client:
        link = client.post(
            f"/api/v1/assets/{asset['id']}/review-links",
            json=link_body(version, package),
            headers={**headers["operator"], "Idempotency-Key": "facts-link"},
        ).json()["link"]
        for kind, metadata in (
            ("official", {"official": True}),
            ("maintenance", {"maintained": True}),
            ("radar", {}),
        ):
            response = post_evidence(
                client,
                asset,
                reviewer,
                evidence_body(version, package, kind, link_id=link["id"], metadata=metadata),
            )
            assert response.status_code == 201, response.text
        result = recommend_representative(store, org, [first["id"], version["id"]])
        assert result["recommended_version_id"] == version["id"]
        assert result["members"][0]["reviewed_official_source"] is True
        assert result["members"][0]["bound_radar_rank_available"] is True
        assert result["service_catalog_eligible"] is False
        snapshot = store.save_radar_snapshot("claude", "2026-12-10", {})
        store.add_radar_item(
            snapshot,
            {
                "rank": 1,
                "repo_full_name": "owner/fixture",
                "content_hash": "changed",
                "rank_score": 99,
            },
        )
        changed = recommend_representative(store, org, [first["id"], version["id"]])
        assert changed["members"][0]["bound_radar_rank_available"] is False


def test_manual_reconciliation_preserves_original_and_never_replays_mutation(env, monkeypatch):
    _store, _org, _foreign, app, headers, machine, credential, tmp = env
    root = tmp / "skills"
    installed = root / "demo"
    installed.mkdir(parents=True)
    (installed / "SKILL.md").write_bytes(b"own fixture")
    engine = SkillOpsEngine({"test": root})
    calls = []

    def interrupted(_payload):
        calls.append(True)
        raise OSError("fixture interruption")

    monkeypatch.setattr(engine, "_op_uninstall", interrupted)
    with TestClient(app) as client:
        runner = SkillOpsRunner(LocalHTTP(client, credential), engine=engine)
        original = client.post(
            "/api/v1/skills/ops",
            json={
                "op": "uninstall",
                "machine_id": machine,
                "payload": {"source_id": "test", "name": "demo"},
            },
            headers=headers["operator"],
        ).json()["op"]
        assert runner.poll_once()["failed"] == 1
        receipt = (
            root
            / ".skill-op-receipts"
            / (hashlib.sha256(original["id"].encode()).hexdigest() + ".json")
        )
        original_bytes = receipt.read_bytes()

        def inspect():
            op = client.post(
                "/api/v1/skills/ops",
                json={
                    "op": "recovery_status",
                    "machine_id": machine,
                    "payload": {"source_id": "test", "operation_id": original["id"]},
                },
                headers=headers["operator"],
            ).json()["op"]
            assert runner.poll_once()["done"] == 1
            return client.get(f"/api/v1/skills/op/{op['id']}", headers=headers["operator"]).json()[
                "op"
            ]["result"]

        observed = inspect()
        payload = {
            "source_id": "test",
            "name": "demo",
            "operation_id": original["id"],
            "expected_receipt_sha256": observed["receipt_sha256"],
            "expected_state": observed["observation"]["state"],
            "expected_tree_sha256": observed["observation"]["tree_sha256"],
            "confirmed": True,
            "note": "Own fixture state acknowledged; outcome remains unknown",
        }
        response = client.post(
            "/api/v1/skills/ops",
            json={"op": "reconcile", "machine_id": machine, "payload": payload},
            headers=headers["operator"],
        )
        assert response.status_code == 201, response.text
        assert runner.poll_once()["done"] == 1
        reconciled = inspect()
        assert reconciled["receipt_state"] == "manually_reconciled"
        assert reconciled["manual_review_required"] is False
        assert reconciled["original_operation_outcome"] == "unknown"
        assert receipt.read_bytes() == original_bytes and len(calls) == 1
        assert (
            client.get(f"/api/v1/skills/op/{original['id']}", headers=headers["operator"]).json()[
                "op"
            ]["status"]
            == "failed"
        )
        (installed / "SKILL.md").write_bytes(b"changed after review")
        assert inspect()["manual_review_required"] is True


class _InstallStore:
    """Minimal stub: operation -> version -> skill asset chain for install verification."""

    def __init__(self, org="org-1", asset_org="org-1", asset_type="skill", digest="a" * 64):
        self.target = {"id": "t1", "operation_id": "op1"}
        self.op = {"id": "op1", "organization_id": org, "asset_version_id": "v1"}
        self.version = {
            "id": "v1",
            "asset_id": "a1",
            "manifest": {"skill_package": {"package_sha256": digest}},
        }
        self.asset = {"id": "a1", "organization_id": asset_org, "asset_type": asset_type}

    def get_operation_target(self, _id):
        return self.target

    def get_change_operation(self, _id):
        return self.op

    def get_asset_version(self, _id):
        return self.version

    def get_asset(self, _id):
        return self.asset


INSTALL = {"action": "install", "operation_target_id": "t1"}


def _eligible(monkeypatch, value):
    monkeypatch.setattr(
        "agentcenter.services.skill_registration.evaluate_version",
        lambda *_a, **_k: {"service_catalog_eligible": value},
    )


def test_install_authorization_fails_closed_without_current_approval(monkeypatch):
    _eligible(monkeypatch, False)  # expired, revoked, stale or policy disabled
    with pytest.raises(InstallBlocked) as blocked:
        verify_install_authorization(_InstallStore(), "org-1", INSTALL)
    assert (blocked.value.status, blocked.value.code) == (403, "skill_registration_blocked")


def test_install_authorization_blocks_cross_org_and_unverifiable_chain(monkeypatch):
    _eligible(monkeypatch, True)
    for store in (_InstallStore(org="other"), _InstallStore(asset_org="other")):
        with pytest.raises(InstallBlocked):
            verify_install_authorization(store, "org-1", INSTALL)
    broken = _InstallStore()
    broken.get_operation_target = lambda _id: None
    with pytest.raises(InstallBlocked):
        verify_install_authorization(broken, "org-1", INSTALL)


def test_install_authorization_requires_matching_package_hash_before_local_write(monkeypatch):
    _eligible(monkeypatch, True)
    store = _InstallStore()
    verify_install_authorization(store, "org-1", INSTALL)  # claim: approval only
    for supplied in (None, "", "b" * 64):
        with pytest.raises(InstallBlocked) as blocked:
            verify_install_authorization(
                store, "org-1", INSTALL, package_sha256=supplied, require_hash=True
            )
        assert (blocked.value.status, blocked.value.code) == (409, "package_hash_mismatch")
    verify_install_authorization(
        store, "org-1", INSTALL, package_sha256="a" * 64, require_hash=True
    )


def test_non_install_commands_are_never_blocked_so_installed_skills_stay_untouched(monkeypatch):
    _eligible(monkeypatch, False)
    for action in ("remove", "disable", "enable", "disconnect"):
        verify_install_authorization(
            _InstallStore(), "org-1", {"action": action, "operation_target_id": "t1"}
        )
