"""radar-install-v1 stages 5-7: consent -> operation + recorded approval -> apply -> connector
install into the consented source -> inventory confirmation.

Own fixtures only: no Skill execution, no network, no real user directories. The catalog
gate stays off (no v2 approval evidence, publication env unset): only the personal consent
authorizes the install, and only for its own user, machine, source and digest.
"""

from __future__ import annotations

import json
import secrets

import pytest
from connector.skill_install_commands import ServerPackageStager, SkillInstallCommandRunner
from fastapi.testclient import TestClient
from helpers_ops import _bind_targets, _conn_headers, _post
from test_skill_install_gate import _approved_skill_world
from test_skill_install_package import FIXTURE_BYTES, HTTP, _materialize

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.security import SESSION_COOKIE, hash_token
from agentcenter.services import personal_install as pi
from agentcenter.services.skill_registration import PUBLICATION_ENV
from agentcenter.store.db import Store

CONSENTS = "/api/v1/skills/personal-installs"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    monkeypatch.delenv(PUBLICATION_ENV, raising=False)
    store = Store(tmp_path / "agentcenter.db")
    settings = Settings(
        mode="debug",
        db_path=tmp_path / "agentcenter.db",
        artifact_root=tmp_path / "artifacts",
        command_lease_seconds=120,
        recovery_epoch=1,
        personal_skill_install=True,
    )
    app = create_app(settings=settings, store=store)
    yield store, app, settings
    store.close()


def _user(store: Store, org: str, sub: str, role: str = "operator") -> tuple[str, dict]:
    user = store.upsert_oidc_user("https://idp.test", sub, display_name=sub,
                                  email=f"{sub}@example.com")
    store.ensure_membership(org, str(user["id"]), role=role)
    token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(user["id"], hash_token(token), org_id=org)
    return str(user["id"]), {"Cookie": f"{SESSION_COOKIE}={token}"}


def _world(store: Store, *, owner_role: str = "operator"):
    w = _approved_skill_world(store, approve=False)  # catalog approval missing on purpose
    org, mid = w["org_id"], w["machine_ids"][0]
    owner_id, owner = _user(store, org, "owner", role=owner_role)
    _other_id, other = _user(store, org, "other")
    assert store.update_machine(mid, expected_version=1, owner_user_id=owner_id)
    with store.tx() as c:
        c.execute(
            "INSERT INTO skill_sources(id,organization_id,machine_id,source_id,path,reachable)"
            " VALUES('src-claude',?,?,'claude','~/.claude/skills',1)",
            (org, mid),
        )
    return w, owner, other


def _consent(c, w, headers):
    report = c.app.state.store.list_scan_reports(
        w["org_id"], asset_version_id=w["version_id"], limit=1
    )[0]
    body = {
        "asset_version_id": w["version_id"],
        "machine_id": w["machine_ids"][0],
        "skill_source_id": "claude",
        "consent": {"scan_report_id": report["id"], "risk": report["risk"],
                    "license_state": "unknown", "acknowledged": True,
                    "license_acknowledged": True},
    }
    return c.post(CONSENTS, json=body, headers=headers)


def _start(c, consent_id, headers):
    return c.post(f"{CONSENTS}/{consent_id}/operation", json={}, headers=headers)


def _apply(c, started, key):
    return _post(
        c,
        started["apply_url"],
        {"expected_version": started["expected_version"], "approval_id": started["approval_id"]},
        key,
    )


def test_personal_install_end_to_end_into_consented_source(env, tmp_path) -> None:
    store, app, settings = env
    w, owner, other = _world(store)
    _materialize(store, settings, w)
    claude_dir, codex_dir = tmp_path / "claude", tmp_path / "codex"
    with TestClient(app) as c:
        consent = _consent(c, w, owner)
        assert consent.status_code == 201, consent.text
        cid = consent.json()["id"]
        assert consent.json()["planned_folder_name"] == "gated"

        assert _start(c, cid, other).status_code == 403  # not the consenting user
        started = _start(c, cid, owner)
        assert started.status_code == 201, started.text
        s = started.json()
        assert s["operation_status"] == "awaiting_approval"
        assert _start(c, cid, owner).json()["error"]["code"] == "consent_used"

        approval = store.get_approval(s["approval_id"])
        assert approval["decision"] == "approved"
        scope = json.loads(approval["scope_snapshot"])
        assert scope["basis"] == "personal_install" and scope["consent_id"] == cid
        assert _apply(c, s, "pi-apply").status_code == 202
        _bind_targets(store, w, s["operation_id"])

        synced: list[int] = []
        http = HTTP(c, _conn_headers(w, 0))
        runner = SkillInstallCommandRunner(
            http, "self", None,
            stage=ServerPackageStager(http, workdir=tmp_path),
            source_dirs={"claude": claude_dir, "codex": codex_dir},
            after_install=lambda: synced.append(1),
        )
        summary = runner.poll_once()
        assert summary["done"] == 1, summary
        assert (claude_dir / "gated" / "SKILL.md").read_bytes() == FIXTURE_BYTES
        assert not (codex_dir / "gated").exists()
        assert synced == [1]  # one forced inventory sync after the write

        status = c.get(f"{CONSENTS}/{cid}", headers=owner).json()["install"]
        assert status["operation_status"] == "completed"
        assert status["state"] == "awaiting_inventory"

        # Inventory reports the folder with a different digest -> mismatch, no auto retry.
        with store.tx() as cx:
            cx.execute(
                "INSERT INTO skills(id,organization_id,machine_id,source_id,name,relpath,"
                "enabled,package_sha256) VALUES('sk1',?,?,'claude','gated','gated',1,?)",
                (w["org_id"], w["machine_ids"][0], "0" * 64),
            )
        assert c.get(f"{CONSENTS}/{cid}", headers=owner).json()["install"]["state"] == (
            "inventory_mismatch"
        )
        with store.tx() as cx:
            cx.execute("UPDATE skills SET package_sha256=? WHERE id='sk1'",
                       (w["package"]["package_sha256"],))
        assert c.get(f"{CONSENTS}/{cid}", headers=owner).json()["install"]["state"] == (
            "verified_installed"
        )
        # Personal install never makes the version catalog-eligible.
        from agentcenter.services.skill_registration import evaluate_version

        status = evaluate_version(store, w["org_id"], w["version"])
        assert status["service_catalog_eligible"] is False


