"""spec 003 US1 통합 테스트 — 승인 기반 변경 수명주기 (10_통합_test_cases).

- POST /operations → scan → dispatch → awaiting_approval.
- POST /operations/{id}/approval-requests → 201 pending 승인
  (plan_hash·expected_version·expires_at·scope_snapshot 결합),
  동일 조건 재요청은 200 재사용.
- POST /approvals/{id}/decisions → approve/reject CAS,
  Idempotency-Key 재생·충돌.
- POST /operations/{id}/apply → 202 applying + commands 원자 발행
  (queued·payload_hash=plan_hash·recovery_epoch), outbox 기록.
- GET /operations/{id} 승인 목록, GET /audit-logs actor 분리.
- 교차 조직 404, 멱등 재전송.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.services.rules import RULE_SET_VERSION
from agentcenter.store.db import Store
from agentcenter.workers.dispatcher import default_handlers, run_dispatch_cycle


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """엄격 인증 환경 — api_key principal은 첫 active 조직·operator."""
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "agentcenter.db")
    settings = Settings(
        mode="debug",
        db_path=tmp_path / "agentcenter.db",
        artifact_root=tmp_path / "artifacts",
    )
    app = create_app(settings=settings, store=store)
    yield store, app, settings
    store.close()


def _headers() -> dict[str, str]:
    return {"Authorization": "Bearer test-machine-key"}


def _dispatch(store: Store, settings: Settings) -> dict:
    return run_dispatch_cycle(store, default_handlers(store, settings))


def _make_world(store: Store, *, org_name: str = "OrgOps", content_hash: str = "ch-1",
                asset_type: str = "skill") -> dict:
    org = store.create_organization(org_name)
    org_id = str(org["id"])
    machine = store.create_machine(org_id, "mac-1")
    snap = store.create_inventory_snapshot(
        organization_id=org_id,
        machine_id=str(machine["id"]),
        configuration_hash="cfg-1",
    )
    source = store.create_source(organization_id=org_id, source_url="https://example.com")
    asset = store.create_asset(
        organization_id=org_id,
        source_id=str(source["id"]),
        name="tool",
        asset_type=asset_type,
    )
    version = store.create_asset_version(
        asset_id=str(asset["id"]),
        source_ref="https://example.com/repo/archive.zip",
        content_hash=content_hash,
    )
    connector = store.create_connector(
        org_id, str(machine["id"]), credential_hash=f"cred-{machine['id']}"
    )
    return {
        "org_id": org_id,
        "machine_id": str(machine["id"]),
        "snapshot_id": str(snap["id"]),
        "version_id": str(version["id"]),
        "connector_id": str(connector["id"]),
    }


def _op_body(w: dict) -> dict:
    return {
        "action": "install",
        "asset_version_id": w["version_id"],
        "expected_snapshot_id": w["snapshot_id"],
        "targets": [{"machine_id": w["machine_id"], "scope": "user"}],
    }


def _post(c: TestClient, path: str, body: dict, key: str) -> object:
    return c.post(path, json=body, headers={**_headers(), "Idempotency-Key": key})


def _safe_scan_and_capability(store: Store, w: dict) -> None:
    report = store.create_scan_report(
        organization_id=w["org_id"],
        asset_version_id=w["version_id"],
        content_hash="ch-1",
        rule_version=RULE_SET_VERSION,
        status="queued",
    )
    store.update_scan_report(
        str(report["id"]), status="completed", risk="low", completeness="complete"
    )
    store.upsert_capability_record(
        organization_id=w["org_id"],
        client_family="",
        action="install",
        support_level="verified_auto",
        evidence_ref="it-evidence-1",
        verified=True,
    )


def _awaiting_approval(
    store: Store, settings: Settings, c: TestClient, w: dict, key: str = "k"
) -> dict:
    """create→scan→dispatch까지 수행해 awaiting_approval operation을 만든다.
    반환: GET /operations/{id} 응답 dict. TestClient는 lifespan이 store를
    닫으므로 테스트당 하나의 `with TestClient(app)` 블록을 공유해야 한다."""
    _safe_scan_and_capability(store, w)
    r = _post(c, "/api/v1/operations", _op_body(w), f"{key}-create")
    assert r.status_code == 201, r.text
    op_id = r.json()["id"]
    s = _post(c, f"/api/v1/operations/{op_id}/scan", {}, f"{key}-scan")
    assert s.status_code == 202, s.text
    stats = _dispatch(store, settings)
    assert stats["completed"] >= 1
    d = c.get(f"/api/v1/operations/{op_id}", headers=_headers())
    assert d.status_code == 200
    body = d.json()
    assert body["status"] == "awaiting_approval", body
    return {"operation_id": op_id, "detail": body}


@pytest.mark.parametrize("asset_type", ["plugin", "skill"])
def test_full_lifecycle_to_apply(env, asset_type) -> None:
    """US1 시나리오 1·2·7 — 생성→스캔→승인→apply→commands+감사."""
    store, app, settings = env
    w = _make_world(store, asset_type=asset_type)
    with TestClient(app) as c:
        world = _awaiting_approval(store, settings, c, w, key="life")
        op_id = world["operation_id"]
        op = world["detail"]
        plan_hash = op["plan_hash"]
        expected_version = op["version"]
        assert expected_version >= 3  # planned→scanning→awaiting_approval
        # approval-request — 201 pending, plan_hash·expected_version 결합.
        ar = _post(c, f"/api/v1/operations/{op_id}/approval-requests", {}, "ar-1")
        assert ar.status_code == 201, ar.text
        approval = ar.json()
        assert approval["decision"] == "pending"
        assert approval["purpose"] == "apply"
        assert approval["plan_hash"] == plan_hash
        assert approval["expected_version"] == expected_version
        assert approval["expires_at"]
        snap = approval["scope_snapshot"]
        assert snap["targets"][0]["machine_id"] == w["machine_id"]
        approval_id = approval["id"]

        # 동일 조건 재요청(다른 Idempotency-Key) → 200 기존 행 재사용.
        ar2 = _post(c, f"/api/v1/operations/{op_id}/approval-requests", {}, "ar-2")
        assert ar2.status_code == 200, ar2.text
        assert ar2.json()["id"] == approval_id
        assert len(store.list_approvals(w["org_id"], operation_id=op_id)) == 1

        # GET /operations/{id} — approvals 목록에 pending이 보인다.
        d = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        assert len(d["approvals"]) == 1
        assert d["approvals"][0]["id"] == approval_id

        # approve — plan_hash·expected_version 결합 검증.
        dec = _post(
            c,
            f"/api/v1/approvals/{approval_id}/decisions",
            {
                "decision": "approve",
                "plan_hash": plan_hash,
                "expected_version": expected_version,
            },
            "dec-1",
        )
        assert dec.status_code == 200, dec.text
        assert dec.json()["decision"] == "approved"
        assert dec.json()["decided_by"] == "api_key"

        # 동일 키 재전송 → 같은 응답 재생(결정 재실행 없음).
        dec2 = _post(
            c,
            f"/api/v1/approvals/{approval_id}/decisions",
            {
                "decision": "approve",
                "plan_hash": plan_hash,
                "expected_version": expected_version,
            },
            "dec-1",
        )
        assert dec2.status_code == 200
        assert dec2.json()["decision"] == "approved"
        # 다른 키의 재결정 → 409 approval_decided.
        dec3 = _post(
            c,
            f"/api/v1/approvals/{approval_id}/decisions",
            {
                "decision": "reject",
                "plan_hash": plan_hash,
                "expected_version": expected_version,
            },
            "dec-2",
        )
        assert dec3.status_code == 409
        assert dec3.json()["error"]["code"] == "approval_decided"

        # apply — 202 applying + commands 원자 발행.
        ap = _post(
            c,
            f"/api/v1/operations/{op_id}/apply",
            {"expected_version": expected_version, "approval_id": approval_id},
            "apply-1",
        )
        if asset_type == "skill":
            assert ap.status_code == 403, ap.text
            assert ap.json()["error"]["code"] == "skill_registration_blocked"
            assert store.get_command_by_target(
                w["org_id"], str(op["targets"][0]["id"])
            ) is None
            assert not any(o.get("event_type") == "operation.applying"
                           for o in store.due_outbox(limit=100))
            return
        assert ap.status_code == 202, ap.text
        data = ap.json()
        assert data["status"] == "applying"
        assert data["approval_id"] == approval_id
        assert len(data["commands"]) == 1
        cmd = data["commands"][0]
        assert cmd["status"] == "queued"
        assert cmd["connector_id"] == w["connector_id"]
        assert cmd["action"] == "install"
        assert cmd["payload_hash"] == plan_hash
        assert cmd["recovery_epoch"] == settings.recovery_epoch

        # commands 원장 직접 확인 — UNIQUE 대상 키·fence=0·queued.
        target = store.list_operation_targets(w["org_id"], operation_id=op_id)[0]
        row = store.get_command_by_target(w["org_id"], str(target["id"]))
        assert row is not None
        assert row["status"] == "queued"
        assert row["fencing_token"] == 0
        assert row["payload_hash"] == plan_hash
        # outbox 이벤트가 같은 tx로 기록됐다.
        outbox = store.due_outbox(limit=10)
        assert any(
            o.get("aggregate_id") == op_id and o.get("event_type") == "operation.applying"
            for o in outbox
        )

        # 상태 확인 — applying, 승인은 approved 유지.
        d2 = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        assert d2["status"] == "applying"
        assert d2["approvals"][0]["decision"] == "approved"

        # apply 재시도(다른 키) — awaiting_approval이 아니므로 409.
        ap2 = _post(
            c,
            f"/api/v1/operations/{op_id}/apply",
            {"expected_version": expected_version + 1},
            "apply-2",
        )
        assert ap2.status_code == 409
        # 동일 키 재전송 → 저장된 202 재생.
        ap3 = _post(
            c,
            f"/api/v1/operations/{op_id}/apply",
            {"expected_version": expected_version, "approval_id": approval_id},
            "apply-1",
        )
        assert ap3.status_code == 202
        assert ap3.json()["status"] == "applying"


def test_apply_without_approval_denied(env) -> None:
    """승인 없는 apply — approval_missing 409, 쓰기 0회."""
    store, app, settings = env
    w = _make_world(store)
    with TestClient(app) as c:
        world = _awaiting_approval(store, settings, c, w, key="noapp")
        op_id = world["operation_id"]
        r = _post(
            c,
            f"/api/v1/operations/{op_id}/apply",
            {"expected_version": world["detail"]["version"]},
            "apply-noap",
        )
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "approval_missing"
        assert store.list_commands_for_connector(w["org_id"], w["connector_id"]) == []


def test_apply_pending_approval_denied(env) -> None:
    """pending(미결정) 승인으로 apply — approval_invalid 409."""
    store, app, settings = env
    w = _make_world(store)
    with TestClient(app) as c:
        world = _awaiting_approval(store, settings, c, w, key="pend")
        op_id = world["operation_id"]
        ar = _post(c, f"/api/v1/operations/{op_id}/approval-requests", {}, "ar-p")
        approval_id = ar.json()["id"]
        r = _post(
            c,
            f"/api/v1/operations/{op_id}/apply",
            {
                "expected_version": world["detail"]["version"],
                "approval_id": approval_id,
            },
            "apply-pend",
        )
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "approval_invalid"


def test_decision_reject_blocks_operation(env) -> None:
    """거부 결정 → 승인은 rejected, operation은 blocked(04 §1.1)."""
    store, app, settings = env
    w = _make_world(store)
    with TestClient(app) as c:
        world = _awaiting_approval(store, settings, c, w, key="rej")
        op_id = world["operation_id"]
        plan_hash = world["detail"]["plan_hash"]
        ver = world["detail"]["version"]
        ar = _post(c, f"/api/v1/operations/{op_id}/approval-requests", {}, "ar-r")
        aid = ar.json()["id"]
        dec = _post(
            c,
            f"/api/v1/approvals/{aid}/decisions",
            {"decision": "reject", "plan_hash": plan_hash, "expected_version": ver},
            "dec-r",
        )
        assert dec.status_code == 200
        assert dec.json()["decision"] == "rejected"
        d = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        assert d["status"] == "blocked"
        # blocked 작업의 apply는 invalid_state.
        ap = _post(
            c,
            f"/api/v1/operations/{op_id}/apply",
            {"expected_version": ver + 1},
            "apply-r",
        )
        assert ap.status_code == 409


def test_approval_request_requires_awaiting_approval(env) -> None:
    store, app, _ = env
    w = _make_world(store)
    _safe_scan_and_capability(store, w)
    with TestClient(app) as c:
        r = _post(c, "/api/v1/operations", _op_body(w), "op-ar-early")
        op_id = r.json()["id"]
        # planned 상태에서 승인 요청 → 409 invalid_state.
        ar = _post(c, f"/api/v1/operations/{op_id}/approval-requests", {}, "ar-early")
        assert ar.status_code == 409
        # Idempotency-Key 누락 → 422.
        ar2 = c.post(
            f"/api/v1/operations/{op_id}/approval-requests",
            json={},
            headers=_headers(),
        )
        assert ar2.status_code == 422
        assert ar2.json()["error"]["code"] == "idempotency_key_required"


def _seed_awaiting(store: Store, w: dict) -> dict:
    """API를 거치지 않고 awaiting_approval operation을 store로 직접 생성 —
    api_key principal은 첫 active 조직에만 귀속되므로 다른 조직의 리소스는
    서비스/스토어 경로로만 만들 수 있다."""
    op = store.create_change_operation(
        organization_id=w["org_id"],
        action="install",
        asset_version_id=w["version_id"],
        plan_hash="ph-" + w["org_id"],
        created_by="user-1",
    )
    for status in ("scanning", "awaiting_approval"):
        op = store.update_change_operation_status(
            str(op["id"]),
            expected_version=int(op["version"]),
            status=status,
        )
        assert op is not None
    store.create_operation_targets(
        str(op["id"]),
        [
            {
                "machine_id": w["machine_id"],
                "expected_snapshot_id": w["snapshot_id"],
                "expected_configuration_hash": "cfg-1",
            }
        ],
    )
    return op


def test_cross_org_isolation(env) -> None:
    """OrgSecond의 operation·approval은 OrgFirst(api_key)에서 404."""
    store, app, settings = env
    w1 = _make_world(store, org_name="OrgFirst")
    w2 = _make_world(store, org_name="OrgSecond", content_hash="ch-2")
    op2 = _seed_awaiting(store, w2)
    op2_id = str(op2["id"])
    # OrgSecond 소속 pending 승인도 직접 생성 — decision 호출이 404인지 검증.
    approval2 = store.create_approval(
        organization_id=w2["org_id"],
        operation_id=op2_id,
        purpose="apply",
        plan_hash=str(op2["plan_hash"]),
        expected_version=int(op2["version"]),
        requested_by="user-2",
        expires_at="2999-01-01T00:00:00+00:00",
    )
    with TestClient(app) as c:
        # OrgSecond operation 상세 → 404
        assert (
            c.get(f"/api/v1/operations/{op2_id}", headers=_headers()).status_code == 404
        )
        # OrgSecond approval-request → 404
        ar = _post(c, f"/api/v1/operations/{op2_id}/approval-requests", {}, "ar-x")
        assert ar.status_code == 404
        # OrgSecond apply → 404
        ap = _post(
            c,
            f"/api/v1/operations/{op2_id}/apply",
            {"expected_version": int(op2["version"])},
            "apply-x",
        )
        assert ap.status_code == 404
        # OrgSecond 소속 approval decision → 404 (존재 비공개)
        dec = _post(
            c,
            f"/api/v1/approvals/{approval2['id']}/decisions",
            {
                "decision": "approve",
                "plan_hash": str(op2["plan_hash"]),
                "expected_version": int(op2["version"]),
            },
            "dec-x",
        )
        assert dec.status_code == 404
        # OrgFirst 정상 경로는 여전히 동작.
        world1 = _awaiting_approval(store, settings, c, w1, key="org1b")
        ar1 = _post(
            c, f"/api/v1/operations/{world1['operation_id']}/approval-requests", {}, "ar-1b"
        )
        assert ar1.status_code == 201
