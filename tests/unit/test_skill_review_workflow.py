"""Own-fixture workflow connections; no external collection or Skill execution."""

import hashlib
import json
import uuid

import pytest
from connector.skill_ops import SkillOpsEngine, SkillOpsRunner
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.security import SESSION_COOKIE, hash_token
from agentcenter.services.extractor import ExtractedFile
from agentcenter.services.rules import RULE_SET_VERSION
from agentcenter.services.skill_package import package_snapshot
from agentcenter.services.skill_registration import registration_status
from agentcenter.services.skill_review import _pinned_origin
from agentcenter.store.db import Store


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "fixture-only")
    store = Store(tmp_path / "workflow.db")
    org = store.create_organization("Workflow fixtures")["id"]
    foreign = store.create_organization("Foreign")["id"]
    headers = {}
    for role in ("operator", "viewer"):
        user = store.upsert_oidc_user("https://fixture.invalid", role)
        store.ensure_membership(org, user["id"], role=role)
        token = "workflow-" + uuid.uuid4().hex
        store.create_session(user["id"], hash_token(token), org_id=org)
        headers[role] = {"Cookie": f"{SESSION_COOKIE}={token}"}
    machine = store.create_machine(org, "fixture-device")["id"]
    credential = "fixture-" + uuid.uuid4().hex
    store.create_connector(org, machine, hash_token(credential))
    snapshot = store.save_radar_snapshot("claude", "2026-12-09", {})
    store.add_radar_item(
        snapshot, {"rank": 1, "repo_full_name": "owner/fixture", "content_hash": "radar-cache"}
    )
    app = create_app(Settings(mode="debug", db_path=tmp_path / "workflow.db"), store=store)
    yield store, org, foreign, app, headers, machine, credential, tmp_path
    store.close()


def skill(store, org, *, name="fixture", source=True, data=b"own fixture"):
    asset = store.create_asset(organization_id=org, name=name, asset_type="skill")
    package = package_snapshot([ExtractedFile("SKILL.md", data)])
    commit, archive = "a" * 40, hashlib.sha256(data).hexdigest()
    provenance = (
        {
            "source_url": f"https://github.com/owner/fixture/archive/{commit}.zip",
            "source_ref": commit,
            "archive_sha256": archive,
        }
        if source
        else {}
    )
    version = store.create_asset_version(
        asset_id=asset["id"],
        source_ref=commit,
        content_hash=archive,
        manifest={
            "skill_package": package,
            "provenance": provenance,
            "readme": {"text": "fixture readme"},
        },
    )
    return asset, version, package


def link_body(version, package):
    return {
        "version_id": version["id"],
        "repo": "owner/fixture",
        "skill_path": "skills/demo",
        "commit_sha": "a" * 40,
        "package_sha256": package["package_sha256"],
    }


