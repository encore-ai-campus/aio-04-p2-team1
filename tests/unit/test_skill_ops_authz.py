"""skill-ops-authz-v1 permission matrix (docs/skill-ops-authz-v1.json).

Viewer sessions may mutate only machines they own; operator/API-key behavior is
unchanged. These tests intentionally exercise the organization API surface rather
than connector execution: no local files are written and no Skill code runs.
"""

from __future__ import annotations

import secrets
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.security import SESSION_COOKIE, hash_token
from agentcenter.services.operations import create_operation
from agentcenter.store.db import Store

REPO = "owner/skillrepo"


def _cookie(token: str) -> dict[str, str]:
    return {"Cookie": f"{SESSION_COOKIE}={token}"}


def _idem() -> dict[str, str]:
    return {"Idempotency-Key": "authz-" + secrets.token_hex(8)}


def _user(store: Store, org_id: str, sub: str, role: str) -> tuple[str, str]:
    user = store.upsert_oidc_user(
        "https://idp.test", sub, display_name=sub, email=f"{sub}@example.com"
    )
    store.ensure_membership(org_id, str(user["id"]), role=role)
    token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(user["id"], hash_token(token), org_id=org_id)
    return str(user["id"]), token


def _seed(store: Store) -> dict[str, Any]:
    org = store.create_organization("SkillAuthzOrg")
    oid = str(org["id"])
    viewer_id, viewer_token = _user(store, oid, "authz-viewer", "viewer")
    operator_id, operator_token = _user(store, oid, "authz-operator", "operator")
    approver_id, approver_token = _user(store, oid, "authz-approver", "approver")
    other_id, _other_token = _user(store, oid, "authz-other", "viewer")

    machines: dict[str, str] = {}
    connectors: dict[str, str] = {}
    snapshots: dict[str, str] = {}
    for label, owner in (
        ("owned", viewer_id),
        ("other", other_id),
        ("ownerless", ""),
    ):
        machine = store.create_machine(oid, f"{label}-mac", owner_user_id=owner)
        mid = str(machine["id"])
        machines[label] = mid
        cred = f"conn-{label}-" + secrets.token_urlsafe(12)
        conn = store.create_connector(oid, mid, hash_token(cred))
        connectors[label] = str(conn["id"])
        snap = store.create_inventory_snapshot(
            organization_id=oid, machine_id=mid, configuration_hash=f"cfg-{label}"
        )
        snapshots[label] = str(snap["id"])

    # Radar scan/delete actions are only offered for repos present in radar.
    radar_snapshot = store.save_radar_snapshot("claude", "2026-01-01", {})
    store.add_radar_item(
        radar_snapshot,
        {"rank": 1, "repo_full_name": REPO, "repo_url": f"https://github.com/{REPO}"},
    )

    asset = store.create_asset(organization_id=oid, name="authz-asset", asset_type="skill")
    version = store.create_asset_version(
        asset_id=str(asset["id"]), source_ref="a" * 40, content_hash="b" * 64
    )
    return {
        "org_id": oid,
        "viewer_id": viewer_id,
        "viewer": viewer_token,
        "operator_id": operator_id,
        "operator": operator_token,
        "approver_id": approver_id,
        "approver": approver_token,
        "other_id": other_id,
        "machines": machines,
        "connectors": connectors,
        "snapshots": snapshots,
        "asset_version_id": str(version["id"]),
    }


@pytest.fixture()
def authz_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "skill-authz.db")
    app = create_app(
        settings=Settings(mode="debug", db_path=tmp_path / "skill-authz.db"), store=store
    )
    seeded = _seed(store)
    yield store, seeded, app
    store.close()


def _set_enabled(machine_id: str, enabled: bool = False) -> dict[str, Any]:
    return {
        "op": "set_enabled",
        "machine_id": machine_id,
        "payload": {"source_id": "claude", "name": "demo", "enabled": enabled},
    }


def _audit_rows(store: Store, org_id: str, action: str) -> list[dict[str, Any]]:
    rows = store._conn.execute(
        "SELECT * FROM audit_logs WHERE organization_id=? AND action=?",
        (org_id, action),
    ).fetchall()
    return [dict(r) for r in rows]


def _post_skill_op(c: TestClient, token: str, body: dict[str, Any]):
    return c.post("/api/v1/skills/ops", json=body, headers=_cookie(token))