def test_personal_install_viewer_owner_can_consent_start_and_apply(env) -> None:
    """skill-ops-authz-v1 — a viewer who owns the machine can complete the
    personal-install API chain, including the explicit operation apply call."""
    store, app, settings = env
    w, owner, _other = _world(store, owner_role="viewer")
    _materialize(store, settings, w)
    with TestClient(app) as c:
        consent = _consent(c, w, owner)
        assert consent.status_code == 201, consent.text
        started = _start(c, consent.json()["id"], owner)
        assert started.status_code == 201, started.text
        body = started.json()
        applied = c.post(
            body["apply_url"],
            json={"expected_version": body["expected_version"], "approval_id": body["approval_id"]},
            headers={**owner, "Idempotency-Key": "viewer-pi-apply"},
        )
        assert applied.status_code == 202, applied.text
        assert applied.json()["status"] == "applying"


def test_personal_install_member_consent_is_org_wide_and_scope_denied_outside(env) -> None:
    store, app, settings = env
    w, owner, _other = _world(store, owner_role="viewer")
    _materialize(store, settings, w)
    other_user = store.upsert_oidc_user("https://idp.test", "pi-negative-other")
    other_machine = store.create_machine(
        w["org_id"], "pi-other", owner_user_id=str(other_user["id"])
    )
    ownerless = store.create_machine(w["org_id"], "pi-ownerless")
    with store.tx() as cx:
        for machine in (other_machine, ownerless):
            cx.execute(
                "INSERT INTO skill_sources(id,organization_id,machine_id,source_id,path,reachable)"
                " VALUES(?,?,?,'claude','~/.claude/skills',1)",
                (f"src-{machine['id'][:8]}", w["org_id"], str(machine["id"])),
            )
    report = store.list_scan_reports(w["org_id"], asset_version_id=w["version_id"], limit=1)[0]
    base = {
        "asset_version_id": w["version_id"],
        "skill_source_id": "claude",
        "consent": {"scan_report_id": report["id"], "risk": report["risk"],
                    "license_state": "unknown", "acknowledged": True,
                    "license_acknowledged": True},
    }
    other_org = store.create_organization("PIOtherOrg")
    foreign = store.create_machine(str(other_org["id"]), "pi-foreign")
    with TestClient(app) as c:
        # skill-ops-authz-v2 — 멤버는 소유권 무관하게 조직 내 머신에 consent할 수 있다.
        for machine in (other_machine, ownerless):
            response = c.post(
                CONSENTS, json={**base, "machine_id": machine["id"]}, headers=owner
            )
            assert response.status_code == 201, response.text
        # 비존재·타 조직 머신은 여전히 거부된다.
        for bad_mid in ("missing-machine", str(foreign["id"])):
            response = c.post(
                CONSENTS, json={**base, "machine_id": bad_mid}, headers=owner
            )
            assert response.status_code == 403, response.text
            assert response.json()["error"]["code"] == "machine_out_of_scope"


def test_target_exists_and_rescan_block_before_and_after_plan(env) -> None:
    store, app, settings = env
    w, owner, _other = _world(store)
    _materialize(store, settings, w)
    with TestClient(app) as c:
        cid = _consent(c, w, owner).json()["id"]
        with store.tx() as cx:
            cx.execute(
                "INSERT INTO skills(id,organization_id,machine_id,source_id,name,relpath,"
                "enabled) VALUES('sk0',?,?,'claude','gated','gated',0)",
                (w["org_id"], w["machine_ids"][0]),
            )
        r = _start(c, cid, owner)
        assert r.status_code == 409 and r.json()["error"]["code"] == "target_exists"
        with store.tx() as cx:
            cx.execute("DELETE FROM skills WHERE id='sk0'")

        started = _start(c, cid, owner).json()
        # A newer high-risk scan after planning withdraws the authorization at apply.
        from agentcenter.services.rules import RULE_SET_VERSION

        newer = store.create_scan_report(
            organization_id=w["org_id"], asset_version_id=w["version_id"],
            content_hash=w["version"]["content_hash"], rule_version=RULE_SET_VERSION,
            status="queued",
        )
        store.update_scan_report(newer["id"], status="completed", risk="high",
                                 completeness="complete")
        op = store.get_change_operation(started["operation_id"])
        assert pi.consent_for_operation(store, w["org_id"], op) is None
        r = _apply(c, started, "pi-apply-blocked")
        assert r.status_code == 403, r.text