def test_radar_link_and_version_review_preserve_identity_and_gates(env):
    store, org, foreign, app, headers, _machine, _credential, _tmp = env
    asset, version, package = skill(store, org)
    _mirror_asset, mirror, _package = skill(store, org, name="mirror")
    foreign_asset, foreign_version, foreign_package = skill(store, foreign)
    original = store.get_asset_version(version["id"])["manifest"]
    report = store.create_scan_report(
        organization_id=org,
        asset_version_id=version["id"],
        content_hash=version["content_hash"],
        rule_version=RULE_SET_VERSION,
        status="queued",
    )
    store.update_scan_report(report["id"], status="completed", risk="low", completeness="complete")
    with TestClient(app) as client:
        url = f"/api/v1/assets/{asset['id']}/review-links"
        body = link_body(version, package)
        denied = client.post(
            url, json=body, headers={**headers["viewer"], "Idempotency-Key": "denied"}
        )
        assert denied.status_code == 403
        keyed = {**headers["operator"], "Idempotency-Key": "link-one"}
        result = client.post(url, json=body, headers=keyed)
        assert result.status_code == 201, result.text
        assert result.json()["service_catalog_eligible"] is False
        assert client.post(url, json=body, headers=keyed).json() == result.json()
        assert len(store.list_skill_review_links(org)) == 1
        assert store.get_asset_version(version["id"])["manifest"] == original
        store.create_skill_review_link(
            foreign,
            asset_version_id=foreign_version["id"],
            radar_repo="owner/fixture",
            skill_path=".",
            commit_sha="a" * 40,
            package_sha256=foreign_package["package_sha256"],
            radar_cache_sha256="radar-cache",
            created_by="foreign",
        )
        listed = client.get(
            "/api/v1/radar/review-assets?repo=owner/fixture", headers=headers["viewer"]
        )
        assert len(listed.json()["items"]) == 1
        assert listed.json()["items"][0]["asset_id"] == asset["id"]
        new = store.create_asset_version(
            asset_id=asset["id"], source_ref="new-ref", content_hash="new"
        )
        review = client.get(
            f"/api/v1/assets/{asset['id']}/review?version_id={version['id']}",
            headers=headers["viewer"],
        )
        assert review.status_code == 200, review.text
        data = review.json()
        assert data["asset_version_id"] == version["id"]
        assert data["korean_content"]["asset_version_id"] == version["id"]
        assert data["candidates"]["source_version_id"] == version["id"]
        assert data["scan_history"][0]["asset_version_id"] == version["id"]
        assert data["representative"]["recommended_version_id"] in {version["id"], mirror["id"]}
        assert data["service_catalog_eligible"] is False and data["registration_state"] == "blocked"
        checks = {r["id"]: r["status"] for r in data["registration_checks"]}
        assert checks["security"] == "matching_static_report_not_approval"
        assert checks["radar_link"] == "operator_linked_not_verified"
        latest = client.get(
            f"/api/v1/assets/{asset['id']}/review", headers=headers["viewer"]
        ).json()
        assert latest["asset_version_id"] == new["id"] and latest["radar_links"] == []
        unavailable = client.get(
            f"/api/v1/assets/{asset['id']}/review?method=semantic", headers=headers["viewer"]
        ).json()
        assert unavailable["candidates"]["status"] == "unavailable"
        assert unavailable["candidates"]["fallback_used"] is False
        assert unavailable["asset_version_id"] == new["id"]
        hidden = client.get(
            f"/api/v1/assets/{foreign_asset['id']}/review", headers=headers["operator"]
        )
        assert hidden.status_code == 404


def test_link_rejects_missing_source_bad_hash_path_and_cross_version(env):
    store, org, foreign, app, headers, _machine, _credential, _tmp = env
    asset, version, package = skill(store, org)
    _a, other, _p = skill(store, foreign)
    unbound, unbound_version, unbound_package = skill(store, org, source=False)
    with TestClient(app) as client:
        url = f"/api/v1/assets/{asset['id']}/review-links"
        for key, value, expected in (
            ("skill_path", "../escape", 422),
            ("package_sha256", "0" * 64, 409),
            ("version_id", "", 422),
            ("version_id", other["id"], 404),
            ("commit_sha", "b" * 40, 409),
        ):
            body = link_body(version, package)
            body[key] = value
            r = client.post(
                url, json=body, headers={**headers["operator"], "Idempotency-Key": uuid.uuid4().hex}
            )
            assert r.status_code == expected, r.text
        r = client.post(
            f"/api/v1/assets/{unbound['id']}/review-links",
            json=link_body(unbound_version, unbound_package),
            headers={**headers["operator"], "Idempotency-Key": "no-source"},
        )
        assert r.status_code == 409 and r.json()["error"]["code"] == "source_evidence_required"
        assert store.list_skill_review_links(org) == []


class LocalHTTP:
    def __init__(self, client, credential):
        self.client, self.headers = client, {"Authorization": f"Bearer {credential}"}

    def get_json(self, path):
        return self.client.get(path, headers=self.headers).json()

    def post_json(self, path, payload):
        response = self.client.post(path, json=payload, headers=self.headers)
        return response.status_code, response.json()


