"""커맨드 results 검증·반영 통합 테스트 (06_API §4.2, spec US1 AC6, FR-016).

- POST /commands/{id}/results — fence·단계 결과·전후 해시·재조회 증거.
- 재조회 증거(verified+evidence_ref+after↔requery 해시 일치)가 있는
  대상만 succeeded — 전원 검증 시에만 operation completed, 혼합 partial,
  전원 실패 failed. pending target이 남으면 operation은 applying 유지.
- grant_id 참조 검증·issued→completed 전이·완료 단계 grant 재발급 409.
- 동일 본문 재제출 replay, 다른 본문 409 idempotency_conflict,
  stale fence 409, Idempotency-Key 필수.
- remove/disconnect의 공유 의존성 잔존 → 409 shared_dependency.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.api.appctx import build_app_context
from agentcenter.api.routers import commands as commands_router
from agentcenter.config import Settings
from agentcenter.security import new_api_key
from agentcenter.services.operations import transition_operation
from agentcenter.store.db import Store


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "agentcenter.db")
    settings = Settings(
        mode="debug",
        db_path=tmp_path / "agentcenter.db",
        artifact_root=tmp_path / "artifacts",
        command_lease_seconds=120,
        recovery_epoch=1,
    )
    app = create_app(settings=settings, store=store)
    commands_router.register(app, build_app_context(store=store, settings=settings))
    yield store, app, settings
    store.close()


def _org_headers() -> dict[str, str]:
    return {"Authorization": "Bearer test-machine-key"}


def _future_iso(hours: int = 24) -> str:
    return (datetime.now(UTC) + timedelta(hours=hours)).isoformat()


def _make_connector(store: Store, org_id: str, machine_id: str) -> tuple[dict, str]:
    plain, _prefix, cred_hash = new_api_key()
    conn = store.create_connector(org_id, machine_id, cred_hash)
    return conn, plain


def _make_world(
    store: Store,
    settings: Settings,
    *,
    action: str = "install",
    target_count: int = 1,
) -> dict:
    """applying operation + 승인 + capability + target/command/connector."""
    org = store.create_organization("OrgRes")
    org_id = str(org["id"])
    conn_plain = ""
    connector = None
    machine_ids: list[str] = []
    targets_in: list[dict] = []
    version_id = ""
    for i in range(target_count):
        machine = store.create_machine(org_id, f"mac-{i + 1}")
        machine_id = str(machine["id"])
        machine_ids.append(machine_id)
        snap = store.create_inventory_snapshot(
            organization_id=org_id, machine_id=machine_id, configuration_hash=f"cfg-{i + 1}"
        )
        targets_in.append(
            {
                "machine_id": machine_id,
                "expected_snapshot_id": str(snap["id"]),
                "expected_configuration_hash": f"cfg-{i + 1}",
                "status": "pending",
            }
        )
    source = store.create_source(organization_id=org_id, source_url="https://example.com")
    asset = store.create_asset(
        organization_id=org_id, source_id=str(source["id"]), name="tool", asset_type="plugin"
    )
    version = store.create_asset_version(
        asset_id=str(asset["id"]), source_ref="v1", content_hash="ch-1"
    )
    version_id = str(version["id"])
    connector, conn_plain = _make_connector(store, org_id, machine_ids[0])

    op = store.create_change_operation(
        organization_id=org_id,
        action=action,
        asset_version_id=version_id,
        plan_hash="ph-" + "d" * 60,
        created_by="user-1",
    )
    targets = store.create_operation_targets(str(op["id"]), targets_in)
    for to in ("scanning", "awaiting_approval", "applying"):
        op = transition_operation(store, op, to)
    approval = store.create_approval(
        organization_id=org_id,
        operation_id=str(op["id"]),
        purpose="apply",
        plan_hash=str(op["plan_hash"]),
        expected_version=int(op["version"]),
        requested_by="user-1",
        expires_at=_future_iso(),
    )
    store.update_approval_decision(
        str(approval["id"]), decision="approved", decided_by="user-1"
    )
    store.upsert_capability_record(
        organization_id=org_id,
        client_family="",
        action=action,
        support_level="verified_auto",
        verified=True,
    )
    commands = []
    for t in targets:
        commands.append(
            store.create_command(
                organization_id=org_id,
                operation_target_id=str(t["id"]),
                connector_id=str(connector["id"]),
                action=action,
                payload_hash="payload-sha",
                recovery_epoch=1,
            )
        )
    return {
        "org_id": org_id,
        "operation": op,
        "targets": targets,
        "commands": commands,
        "connector": connector,
        "connector_plain": conn_plain,
        "machine_ids": machine_ids,
        "version_id": version_id,
    }


def _claim(c: TestClient, w: dict, index: int = 0) -> dict:
    r = c.post(
        f"/api/v1/commands/{w['commands'][index]['id']}/claim",
        json={},
        headers={"Authorization": f"Bearer {w['connector_plain']}"},
    )
    assert r.status_code == 200, r.text
    return r.json()


def _grant(c: TestClient, w: dict, claim: dict, step_key: str = "install") -> dict:
    op = w["operation"]
    target = w["targets"][0]
    r = c.post(
        f"/api/v1/commands/{w['commands'][0]['id']}/authorize-write",
        json={
            "fencing_token": claim["fencing_token"],
            "plan_hash": str(op["plan_hash"]),
            "purpose": "apply",
            "step_key": step_key,
            "expected_configuration_hash": str(target["expected_configuration_hash"]),
            "recovery_epoch": 1,
        },
        headers={"Authorization": f"Bearer {w['connector_plain']}"},
    )
    assert r.status_code == 200, r.text
    return r.json()


def _results_body(claim: dict, *, verified: bool = True, grant_id: str = "",
                  step_status: str = "succeeded", after_hash: str = "cfg-after-1") -> dict:
    return {
        "fencing_token": claim["fencing_token"],
        "steps": [
            {
                "step_key": "install",
                "status": step_status,
                "grant_id": grant_id,
                "detail": "applied",
            }
        ],
        "before": {"configuration_hash": "cfg-1", "ref": "artifact:before-1"},
        "after": {"configuration_hash": after_hash, "ref": "artifact:after-1"},
        "requery": {
            "configuration_hash": after_hash if verified else "cfg-DIFFERENT",
            "evidence_ref": "evidence:requery-1" if verified else "",
            "verified": verified,
        },
        "result_refs": ["artifact:after-1"],
    }


def _conn_headers(w: dict) -> dict:
    return {"Authorization": f"Bearer {w['connector_plain']}"}


def test_results_verified_completes_operation(env) -> None:
    store, app, settings = env
    w = _make_world(store, settings)
    cid = str(w["commands"][0]["id"])
    with TestClient(app) as c:
        claim = _claim(c, w)
        grant = _grant(c, w, claim)
        body = _results_body(claim, verified=True, grant_id=grant["grant_id"])
        r = c.post(
            f"/api/v1/commands/{cid}/results",
            json=body,
            headers={**_conn_headers(w), "Idempotency-Key": "res-ok-1"},
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["status"] == "completed"
        assert data["target_status"] == "succeeded"
        assert data["operation_status"] == "completed"
        # command 종료 + grant 완료 전이
        cmd = store.get_command(cid)
        assert cmd is not None and cmd["status"] == "completed"
        grows = store.list_for_command(w["org_id"], cid)
        assert len(grows) == 1 and grows[0]["state"] == "completed"
        # operation_targets.result에 재조회 증거·fence·수행 시각 저장
        target = store.get_operation_target(str(w["targets"][0]["id"]))
        assert target is not None and target["status"] == "succeeded"
        result = json.loads(str(target["result"] or "{}"))
        assert result["verified"] is True
        assert result["fencing_token"] == claim["fencing_token"]
        assert result["performed_at"]
        assert result["grant_ids"] == [grant["grant_id"]]
        assert result["requery"]["evidence_ref"]
        # 완료 단계 grant 재발급 → 409
        r2 = c.post(
            f"/api/v1/commands/{cid}/authorize-write",
            json={
                "fencing_token": claim["fencing_token"],
                "plan_hash": str(w["operation"]["plan_hash"]),
                "purpose": "apply",
                "step_key": "install",
                "expected_configuration_hash": "cfg-1",
                "recovery_epoch": 1,
            },
            headers=_conn_headers(w),
        )
        assert r2.status_code == 409


def test_results_unverified_single_target_fails_operation(env) -> None:
    """재조회 증거 없는 결과는 succeeded가 아니다 — 단일 대상은 failed."""
    store, app, settings = env
    w = _make_world(store, settings)
    cid = str(w["commands"][0]["id"])
    with TestClient(app) as c:
        claim = _claim(c, w)
        grant = _grant(c, w, claim)
        body = _results_body(claim, verified=False, grant_id=grant["grant_id"])
        r = c.post(
            f"/api/v1/commands/{cid}/results",
            json=body,
            headers={**_conn_headers(w), "Idempotency-Key": "res-unv-1"},
        )
        assert r.status_code == 200, r.text
        data = r.json()
        # 재조회 미검증 → succeeded가 아니라 unverified, operation은 failed.
        assert data["target_status"] == "unverified"
        assert data["operation_status"] == "failed"


def test_results_partial_classification_two_targets(env) -> None:
    """IT-014 축소 — M1 성공·M2 실패 → operation partial, 대상별 결과 보존."""
    store, app, settings = env
    w = _make_world(store, settings, target_count=2)
    with TestClient(app) as c:
        claim1 = _claim(c, w, 0)
        grant1 = _grant(c, w, claim1)
        body1 = _results_body(claim1, verified=True, grant_id=grant1["grant_id"])
        r1 = c.post(
            f"/api/v1/commands/{w['commands'][0]['id']}/results",
            json=body1,
            headers={**_conn_headers(w), "Idempotency-Key": "res-p1"},
        )
        assert r1.status_code == 200, r1.text
        # 두 번째 target은 아직 pending — operation은 applying 유지
        assert r1.json()["operation_status"] == "applying"
        claim2 = _claim(c, w, 1)
        # 두 번째 command의 grant — step_key·target 해시는 다르다.
        op = w["operation"]
        target2 = w["targets"][1]
        g2 = c.post(
            f"/api/v1/commands/{w['commands'][1]['id']}/authorize-write",
            json={
                "fencing_token": claim2["fencing_token"],
                "plan_hash": str(op["plan_hash"]),
                "purpose": "apply",
                "step_key": "install",
                "expected_configuration_hash": str(target2["expected_configuration_hash"]),
                "recovery_epoch": 1,
            },
            headers=_conn_headers(w),
        )
        assert g2.status_code == 200, g2.text
        body2 = _results_body(
            claim2, verified=False, grant_id=g2.json()["grant_id"],
            step_status="failed",
        )
        body2["before"]["configuration_hash"] = "cfg-2"
        body2["after"]["configuration_hash"] = "cfg-after-2"
        body2["requery"]["configuration_hash"] = "cfg-DIFFERENT"
        r2 = c.post(
            f"/api/v1/commands/{w['commands'][1]['id']}/results",
            json=body2,
            headers={**_conn_headers(w), "Idempotency-Key": "res-p2"},
        )
        assert r2.status_code == 200, r2.text
        data2 = r2.json()
        assert data2["target_status"] == "failed"
        assert data2["operation_status"] == "partial"
        # 대상별 결과가 각각 저장됐다.
        t1 = store.get_operation_target(str(w["targets"][0]["id"]))
        t2 = store.get_operation_target(str(w["targets"][1]["id"]))
        assert t1 is not None and t1["status"] == "succeeded"
        assert t2 is not None and t2["status"] == "failed"


def test_results_duplicate_submission_idempotent(env) -> None:
    """동일 fence+본문 재제출 → replay, 다른 본문 → 409 idempotency_conflict."""
    store, app, settings = env
    w = _make_world(store, settings)
    cid = str(w["commands"][0]["id"])
    with TestClient(app) as c:
        claim = _claim(c, w)
        grant = _grant(c, w, claim)
        body = _results_body(claim, verified=True, grant_id=grant["grant_id"])
        r1 = c.post(
            f"/api/v1/commands/{cid}/results",
            json=body,
            headers={**_conn_headers(w), "Idempotency-Key": "res-dup-1"},
        )
        assert r1.status_code == 200
        # 동일 Idempotency-Key+본문 → 저장 응답 재생
        r2 = c.post(
            f"/api/v1/commands/{cid}/results",
            json=body,
            headers={**_conn_headers(w), "Idempotency-Key": "res-dup-1"},
        )
        assert r2.status_code == 200
        assert r2.json() == r1.json()
        # 다른 Idempotency-Key + 동일 본문 → 도메인 payload 해시 replay
        r3 = c.post(
            f"/api/v1/commands/{cid}/results",
            json=body,
            headers={**_conn_headers(w), "Idempotency-Key": "res-dup-2"},
        )
        assert r3.status_code == 200
        assert r3.json()["replayed"] is True
        # 다른 본문(다른 키) → 409 idempotency_conflict
        body_diff = _results_body(
            claim, verified=True, grant_id=grant["grant_id"], after_hash="cfg-after-X"
        )
        r4 = c.post(
            f"/api/v1/commands/{cid}/results",
            json=body_diff,
            headers={**_conn_headers(w), "Idempotency-Key": "res-dup-3"},
        )
        assert r4.status_code == 409
        assert r4.json()["error"]["code"] == "idempotency_conflict"
        # 같은 키 + 다른 본문 → IdempotencyGuard 409
        r5 = c.post(
            f"/api/v1/commands/{cid}/results",
            json=body_diff,
            headers={**_conn_headers(w), "Idempotency-Key": "res-dup-1"},
        )
        assert r5.status_code == 409
        assert r5.json()["error"]["code"] == "idempotency_conflict"


def test_results_stale_fence_and_missing_key(env) -> None:
    store, app, settings = env
    w = _make_world(store, settings)
    cid = str(w["commands"][0]["id"])
    with TestClient(app) as c:
        claim = _claim(c, w)
        # Idempotency-Key 누락 → 422
        r = c.post(
            f"/api/v1/commands/{cid}/results",
            json=_results_body(claim),
            headers=_conn_headers(w),
        )
        assert r.status_code == 422
        assert r.json()["error"]["code"] == "idempotency_key_required"
        # stale fence → 409 stale_fence
        body = _results_body(claim)
        body["fencing_token"] = int(claim["fencing_token"]) + 1
        r2 = c.post(
            f"/api/v1/commands/{cid}/results",
            json=body,
            headers={**_conn_headers(w), "Idempotency-Key": "res-stale-1"},
        )
        assert r2.status_code == 409
        assert r2.json()["error"]["code"] == "stale_fence"


def test_results_unknown_grant_id_rejected(env) -> None:
    store, app, settings = env
    w = _make_world(store, settings)
    cid = str(w["commands"][0]["id"])
    with TestClient(app) as c:
        claim = _claim(c, w)
        body = _results_body(claim, verified=True, grant_id="nonexistent-grant")
        r = c.post(
            f"/api/v1/commands/{cid}/results",
            json=body,
            headers={**_conn_headers(w), "Idempotency-Key": "res-g-1"},
        )
        assert r.status_code == 422


def test_results_shared_dependency_blocked(env) -> None:
    """FR-016 — remove 대상 자산이 다른 머신에 설치된 채 남아 있으면
    공유 의존성 잔존으로 409 shared_dependency. wedge 방지 계약:
    증거는 거부되지만 command는 failed·target은 unverified로 수렴해
    operation이 applying에 갇히지 않는다."""
    store, app, settings = env
    w = _make_world(store, settings, action="remove")
    # 같은 asset_version이 machine-2(이 operation 대상 밖)에 설치됨.
    machine3 = store.create_machine(w["org_id"], "mac-3")
    snap3 = store.create_inventory_snapshot(
        organization_id=w["org_id"], machine_id=str(machine3["id"]),
        configuration_hash="cfg-3",
    )
    store.create_installed_assets(
        str(snap3["id"]),
        [{"asset_version_id": w["version_id"], "native_id": "tool-1"}],
    )
    # 대상 머신 자신의 최신 스냅샷에도 설치가 있어야 '잔존'이 판정된다 —
    # covered 집합에 들어가므로 결과에 영향 없다.
    snap1 = store.create_inventory_snapshot(
        organization_id=w["org_id"], machine_id=w["machine_ids"][0],
        configuration_hash="cfg-1",
    )
    store.create_installed_assets(
        str(snap1["id"]),
        [{"asset_version_id": w["version_id"], "native_id": "tool-1"}],
    )
    cid = str(w["commands"][0]["id"])
    with TestClient(app) as c:
        claim = _claim(c, w)
        body = _results_body(claim, verified=True, after_hash="")
        body["after"]["configuration_hash"] = ""
        body["requery"]["configuration_hash"] = ""
        r = c.post(
            f"/api/v1/commands/{cid}/results",
            json=body,
            headers={**_conn_headers(w), "Idempotency-Key": "res-sd-1"},
        )
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "shared_dependency"
        # 차단된 제출도 상태는 수렴한다 — command failed, target
        # unverified, operation failed(무한 409 wedge 없음).
        cmd = store.get_command(cid)
        assert cmd is not None and cmd["status"] == "failed"
        target = store.get_operation_target(str(w["targets"][0]["id"]))
        assert target is not None and target["status"] == "unverified"
        op = store.get_change_operation(str(w["operation"]["id"]))
        assert op is not None and op["status"] == "failed"


def test_results_remove_without_shared_deps_succeeds(env) -> None:
    """다른 머신에 설치가 없으면 remove 결과는 정상 반영된다."""
    store, app, settings = env
    w = _make_world(store, settings, action="remove")
    cid = str(w["commands"][0]["id"])
    with TestClient(app) as c:
        claim = _claim(c, w)
        grant = _grant(c, w, claim)
        body = _results_body(claim, verified=True, grant_id=grant["grant_id"], after_hash="")
        body["after"]["configuration_hash"] = ""
        body["requery"]["configuration_hash"] = ""
        r = c.post(
            f"/api/v1/commands/{cid}/results",
            json=body,
            headers={**_conn_headers(w), "Idempotency-Key": "res-sd-2"},
        )
        assert r.status_code == 200, r.text
        assert r.json()["operation_status"] == "completed"


def test_results_cross_connector_and_org_member(env) -> None:
    """타 커넥터 credential·다른 조직 멤버는 404 — 존재 비공개."""
    store, app, settings = env
    w = _make_world(store, settings)
    machine2 = store.create_machine(w["org_id"], "mac-9")
    conn2, plain2 = _make_connector(store, w["org_id"], str(machine2["id"]))
    cid = str(w["commands"][0]["id"])
    with TestClient(app) as c:
        # 먼저 정상 claim으로 fence 획득(조직 멤버 api_key로 대체 가능)
        claim = _claim(c, w)
        grant = _grant(c, w, claim)
        body = _results_body(claim, verified=True, grant_id=grant["grant_id"])
        # 다른 커넥터 credential → 404
        r = c.post(
            f"/api/v1/commands/{cid}/results",
            json=body,
            headers={
                "Authorization": f"Bearer {plain2}",
                "Idempotency-Key": "res-x-1",
            },
        )
        assert r.status_code == 404
        # 조직 멤버(api_key)도 결과 제출 가능 — 조직 스코프만 검사
        r2 = c.post(
            f"/api/v1/commands/{cid}/results",
            json=body,
            headers={**_org_headers(), "Idempotency-Key": "res-x-2"},
        )
        assert r2.status_code == 200, r2.text
        assert r2.json()["status"] == "completed"
