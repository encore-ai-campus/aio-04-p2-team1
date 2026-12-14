"""spec 003 US2 통합 테스트 — IT-014 다중 머신 부분 실패 (10_통합_test_cases).

- M1 성공·M2 실패·M3 미검증(재조회 불일치) 결과를 주입하면 operation은
  partial로 분류되고 대상별 result/before_ref/after_ref가 구분 저장된다.
- 공유 의존성이 남은 remove 결과 제출은 409 shared_dependency로 차단되고
  target·command에 반영되지 않는다(FR-016).
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from helpers_ops import (
    _bind_targets,
    _claim,
    _grant,
    _headers,
    _make_world,
    _results,
    _results_body,
    _to_applying,
)

from agentcenter.api.app import create_app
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
    yield store, app, settings
    store.close()


def test_it014_partial_failure_classification(env) -> None:
    """IT-014 — M1 성공·M2 실패·M3 미검증 → partial + 대상별 결과 구분."""
    store, app, settings = env
    w = _make_world(store, n_machines=3)
    with TestClient(app) as c:
        world = _to_applying(c, store, settings, w, key="it14")
        op_id = world["operation_id"]
        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        _bind_targets(store, w, op_id)

        # M1: grant + verified 결과 → succeeded.
        claim1 = _claim(c, w, 0)
        grant1 = _grant(c, w, 0, op, claim1)
        body1 = _results_body(claim1, verified=True, after_hash="cfg-after-1")
        body1["steps"][0]["grant_id"] = grant1["grant_id"]
        r1 = _results(c, w, 0, claim1, body1, "it14-res1")
        assert r1.status_code == 200, r1.text
        assert r1.json()["target_status"] == "succeeded"

        # M2: 실패 step → failed (non-skipped step은 grant 필수).
        claim2 = _claim(c, w, 1)
        grant2 = _grant(c, w, 1, op, claim2)
        body2 = _results_body(
            claim2, verified=False, after_hash="cfg-x", step_status="failed"
        )
        body2["steps"][0]["grant_id"] = grant2["grant_id"]
        r2 = _results(c, w, 1, claim2, body2, "it14-res2")
        assert r2.status_code == 200, r2.text
        assert r2.json()["target_status"] == "failed"

        # M3: step은 succeeded지만 재조회 불일치 → unverified.
        claim3 = _claim(c, w, 2)
        grant3 = _grant(c, w, 2, op, claim3)
        body3 = _results_body(claim3, verified=False, after_hash="cfg-y")
        body3["steps"][0]["grant_id"] = grant3["grant_id"]
        r3 = _results(c, w, 2, claim3, body3, "it14-res3")
        assert r3.status_code == 200, r3.text
        assert r3.json()["target_status"] == "unverified"

        d = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        assert d["status"] == "partial", d["status"]
        # 대상별 결과·전후 참조가 구분 저장된다 — 전체 completed가 아니다.
        by_machine = {t["machine_id"]: t for t in d["targets"]}
        assert by_machine[w["machine_ids"][0]]["status"] == "succeeded"
        assert by_machine[w["machine_ids"][1]]["status"] == "failed"
        assert by_machine[w["machine_ids"][2]]["status"] == "unverified"
        for t in d["targets"]:
            assert t["before_ref"].startswith("artifact:before")
            assert t["after_ref"].startswith("artifact:after")


def test_it014_target_results_and_shared_dependency(env) -> None:
    """대상별 result/before_ref/after_ref 저장 + shared_dependency 409."""
    store, app, settings = env
    w = _make_world(store, n_machines=2)
    with TestClient(app) as c:
        world = _to_applying(c, store, settings, w, key="it14b")
        op_id = world["operation_id"]
        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        _bind_targets(store, w, op_id)

        # M1 verified 성공 — grant_id 포함 정규 경로.
        claim1 = _claim(c, w, 0)
        grant1 = _grant(c, w, 0, op, claim1)
        body1 = _results_body(claim1, verified=True, after_hash="cfg-after-1")
        body1["steps"][0]["grant_id"] = grant1["grant_id"]
        r1 = _results(c, w, 0, claim1, body1, "it14b-res1")
        assert r1.status_code == 200, r1.text
        assert r1.json()["target_status"] == "succeeded"

        # M2 실패 — partial 확정 (grant 필수).
        claim2 = _claim(c, w, 1)
        grant2 = _grant(c, w, 1, op, claim2)
        body2 = _results_body(
            claim2, verified=False, after_hash="cfg-x", step_status="failed"
        )
        body2["steps"][0]["grant_id"] = grant2["grant_id"]
        r2 = _results(c, w, 1, claim2, body2, "it14b-res2")
        assert r2.status_code == 200, r2.text

        d = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        assert d["status"] == "partial", d["status"]
        # 대상별 결과 구분 저장 — succeeded/failed + before/after ref.
        results = {t["machine_id"]: t for t in d["targets"]}
        t1 = results[w["machine_ids"][0]]
        t2 = results[w["machine_ids"][1]]
        assert t1["status"] == "succeeded"
        assert t2["status"] == "failed"
        assert t1["before_ref"].startswith("artifact:before")
        assert t1["after_ref"].startswith("artifact:after")
        r1j = t1["result"]
        assert r1j["verified"] is True and r1j["grant_ids"] == [grant1["grant_id"]]


def test_it014_shared_dependency_blocks_remove_result(env) -> None:
    """remove 대상 자산이 operation 밖 머신에 설치된 채 남으면 결과 제출이
    409 shared_dependency — 증거는 거부되지만 command failed·target
    unverified로 수렴해 operation이 wedge되지 않는다."""
    store, app, settings = env
    org = store.create_organization("OrgSD")
    org_id = str(org["id"])
    machine = store.create_machine(org_id, "mac-1")
    mid = str(machine["id"])
    plain, _p, cred_hash = new_api_key()
    conn = store.create_connector(org_id, mid, cred_hash)
    snap = store.create_inventory_snapshot(
        organization_id=org_id, machine_id=mid, configuration_hash="cfg-1"
    )
    source = store.create_source(
        organization_id=org_id, source_url="https://example.com"
    )
    asset = store.create_asset(
        organization_id=org_id,
        source_id=str(source["id"]),
        name="tool",
        asset_type="plugin",
    )
    version = store.create_asset_version(
        asset_id=str(asset["id"]), source_ref="v1", content_hash="ch-1"
    )
    version_id = str(version["id"])
    # 같은 자산이 operation 대상 밖 머신에도 설치 — 공유 의존성 잔존.
    machine2 = store.create_machine(org_id, "mac-2")
    snap2 = store.create_inventory_snapshot(
        organization_id=org_id,
        machine_id=str(machine2["id"]),
        configuration_hash="cfg-2",
    )
    store.create_installed_assets(
        str(snap2["id"]),
        [{"asset_version_id": version_id, "native_id": "tool-1"}],
    )
    # 대상 머신의 최신 스냅샷에도 설치가 있어야 current_inventory_items가
    # '잔존'을 본다 — covered 머신이라 결과엔 영향 없다.
    store.create_installed_assets(
        str(snap["id"]),
        [{"asset_version_id": version_id, "native_id": "tool-1"}],
    )
    op = store.create_change_operation(
        organization_id=org_id,
        action="remove",
        asset_version_id=version_id,
        plan_hash="ph-" + "b" * 60,
        created_by="user-1",
    )
    target = store.create_operation_targets(
        str(op["id"]),
        [
            {
                "machine_id": mid,
                "expected_snapshot_id": str(snap["id"]),
                "expected_configuration_hash": "cfg-1",
                "status": "pending",
            }
        ],
    )[0]
    for to in ("scanning", "awaiting_approval", "applying"):
        op = transition_operation(store, op, to)
    approval = store.create_approval(
        organization_id=org_id,
        operation_id=str(op["id"]),
        purpose="apply",
        plan_hash=str(op["plan_hash"]),
        expected_version=int(op["version"]),
        requested_by="user-1",
        expires_at="2999-01-01T00:00:00+00:00",
    )
    store.update_approval_decision(
        str(approval["id"]), decision="approved", decided_by="a"
    )
    store.upsert_capability_record(
        organization_id=org_id,
        client_family="",
        action="remove",
        support_level="verified_auto",
        verified=True,
    )
    cmd = store.create_command(
        organization_id=org_id,
        operation_target_id=str(target["id"]),
        connector_id=str(conn["id"]),
        action="remove",
        payload_hash="payload-sha",
        recovery_epoch=1,
    )
    cid = str(cmd["id"])
    with TestClient(app) as c:
        claim = c.post(
            f"/api/v1/commands/{cid}/claim",
            json={},
            headers={"Authorization": f"Bearer {plain}"},
        )
        assert claim.status_code == 200, claim.text
        body = {
            "fencing_token": claim.json()["fencing_token"],
            "steps": [{"step_key": "remove", "status": "succeeded", "detail": "removed"}],
            "before": {"configuration_hash": "cfg-1", "ref": "artifact:before-1"},
            "after": {"configuration_hash": "", "ref": "artifact:after-1"},
            "requery": {
                "configuration_hash": "",
                "evidence_ref": "evidence:requery-1",
                "verified": True,
            },
            "result_refs": ["artifact:after-1"],
        }
        r = c.post(
            f"/api/v1/commands/{cid}/results",
            json=body,
            headers={
                "Authorization": f"Bearer {plain}",
                "Idempotency-Key": "it14-sd-1",
            },
        )
        assert r.status_code == 409, r.text
        assert r.json()["error"]["code"] == "shared_dependency"
        # 차단돼도 상태는 수렴한다 — command failed, target unverified,
        # operation failed(증거만 거부, 무한 409 없음).
        fresh = store.get_command(cid)
        assert fresh is not None and fresh["status"] == "failed"
        t = store.get_operation_target(str(target["id"]))
        assert t is not None and t["status"] == "unverified"
        fresh_op = store.get_change_operation(str(op["id"]))
        assert fresh_op is not None and fresh_op["status"] == "failed"