def test_local_history_receipt_backup_and_disabled_restore_connect(env):
    store, org, foreign, app, headers, machine, credential, tmp = env
    root = tmp / "skills"
    installed = root / "demo"
    installed.mkdir(parents=True)
    (installed / "SKILL.md").write_bytes(b"own fixture; never execute")
    foreign_machine = store.create_machine(foreign, "hidden-device")["id"]
    engine = SkillOpsEngine({"test": root})
    with TestClient(app) as client:
        runner = SkillOpsRunner(LocalHTTP(client, credential), engine=engine)
        r = client.post(
            "/api/v1/skills/ops",
            json={
                "op": "uninstall",
                "machine_id": machine,
                "payload": {"source_id": "test", "name": "demo"},
            },
            headers=headers["operator"],
        )
        assert r.status_code == 201
        operation_id = r.json()["op"]["id"]
        assert runner.poll_once()["done"] == 1
        history = client.get(
            "/api/v1/skills/history", params={"machine_id": machine}, headers=headers["operator"]
        ).json()
        entry = history["items"][0]
        assert entry["id"] == operation_id and entry["completed"] is True
        assert entry["receipt_state"] == "completed" and entry["service_catalog_eligible"] is False
        probe = client.post(
            "/api/v1/skills/ops", json=entry["recovery_status_request"], headers=headers["operator"]
        ).json()["op"]
        assert runner.poll_once()["done"] == 1
        observed = client.get(
            f"/api/v1/skills/op/{probe['id']}", headers=headers["operator"]
        ).json()["op"]
        assert observed["result"]["restore_available"] is True
        backup_id = observed["result"]["backup_id"]
        restore = client.post(
            "/api/v1/skills/ops",
            json={
                "op": "restore",
                "machine_id": machine,
                "payload": {"source_id": "test", "backup_id": backup_id, "confirmed": True},
            },
            headers=headers["operator"],
        )
        assert restore.status_code == 201
        assert runner.poll_once()["done"] == 1
        assert not installed.exists()
        assert (
            root / ".disabled" / "demo" / "SKILL.md"
        ).read_bytes() == b"own fixture; never execute"
        viewer_history = client.get("/api/v1/skills/history", headers=headers["viewer"])
        assert viewer_history.status_code == 200
        # skill-ops-authz-v2 — viewer도 조직 전체 이력을 본다(내용 redaction은 유지).
        assert len(viewer_history.json()["items"]) == 3
        assert (
            client.get(
                "/api/v1/skills/history",
                params={"machine_id": foreign_machine},
                headers=headers["operator"],
            ).status_code
            == 404
        )
        secret_op = store.create_skill_op(
            org,
            machine_id=machine,
            op="write_file",
            payload={"source_id": "test", "name": "demo", "path": "SKILL.md", "content": "SECRET"},
        )
        first = client.get("/api/v1/skills/history?limit=1", headers=headers["operator"]).json()
        assert first["items"][0]["id"] == secret_op["id"] and "SECRET" not in json.dumps(first)
        second = client.get(
            "/api/v1/skills/history",
            params={"limit": 1, "cursor": first["next_cursor"]},
            headers=headers["operator"],
        ).json()
        assert second["items"][0]["id"] != secret_op["id"]


def test_uncertain_receipt_requires_manual_reconciliation(env, monkeypatch):
    _store, _org, _foreign, _app, _headers, _machine, _credential, tmp = env
    root = tmp / "skills"
    installed = root / "demo"
    installed.mkdir(parents=True)
    (installed / "SKILL.md").write_bytes(b"original")
    engine = SkillOpsEngine({"test": root})
    monkeypatch.setattr(
        engine, "_op_uninstall", lambda p: (_ for _ in ()).throw(OSError("fixture stop"))
    )
    status, result, _error = engine.run_op(
        {"id": "interrupted", "op": "uninstall", "payload": {"source_id": "test", "name": "demo"}}
    )
    assert status == "failed" and result["execution_receipt"]["state"] == "outcome_unknown"
    status, probe, _error = engine.run_op(
        {
            "id": "probe",
            "op": "recovery_status",
            "payload": {"source_id": "test", "operation_id": "interrupted"},
        }
    )
    assert status == "done" and probe["manual_review_required"] is True
    assert probe["restore_available"] is False and installed.exists()


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://github.com/owner/fixture/archive/{sha}.zip", True),
        ("https://api.github.com/repos/owner/fixture/zipball/{sha}", True),
        ("https://github.com/owner/fixture/issues/{sha}", False),
        ("https://github.com.evil.invalid/owner/fixture/archive/{sha}.zip", False),
    ],
)
def test_link_source_checks_are_local_and_require_pinned_archive_url(url, expected):
    assert _pinned_origin(url.format(sha="a" * 40), "owner/fixture", "a" * 40) is expected


def test_common_block_reasons_never_accept_other_version_report(env):
    store, org, _foreign, _app, _headers, _machine, _credential, _tmp = env
    _a, version, _package = skill(store, org)
    _b, other, _p = skill(store, org)
    report = store.create_scan_report(
        organization_id=org,
        asset_version_id=other["id"],
        content_hash=version["content_hash"],
        rule_version=RULE_SET_VERSION,
        status="queued",
    )
    store.update_scan_report(report["id"], status="completed", risk="low", completeness="complete")
    result = registration_status(version, scan_report=store.get_scan_report(report["id"]))
    assert result["service_catalog_eligible"] is False
    assert {r["id"]: r["status"] for r in result["registration_checks"]}[
        "security"
    ] == "review_required"