def test_skill_ops_viewer_can_queue_mutation_ops_on_owned_machine(authz_env):
    store, w, app = authz_env
    mid = w["machines"]["owned"]
    hex32 = "a" * 32
    hex64 = "b" * 64
    bodies = [
        _set_enabled(mid),
        {"op": "write_file", "machine_id": mid, "payload": {
            "source_id": "claude", "name": "demo", "path": "SKILL.md", "content": "# demo"}},
        {"op": "uninstall", "machine_id": mid, "payload": {"source_id": "claude", "name": "demo"}},
        {"op": "backup", "machine_id": mid, "payload": {"source_id": "claude", "name": "demo"}},
        {"op": "restore", "machine_id": mid, "payload": {
            "source_id": "claude", "backup_id": hex32, "confirmed": True}},
        {"op": "reconcile", "machine_id": mid, "payload": {
            "source_id": "claude", "name": "demo", "operation_id": "op-1", "backup_id": hex32,
            "confirmed": True, "expected_receipt_sha256": hex64,
            "expected_tree_sha256": hex64, "expected_state": "active",
            "note": "manual review completed in test"}},
    ]
    with TestClient(app) as c:
        for body in bodies:
            response = _post_skill_op(c, w["viewer"], body)
            assert response.status_code == 201, (body["op"], response.text)
            assert response.json()["op"]["machine_id"] == mid
        rows = store.list_skill_op_history(w["org_id"], machine_id=mid, limit=20)
        assert {row["op"] for row in rows} == {body["op"] for body in bodies}


def test_skill_ops_membership_matrix_allows_org_machines_and_denies_out_of_scope(authz_env):
    store, w, app = authz_env
    other_org = store.create_organization("OtherOrg")
    foreign = store.create_machine(str(other_org["id"]), "foreign-mac", owner_user_id="")
    with TestClient(app) as c:
        # viewer는 소유권 무관하게 조직 내 모든 머신을 변경할 수 있다(v2).
        for label in ("owned", "other", "ownerless"):
            response = _post_skill_op(c, w["viewer"], _set_enabled(w["machines"][label]))
            assert response.status_code == 201, (label, response.text)
        # approver도 동등하게 확장된다 — 멤버십 모델에서는 역할이 아니라 멤버십이 기준.
        response = _post_skill_op(c, w["approver"], _set_enabled(w["machines"]["other"]))
        assert response.status_code == 201, response.text
        # 비존재·타 조직 머신은 여전히 거부 — 두 경우를 구분하지 않는다(oracle 차단).
        for bad_mid in ("missing-machine", str(foreign["id"])):
            before = len(store.list_skill_op_history(w["org_id"], limit=50))
            response = _post_skill_op(c, w["viewer"], _set_enabled(bad_mid))
            assert response.status_code == 403, (bad_mid, response.text)
            assert response.json()["error"]["code"] == "machine_out_of_scope"
            assert response.json()["error"]["details"]["machine_ids"] == [bad_mid]
            assert len(store.list_skill_op_history(w["org_id"], limit=50)) == before
        denied = _audit_rows(store, w["org_id"], "machine_scope_denied")
        assert len(denied) >= 2
        assert all(
            row["decision"] == "denied" and row["reason"] == "machine_out_of_scope"
            for row in denied
        )


def test_skill_ops_operator_and_api_key_behavior_stays_fleet_wide(authz_env):
    _store, w, app = authz_env
    with TestClient(app) as c:
        for label in ("owned", "other", "ownerless"):
            response = _post_skill_op(c, w["operator"], _set_enabled(w["machines"][label], True))
            assert response.status_code == 201, (label, response.text)
        response = c.post(
            "/api/v1/skills/ops",
            json=_set_enabled(w["machines"]["ownerless"], True),
            headers={"X-API-Key": "test-machine-key"},
        )
        assert response.status_code == 201, response.text