def test_consent_does_not_authorize_other_operations(env) -> None:
    store, app, settings = env
    w, owner, _other = _world(store)
    _materialize(store, settings, w)
    with TestClient(app) as c:
        cid = _consent(c, w, owner).json()["id"]
        started = _start(c, cid, owner).json()
        op = store.get_change_operation(started["operation_id"])
        assert pi.consent_for_operation(store, w["org_id"], op) is not None
        # Same version, different operation (e.g. an api-key plan): no consent bound.
        fake = dict(op, id="other-op")
        assert pi.consent_for_operation(store, w["org_id"], fake) is None
        # skill-ops-authz-v2 — 머신 소유권 변경은 consent를 무효화하지 않는다
        # (멤버십이 권한 기준 — 소유권은 메타데이터).
        m = store.get_machine(w["machine_ids"][0])
        store.update_machine(m["id"], expected_version=int(m["version"]), owner_user_id="x")
        assert pi.consent_for_operation(store, w["org_id"], op) is not None


def test_runner_refuses_source_outside_allowlist(tmp_path) -> None:
    class Stub:
        def __init__(self):
            self.posts = []

        def get_json(self, _path):
            return None

        def post_json(self, path, payload, *, idempotency_key=None):
            self.posts.append((path, payload))
            if path.endswith("/claim"):
                return 200, {"fencing_token": 1}
            return 200, {}

    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "SKILL.md").write_bytes(b"x")
    http = Stub()
    runner = SkillInstallCommandRunner(
        http, "self", None, stage=lambda _cmd: (pkg, "demo", "devin"),
        source_dirs={"claude": tmp_path / "claude"},
    )
    out = runner.run_command({"id": "cmd-1", "action": "install"})
    assert out["reason"] == "source_not_allowed"
    assert not any(p.endswith("/authorize-write") for p, _ in http.posts)
    assert not (tmp_path / "claude").exists()


@pytest.mark.parametrize("changed_version", [False, True])
def test_personal_plan_binds_snapshot_client_for_exact_capability(env, changed_version):
    store, app, _settings = env
    w, owner, _other = _world(store)
    org, mid = w["org_id"], w["machine_ids"][0]
    client = store.create_client_installation(
        org, machine_id=mid, client_name="claude", provider_family="claude",
        client_version="1.0.0",
    )
    snapshot = store.create_inventory_snapshot(
        organization_id=org, machine_id=mid, client_id=client["id"],
        scope="user", configuration_hash="cfg-snap", entries=[],
    )
    with store.tx() as cx:
        cx.execute("DELETE FROM capability_records WHERE organization_id=?", (org,))
    store.upsert_capability_record(
        organization_id=org, client_family="claude", version_range="1.0.0",
        os=store.get_machine(mid)["os"], asset_type="skill", action="install",
        support_level="verified_auto", evidence_ref="exact-client-test", verified=True,
    )
    with TestClient(app) as c:
        consent = _consent(c, w, owner)
        assert consent.status_code == 201, consent.text
        started = _start(c, consent.json()["id"], owner)
        assert started.status_code == 201, started.text
        plan = started.json()
        targets = store.list_operation_targets(org, operation_id=plan["operation_id"])
        assert targets[0]["client_id"] == client["id"]
        assert targets[0]["expected_snapshot_id"] == snapshot["id"]
        if changed_version:
            store.update_client_installation_version(client["id"], client_version="2.0.0")
        applied = _apply(c, plan, "exact-client-apply")
        if changed_version:
            assert applied.status_code == 409, applied.text
            assert applied.json()["error"]["code"] == "unsupported_capability"
        else:
            assert applied.status_code == 202, applied.text


def test_personal_plan_failure_is_a_conflict_not_a_server_error(env):
    store, app, _settings = env
    w, owner, _other = _world(store)
    store.create_inventory_snapshot(
        organization_id=w["org_id"], machine_id=w["machine_ids"][0], client_id="missing-client",
        scope="user", configuration_hash="cfg-missing-client", entries=[],
    )
    with TestClient(app) as c:
        consent = _consent(c, w, owner)
        assert consent.status_code == 201, consent.text
        started = _start(c, consent.json()["id"], owner)
        assert started.status_code == 409, started.text
        assert started.json()["error"]["code"] == "operation_plan_failed"
        assert store.get_personal_install_consent(consent.json()["id"])["operation_id"] == ""