def test_skill_ops_read_ops_and_legacy_install_ops_are_not_widened(authz_env):
    _store, w, app = authz_env
    mid = w["machines"]["owned"]
    read_bodies = [
        {"op": "read_file", "payload": {"source_id": "claude", "name": "demo", "path": "SKILL.md"}},
        {"op": "list_backups", "payload": {"source_id": "claude"}},
        {"op": "recovery_status", "payload": {"source_id": "claude", "backup_id": "a" * 32}},
    ]
    with TestClient(app) as c:
        for body in read_bodies:
            response = _post_skill_op(c, w["viewer"], {**body, "machine_id": mid})
            assert response.status_code == 403, (body["op"], response.text)
            assert response.json()["error"]["code"] == "forbidden"
        for op, payload in (
            ("install_git", {"source_id": "claude", "url": "https://github.com/o/r.git"}),
            ("upload", {
                "source_id": "claude", "name": "demo",
                "files": [{"path": "SKILL.md", "content": "x"}],
            }),
        ):
            response = _post_skill_op(
                c, w["viewer"], {"op": op, "machine_id": mid, "payload": payload}
            )
            assert response.status_code == 403, (op, response.text)
            assert response.json()["error"]["code"] == "skill_registration_blocked"


def test_skill_op_status_polling_is_org_wide_for_members(authz_env):
    store, w, app = authz_env
    own = store.create_skill_op(
        w["org_id"], machine_id=w["machines"]["owned"], op="set_enabled",
        payload={"source_id": "claude", "name": "demo", "enabled": False},
    )
    other = store.create_skill_op(
        w["org_id"], machine_id=w["machines"]["other"], op="set_enabled",
        payload={"source_id": "claude", "name": "demo", "enabled": False},
    )
    with TestClient(app) as c:
        response = c.get(f"/api/v1/skills/op/{own['id']}", headers=_cookie(w["viewer"]))
        assert response.status_code == 200, response.text
        assert response.json()["op"]["id"] == own["id"]
        # v2 — 다른 멤버 머신의 op 상태도 조회된다(mutation과 일관된 가시성).
        response = c.get(f"/api/v1/skills/op/{other['id']}", headers=_cookie(w["viewer"]))
        assert response.status_code == 200, response.text
        assert response.json()["op"]["id"] == other["id"]
        response = c.get(f"/api/v1/skills/op/{other['id']}", headers=_cookie(w["operator"]))
        assert response.status_code == 200


def test_skill_op_status_redacts_file_content_for_viewer_owner(authz_env):
    store, w, app = authz_env
    read_op = store.create_skill_op(
        w["org_id"], machine_id=w["machines"]["owned"], op="read_file",
        payload={"source_id": "claude", "name": "demo", "path": "SKILL.md"},
    )
    claim = store.claim_skill_op(
        str(read_op["id"]), organization_id=w["org_id"], machine_id=w["machines"]["owned"]
    )
    assert claim is not None
    store.finish_skill_op(
        str(read_op["id"]), organization_id=w["org_id"], machine_id=w["machines"]["owned"],
        status="done", claim_token=str(claim["claim_token"]),
        result={"content": "SECRET_FILE_CONTENT", "path": "SKILL.md"},
    )
    write_op = store.create_skill_op(
        w["org_id"], machine_id=w["machines"]["owned"], op="write_file",
        payload={
            "source_id": "claude", "name": "demo", "path": "SKILL.md",
            "content": "SECRET_WRITE_CONTENT",
        },
    )
    upload_op = store.create_skill_op(
        w["org_id"], machine_id=w["machines"]["owned"], op="upload",
        payload={
            "source_id": "claude", "name": "demo",
            "files": [{"path": "SKILL.md", "content": "SECRET_UPLOAD_CONTENT"}],
        },
    )
    doc_op = store.create_skill_op(
        w["org_id"], machine_id=w["machines"]["owned"], op="read_skill_doc",
        payload={"source_id": "claude", "name": "demo"},
    )
    claim = store.claim_skill_op(
        str(doc_op["id"]), organization_id=w["org_id"], machine_id=w["machines"]["owned"]
    )
    assert claim is not None
    store.finish_skill_op(
        str(doc_op["id"]), organization_id=w["org_id"], machine_id=w["machines"]["owned"],
        status="done", claim_token=str(claim["claim_token"]),
        result={
            "text": "SECRET_SKILL_DOC",
            "package_sha256_before": "a",
            "package_sha256_after": "a",
        },
    )
    with TestClient(app) as c:
        secret_cases = (
            (read_op["id"], "SECRET_FILE_CONTENT"),
            (write_op["id"], "SECRET_WRITE_CONTENT"),
            (upload_op["id"], "SECRET_UPLOAD_CONTENT"),
            (doc_op["id"], "SECRET_SKILL_DOC"),
        )
        for op_id, secret in secret_cases:
            response = c.get(f"/api/v1/skills/op/{op_id}", headers=_cookie(w["viewer"]))
            assert response.status_code == 200, response.text
            assert secret not in response.text
        response = c.get(f"/api/v1/skills/op/{read_op['id']}", headers=_cookie(w["viewer"]))
        assert response.json()["op"]["result"] == {}
        response = c.get(f"/api/v1/skills/op/{doc_op['id']}", headers=_cookie(w["viewer"]))
        assert response.json()["op"]["result"] == {}
        response = c.get(f"/api/v1/skills/op/{write_op['id']}", headers=_cookie(w["viewer"]))
        assert "content" not in response.json()["op"]["payload"]
        response = c.get(f"/api/v1/skills/op/{upload_op['id']}", headers=_cookie(w["viewer"]))
        assert "files" not in response.json()["op"]["payload"]
        response = c.get(f"/api/v1/skills/op/{read_op['id']}", headers=_cookie(w["operator"]))
        assert response.json()["op"]["result"]["content"] == "SECRET_FILE_CONTENT"

        viewer_history = c.get("/api/v1/skills/history", headers=_cookie(w["viewer"]))
        assert viewer_history.status_code == 200
        assert "SECRET_FILE_CONTENT" not in viewer_history.text
        assert "SECRET_WRITE_CONTENT" not in viewer_history.text
        assert "SECRET_UPLOAD_CONTENT" not in viewer_history.text
        assert "SECRET_SKILL_DOC" not in viewer_history.text
        viewer_rows = {row["id"]: row for row in viewer_history.json()["items"]}
        assert viewer_rows[str(read_op["id"])]["result"] == {}
        assert viewer_rows[str(doc_op["id"])]["result"] == {}
        assert "content" not in viewer_rows[str(write_op["id"])]["payload"]
        assert "files" not in viewer_rows[str(upload_op["id"])]["payload"]

        operator_history = c.get("/api/v1/skills/history", headers=_cookie(w["operator"]))
        assert "SECRET_FILE_CONTENT" not in operator_history.text
        assert "SECRET_WRITE_CONTENT" not in operator_history.text
        assert "SECRET_UPLOAD_CONTENT" not in operator_history.text
        assert "SECRET_SKILL_DOC" not in operator_history.text


def test_cross_member_op_polling_keeps_content_redacted(authz_env):
    store, w, app = authz_env
    # 다른 멤버(other) 소유 머신의 write_file op — v2에서 viewer 폴링은 열렸지만
    # 파일 내용 redaction은 역할 기반으로 그대로여야 한다.
    write_op = store.create_skill_op(
        w["org_id"], machine_id=w["machines"]["other"], op="write_file",
        payload={
            "source_id": "claude", "name": "demo", "path": "SKILL.md",
            "content": "CROSS_MEMBER_SECRET",
        },
    )
    with TestClient(app) as c:
        response = c.get(f"/api/v1/skills/op/{write_op['id']}", headers=_cookie(w["viewer"]))
        assert response.status_code == 200, response.text
        assert "CROSS_MEMBER_SECRET" not in response.text
        assert "content" not in response.json()["op"]["payload"]


def test_skill_history_is_org_wide_for_member_sessions(authz_env):
    store, w, app = authz_env
    for label in ("owned", "other", "ownerless"):
        store.create_skill_op(
            w["org_id"], machine_id=w["machines"][label], op="set_enabled",
            payload={"source_id": "claude", "name": label, "enabled": False},
        )
    with TestClient(app) as c:
        # v2 — viewer는 조직 전체 이력을 본다(메타데이터 — 내용은 redaction 유지).
        response = c.get("/api/v1/skills/history", headers=_cookie(w["viewer"]))
        assert response.status_code == 200, response.text
        assert {row["machine_id"] for row in response.json()["items"]} == set(
            w["machines"].values()
        )
        for label in ("other", "ownerless"):
            response = c.get(
                f"/api/v1/skills/history?machine_id={w['machines'][label]}",
                headers=_cookie(w["viewer"]),
            )
            assert response.status_code == 200
            assert len(response.json()["items"]) == 1
        # approver도 멤버십 모델에서 동등하게 열람한다.
        response = c.get("/api/v1/skills/history", headers=_cookie(w["approver"]))
        assert response.status_code == 200
        assert len(response.json()["items"]) == 3
        response = c.get("/api/v1/skills/history", headers=_cookie(w["operator"]))
        assert {row["machine_id"] for row in response.json()["items"]} == set(
            w["machines"].values()
        )


def test_skills_inventory_exposes_machine_owner_user_id(authz_env):
    store, w, app = authz_env
    store.replace_source_skills(
        w["org_id"],
        machine_id=w["machines"]["owned"],
        connector_id=w["connectors"]["owned"],
        source_id="claude",
        path="~/.claude/skills",
        reachable=True,
        skills_rows=[{"name": "demo", "relpath": "demo", "enabled": True}],
        synced_at="2026-01-01T00:00:00Z",
    )
    with TestClient(app) as c:
        response = c.get("/api/v1/skills", headers=_cookie(w["viewer"]))
        assert response.status_code == 200, response.text
        row = next(
            item for item in response.json()["items"]
            if item["machine_id"] == w["machines"]["owned"]
        )
        assert row["owner_user_id"] == w["viewer_id"]


def _operation_body(w: dict[str, Any], labels: list[str]) -> dict[str, Any]:
    return {
        "action": "disable",
        "asset_version_id": w["asset_version_id"],
        "expected_snapshot_id": w["snapshots"][labels[0]],
        "targets": [{"machine_id": w["machines"][label], "scope": "user"} for label in labels],
    }


def _post_operation(c: TestClient, token: str, body: dict[str, Any], key: str):
    return c.post(
        "/api/v1/operations",
        json=body,
        headers={**_cookie(token), "Idempotency-Key": key},
    )


def test_operation_creation_is_flat_for_members_and_atomic_for_invalid_targets(authz_env):
    store, w, app = authz_env
    with TestClient(app) as c:
        # v2 — mixed ownership은 더 이상 거부 사유가 아니다: viewer도 조직 내
        # 복수 머신 대상 operation을 만들 수 있다.
        response = _post_operation(
            c, w["viewer"], _operation_body(w, ["owned", "other"]), "mixed-1"
        )
        assert response.status_code == 201, response.text
        assert len(response.json()["targets"]) == 2

        # 무효한 머신이 하나라도 섞이면 전체가 원자적으로 거부된다.
        before_ops = store._conn.execute("SELECT COUNT(*) FROM change_operations").fetchone()[0]
        before_targets = store._conn.execute("SELECT COUNT(*) FROM operation_targets").fetchone()[0]
        body = _operation_body(w, ["owned"])
        body["targets"].append({"machine_id": "missing-machine", "scope": "user"})
        response = _post_operation(c, w["viewer"], body, "mixed-invalid-1")
        assert response.status_code == 403, response.text
        assert response.json()["error"]["code"] == "machine_out_of_scope"
        op_count = store._conn.execute("SELECT COUNT(*) FROM change_operations").fetchone()[0]
        target_count = store._conn.execute("SELECT COUNT(*) FROM operation_targets").fetchone()[0]
        assert op_count == before_ops
        assert target_count == before_targets

        oversized = _operation_body(w, ["owned"])
        oversized["targets"] = [
            {"machine_id": f"oversized-{index}", "scope": "user"} for index in range(201)
        ]
        response = _post_operation(c, w["viewer"], oversized, "oversized-1")
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "validation_failed"

        response = _post_operation(
            c, w["operator"], _operation_body(w, ["owned", "other"]), "op-mixed"
        )
        assert response.status_code == 201, response.text


def _planned_operation(store: Store, w: dict[str, Any], label: str) -> dict[str, Any]:
    created = create_operation(
        store,
        organization_id=w["org_id"],
        action="disable",
        asset_version_id=w["asset_version_id"],
        expected_snapshot_id=w["snapshots"][label],
        targets=[{"machine_id": w["machines"][label], "scope": "user"}],
        created_by="user:test",
    )
    return created["operation"]


def test_operation_lifecycle_is_flat_for_member_sessions(authz_env):
    store, w, app = authz_env
    own = _planned_operation(store, w, "owned")
    other = _planned_operation(store, w, "other")
    with TestClient(app) as c:
        # v2 — 다른 멤버 머신의 operation도 취소할 수 있다.
        response = c.post(
            f"/api/v1/operations/{other['id']}/cancel",
            json={"reason": "team member cancel"},
            headers={**_cookie(w["viewer"]), **_idem()},
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "cancelled"

        response = c.post(
            f"/api/v1/operations/{own['id']}/cancel",
            json={"reason": "mine"},
            headers={**_cookie(w["viewer"]), **_idem()},
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "cancelled"

        # apply/retry/rollback도 소유권이 아니라 조직 스코프로 판정한다.
        # (취소된 op는 invalid_state로 409가 정상 — 권한 거부가 아님을 확인하는 게 핵심)
        for suffix, body in (
            ("apply", {"expected_version": other["version"]}),
            ("retry", {}),
            ("rollback", {"mode": "prepare"}),
        ):
            response = c.post(
                f"/api/v1/operations/{other['id']}/{suffix}",
                json=body,
                headers={**_cookie(w["viewer"]), **_idem()},
            )
            # 403(권한)도 404(스코프 버그)도 아니어야 한다 — 상태 머신 거부(409)나
            # 검증 거부(422)·성공(200)만 허용.
            assert response.status_code in (200, 201, 409, 422), (
                suffix, response.status_code, response.text
            )


def test_operation_lifecycle_is_unaffected_by_ownership_reassignment(authz_env):
    store, w, app = authz_env
    own = _planned_operation(store, w, "owned")
    machine = store.get_machine(w["machines"]["owned"])
    assert machine is not None
    moved = store.update_machine(
        w["machines"]["owned"],
        expected_version=int(machine["version"]),
        owner_user_id=w["other_id"],
    )
    assert moved is not None
    with TestClient(app) as c:
        # v2 — 소유권이 다른 멤버에게 넘어가도 취소 권한은 변하지 않는다.
        response = c.post(
            f"/api/v1/operations/{own['id']}/cancel",
            json={"reason": "ownership changed"},
            headers={**_cookie(w["viewer"]), **_idem()},
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "cancelled"


def test_skill_history_and_status_are_unaffected_by_ownership_reassignment(authz_env):
    store, w, app = authz_env
    op = store.create_skill_op(
        w["org_id"], machine_id=w["machines"]["owned"], op="set_enabled",
        payload={"source_id": "claude", "name": "demo", "enabled": False},
    )
    machine = store.get_machine(w["machines"]["owned"])
    assert machine is not None
    moved = store.update_machine(
        w["machines"]["owned"],
        expected_version=int(machine["version"]),
        owner_user_id=w["other_id"],
    )
    assert moved is not None
    with TestClient(app) as c:
        # v2 — 소유권 재배정과 무관하게 조직 전체 이력·상태가 그대로 보인다.
        response = c.get("/api/v1/skills/history", headers=_cookie(w["viewer"]))
        assert response.status_code == 200
        assert len(response.json()["items"]) == 1
        response = c.get(f"/api/v1/skills/op/{op['id']}", headers=_cookie(w["viewer"]))
        assert response.status_code == 200, response.text


def test_radar_skill_actions_follow_the_same_membership_rule(authz_env):
    store, w, app = authz_env
    url = f"/api/v1/radar/repos/{REPO}/skill-actions"
    with TestClient(app) as c:
        # v2 — viewer는 소유권 무관하게 조직 내 모든 머신에 delete를 실행할 수 있다.
        # (scan은 repo 단위 dedup이라 머신별 반복 생성이 409 — delete로 매트릭스를 검증)
        for label in ("owned", "other", "ownerless"):
            response = c.post(
                url,
                json={"action": "delete", "machine_id": w["machines"][label]},
                headers={**_cookie(w["viewer"]), **_idem()},
            )
            assert response.status_code == 201, (label, response.text)
        # scan도 비소유 머신에서 생성된다.
        response = c.post(
            url,
            json={"action": "scan", "machine_id": w["machines"]["other"]},
            headers={**_cookie(w["viewer"]), **_idem()},
        )
        assert response.status_code == 201, response.text
        other_scan_id = str(response.json()["id"])

        # 비존재 머신은 여전히 거부된다.
        response = c.post(
            url,
            json={"action": "scan", "machine_id": "missing-machine"},
            headers={**_cookie(w["viewer"]), **_idem()},
        )
        assert response.status_code == 403, response.text
        assert response.json()["error"]["code"] == "machine_out_of_scope"

        # 다른 멤버 머신의 action도 취소할 수 있다.
        response = c.post(
            f"/api/v1/radar/skill-actions/{other_scan_id}/cancel",
            json={},
            headers={**_cookie(w["viewer"]), **_idem()},
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "cancelled"

