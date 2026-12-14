"""spec 003 적대적 리뷰 수정 회귀 테스트.

보안 High 4 + 로직 High/Medium + 계약 항목별 회귀:
- H1 results의 write grant 필수·원장 상태/fence/plan/만료 검증,
  빈 after 해시의 verified 위장 차단.
- H2 동시 results 제출 패자의 target write 잔존 차단(단일 tx 원자화).
- H3 authorize-write check-then-act 원자화 — cancel/revoke 경합 시
  고아 grant 미발급.
- H4 rollback execute의 connector 무관 command 재사용(중복 복원 쓰기 차단).
- H5 재prepare가 복원 target 행을 계획에서 제외(plan_hash_mismatch 해소).
- H6 commands 폴링 SQL pushdown — 1000건 창 기아 해소.
- M-로직: reissue fencing_token 컬럼, prepare OperationError→409,
  expired grant delete+insert, cancel TOCTOU, shared_dependency
  물리 쓰기 전 차단 + results wedge 회피.
- 계약: recovery_epoch_mismatch 코드 통일, authorize-write 검증,
  command_results_recorded 감사 grant_ids/performed_at,
  results 비밀 필드 거부.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from helpers_ops import (
    _approve,
    _bind_targets,
    _claim,
    _create_op,
    _dispatch,
    _grant,
    _headers,
    _make_world,
    _post,
    _results,
    _results_body,
    _safe_scan_and_capability,
    _to_applying,
)

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.security import new_api_key
from agentcenter.services import recovery as recovery_svc
from agentcenter.services.operations import (
    OperationError,
    transition_operation,
)
from agentcenter.services.recovery import RecoveryError, prepare_rollback
from agentcenter.services.writegrants import (
    WriteGrantError,
    authorize_write,
)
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


def _future_iso(hours: int = 24) -> str:
    return (datetime.now(UTC) + timedelta(hours=hours)).isoformat()


def _partial_world(c, store, settings, key: str) -> tuple[dict, str]:
    """2대 apply — M1 성공·M2 실패(grant 포함) → partial."""
    w = _make_world(store, n_machines=2)
    world = _to_applying(c, store, settings, w, key=key)
    op_id = world["operation_id"]
    op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
    _bind_targets(store, w, op_id)
    claim1 = _claim(c, w, 0)
    grant1 = _grant(c, w, 0, op, claim1)
    body1 = _results_body(
        claim1, verified=True, after_hash="cfg-after-1", ref_prefix="backup"
    )
    body1["steps"][0]["grant_id"] = grant1["grant_id"]
    r1 = _results(c, w, 0, claim1, body1, f"{key}-res1")
    assert r1.status_code == 200, r1.text
    claim2 = _claim(c, w, 1)
    grant2 = _grant(c, w, 1, op, claim2)
    body2 = _results_body(
        claim2,
        verified=False,
        after_hash="cfg-x",
        step_status="failed",
        ref_prefix="backup",
    )
    body2["steps"][0]["grant_id"] = grant2["grant_id"]
    r2 = _results(c, w, 1, claim2, body2, f"{key}-res2")
    assert r2.status_code == 200, r2.text
    d = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
    assert d["status"] == "partial", d["status"]
    return w, op_id


def _rollback_command_ids(store: Store, op_id: str) -> list[str]:
    rows = store._conn.execute(
        "SELECT c.id FROM commands c"
        " JOIN operation_targets t ON t.id = c.operation_target_id"
        " WHERE t.operation_id = ? AND c.action = 'rollback'",
        (op_id,),
    ).fetchall()
    return [str(r["id"]) for r in rows]


def _approve_rollback(c, approval: dict, key: str) -> None:
    dec = _post(
        c,
        f"/api/v1/approvals/{approval['id']}/decisions",
        {
            "decision": "approve",
            "plan_hash": approval["plan_hash"],
            "expected_version": approval["expected_version"],
        },
        f"{key}-rdec",
    )
    assert dec.status_code == 200, dec.text


def _execute_rollback(c, op_id: str, approval: dict, plan_hash: str, key: str):
    op_now = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
    return _post(
        c,
        f"/api/v1/operations/{op_id}/rollback",
        {
            "mode": "execute",
            "approval_id": approval["id"],
            "plan_hash": plan_hash,
            "expected_version": op_now["version"],
        },
        key,
    )


def _prepare_rollback(c, op_id: str, key: str):
    return _post(
        c, f"/api/v1/operations/{op_id}/rollback", {"mode": "prepare"}, key
    )


def _to_awaiting_action(
    c, store: Store, settings: Settings, w: dict, key: str, action: str
) -> dict:
    """지정 action의 op 생성→scan→dispatch → awaiting_approval."""
    _safe_scan_and_capability(store, w, action)
    op_id = _create_op(c, w, key, action)
    s = _post(c, f"/api/v1/operations/{op_id}/scan", {}, f"{key}-scan")
    assert s.status_code == 202, s.text
    _dispatch(store, settings)
    d = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
    assert d["status"] == "awaiting_approval", d
    return {"operation_id": op_id}


# ---------------------------------------------------------------------------
# H1 — results의 write grant 필수·원장 검증
# ---------------------------------------------------------------------------


def test_h1_results_requires_grant_for_non_skipped_step(env) -> None:
    """grant_id 없는 succeeded/failed step은 422 — authorize-write 원장
    우회로 succeeded를 기록할 수 없다."""
    store, app, settings = env
    w = _make_world(store, n_machines=1)
    with TestClient(app) as c:
        world = _to_applying(c, store, settings, w, key="h1a")
        op_id = world["operation_id"]
        _bind_targets(store, w, op_id)
        claim = _claim(c, w, 0)
        body = _results_body(claim, verified=True, after_hash="cfg-after")
        r = _results(c, w, 0, claim, body, "h1a-res")
        assert r.status_code == 422, r.text
        assert r.json()["error"]["code"] == "validation_failed"
        # command는 여전히 running — 증거는 반영되지 않았다.
        cmd = store.get_command(w["targets_by_machine"][0]["command_id"])
        assert cmd is not None and cmd["status"] == "running"
        # skipped step은 grant 없이 허용 — 단 verified 주장은 못 한다.
        body2 = _results_body(claim, verified=False, after_hash="cfg-x")
        body2["steps"] = [{"step_key": "noop", "status": "skipped"}]
        r2 = _results(c, w, 0, claim, body2, "h1a-res2")
        assert r2.status_code == 200, r2.text
        assert r2.json()["target_status"] == "failed"
        assert r2.json()["operation_status"] == "failed"


def test_h1_grant_state_and_binding_mismatch_rejected(env) -> None:
    """completed 상태·타 step의 grant 참조·만료 grant는 422."""
    store, app, settings = env
    w = _make_world(store, n_machines=1)
    with TestClient(app) as c:
        world = _to_applying(c, store, settings, w, key="h1b")
        op_id = world["operation_id"]
        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        _bind_targets(store, w, op_id)
        claim = _claim(c, w, 0)
        grant = _grant(c, w, 0, op, claim)
        cmd_id = w["targets_by_machine"][0]["command_id"]
        # ① grant를 completed로 전이 → 같은 grant_id 참조는 422.
        row = store.get_write_authorization(grant["grant_id"])
        assert row is not None
        store.update_write_authorization_state(
            grant["grant_id"], expected_state="issued", state="completed"
        )
        body = _results_body(claim, verified=True, after_hash="cfg-after")
        body["steps"][0]["grant_id"] = grant["grant_id"]
        r = _results(c, w, 0, claim, body, "h1b-res1")
        assert r.status_code == 422, r.text
        # ② 다른 step_key의 grant 행이 없으면 422 — 교차 참조 불가.
        body2 = _results_body(claim, verified=True, after_hash="cfg-after")
        body2["steps"][0]["step_key"] = "other-step"
        body2["steps"][0]["grant_id"] = grant["grant_id"]
        r2 = _results(c, w, 0, claim, body2, "h1b-res2")
        assert r2.status_code == 422, r2.text
        # ③ 만료된 issued grant → 422 (재발급으로만 회복).
        store.update_write_authorization_state(
            grant["grant_id"], expected_state="completed", state="issued"
        )
        with store.tx() as tx:
            tx.execute(
                "UPDATE command_write_authorizations SET expires_at=? WHERE id=?",
                ("2000-01-01T00:00:00+00:00", grant["grant_id"]),
            )
        body3 = _results_body(claim, verified=True, after_hash="cfg-after")
        body3["steps"][0]["grant_id"] = grant["grant_id"]
        r3 = _results(c, w, 0, claim, body3, "h1b-res3")
        assert r3.status_code == 422, r3.text
        assert store.get_command(cmd_id)["status"] == "running"


def test_h1_empty_after_hash_cannot_fake_verified(env) -> None:
    """after.configuration_hash·ref가 모두 비면 verified 주장은
    unverified로 분류된다 — 빈 해시 일치 위장 차단."""
    store, app, settings = env
    w = _make_world(store, n_machines=1)
    with TestClient(app) as c:
        world = _to_applying(c, store, settings, w, key="h1c")
        op_id = world["operation_id"]
        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        _bind_targets(store, w, op_id)
        claim = _claim(c, w, 0)
        grant = _grant(c, w, 0, op, claim)
        body = _results_body(claim, verified=True, after_hash="cfg-after")
        body["steps"][0]["grant_id"] = grant["grant_id"]
        body["after"] = {"configuration_hash": "", "ref": ""}
        body["requery"]["configuration_hash"] = ""
        r = _results(c, w, 0, claim, body, "h1c-res")
        assert r.status_code == 200, r.text
        assert r.json()["target_status"] == "unverified"
        assert r.json()["operation_status"] == "failed"


# ---------------------------------------------------------------------------
# H2 — fence CAS 패자의 target write 잔존 차단(단일 tx)
# ---------------------------------------------------------------------------


def test_h2_fence_cas_loser_leaves_no_target_write(env, monkeypatch) -> None:
    """finish_command CAS 실패 시 target/grant/operation 변경이 전부
    롤백된다 — 검증~커밋 사이 fence가 바뀐 패자의 쓰기가 남지 않는다."""
    store, app, settings = env
    w = _make_world(store, n_machines=1)
    with TestClient(app) as c:
        world = _to_applying(c, store, settings, w, key="h2")
        op_id = world["operation_id"]
        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        _bind_targets(store, w, op_id)
        claim = _claim(c, w, 0)
        grant = _grant(c, w, 0, op, claim)
        cmd_id = w["targets_by_machine"][0]["command_id"]
        target_id = w["targets_by_machine"][0]["target"]["id"]

        # target 갱신 도중 같은 tx 안에서 fence를 증가시켜 CAS를 진다 —
        # 경합 상대의 commit을 결정적으로 재현한다.
        orig_update = store.update_operation_target_status

        def _bump_fence(*args, **kwargs):
            store._conn.execute(
                "UPDATE commands SET fencing_token=fencing_token+1 WHERE id=?",
                (cmd_id,),
            )
            return orig_update(*args, **kwargs)

        monkeypatch.setattr(
            store, "update_operation_target_status", _bump_fence
        )
        body = _results_body(claim, verified=True, after_hash="cfg-after")
        body["steps"][0]["grant_id"] = grant["grant_id"]
        r = _results(c, w, 0, claim, body, "h2-res")
        assert r.status_code == 409, r.text
        assert r.json()["error"]["code"] == "stale_fence"
        # 롤백 — target은 미보고, command는 running(변경된 fence),
        # grant는 issued 유지.
        target = store.get_operation_target(target_id)
        assert target is not None and target["status"] == "pending"
        cmd = store.get_command(cmd_id)
        assert cmd is not None and cmd["status"] == "running"
        grows = store.list_for_command(w["org_id"], cmd_id)
        assert len(grows) == 1 and grows[0]["state"] == "issued"


# ---------------------------------------------------------------------------
# H3 — authorize-write check-then-act 원자화
# ---------------------------------------------------------------------------


def _wg_world(store: Store, settings: Settings, *, action: str = "install") -> dict:
    """test_writegrants._world와 같은 최소 월드 — 서비스 단위 호출용."""
    org = store.create_organization("OrgFix")
    org_id = str(org["id"])
    machine = store.create_machine(org_id, "mac-1")
    machine_id = str(machine["id"])
    snap = store.create_inventory_snapshot(
        organization_id=org_id, machine_id=machine_id, configuration_hash="cfg-1"
    )
    source = store.create_source(organization_id=org_id, source_url="https://e.com")
    asset = store.create_asset(
        organization_id=org_id, source_id=str(source["id"]), name="t", asset_type="plugin"
    )
    version = store.create_asset_version(
        asset_id=str(asset["id"]), source_ref="v1", content_hash="ch-1"
    )
    op = store.create_change_operation(
        organization_id=org_id,
        action=action,
        asset_version_id=str(version["id"]),
        plan_hash="ph-" + "b" * 60,
        created_by="user-1",
    )
    targets = store.create_operation_targets(
        str(op["id"]),
        [
            {
                "machine_id": machine_id,
                "expected_snapshot_id": str(snap["id"]),
                "expected_configuration_hash": "cfg-1",
                "status": "pending",
            }
        ],
    )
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
    conn = store.create_connector(org_id, machine_id, "hash-" + "c" * 40)
    command = store.create_command(
        organization_id=org_id,
        operation_target_id=str(targets[0]["id"]),
        connector_id=str(conn["id"]),
        action=action,
        payload_hash="ph",
        recovery_epoch=1,
    )
    claimed = store.claim_command(
        str(command["id"]),
        organization_id=org_id,
        connector_id=str(conn["id"]),
        owner="connector:test",
        lease_seconds=120,
    )
    assert claimed is not None
    return {
        "org_id": org_id,
        "operation": op,
        "target": targets[0],
        "connector": conn,
        "command": claimed,
        "command_id": str(command["id"]),
    }


def _wg_body(w: dict, **overrides) -> dict:
    body = {
        "fencing_token": int(w["command"]["fencing_token"]),
        "plan_hash": str(w["operation"]["plan_hash"]),
        "purpose": "apply",
        "step_key": "install",
        "expected_configuration_hash": "cfg-1",
        "recovery_epoch": 1,
    }
    body.update(overrides)
    return body


def test_h3_authorize_write_rechecks_inside_tx(env, monkeypatch) -> None:
    """외부 검증 통과 후 INSERT 전 command가 cancelled로 바뀌면 grant는
    발급되지 않는다 — check-then-act 경합의 고아 grant 차단."""
    store, _app, settings = env
    w = _wg_world(store, settings)
    orig_get = store.get_command
    calls = {"n": 0}

    def _cancel_on_second_read(command_id: str):
        row = orig_get(command_id)
        calls["n"] += 1
        # 첫 호출은 _resolve_command_context, 두 번째는 tx 내 재검증.
        if calls["n"] >= 2 and row is not None:
            return {**row, "status": "cancelled"}
        return row

    monkeypatch.setattr(store, "get_command", _cancel_on_second_read)
    with pytest.raises(WriteGrantError) as ei:
        authorize_write(
            store,
            settings,
            command_id=w["command_id"],
            organization_id=w["org_id"],
            caller_connector_id=str(w["connector"]["id"]),
            body=_wg_body(w),
        )
    assert ei.value.reason == "stale_fence"
    assert store.list_for_command(w["org_id"], w["command_id"]) == []


def test_h3_authorize_write_rejects_revoked_connector_in_tx(
    env, monkeypatch
) -> None:
    """tx 내 재검증에서 connector 철회도 잡는다."""
    store, _app, settings = env
    w = _wg_world(store, settings)
    orig_get = store.get_connector
    calls = {"n": 0}

    def _revoke_on_second_read(connector_id: str):
        row = orig_get(connector_id)
        calls["n"] += 1
        if calls["n"] >= 2 and row is not None:
            return {**row, "revoked_at": "2026-01-01T00:00:00+00:00"}
        return row

    monkeypatch.setattr(store, "get_connector", _revoke_on_second_read)
    with pytest.raises(WriteGrantError) as ei:
        authorize_write(
            store,
            settings,
            command_id=w["command_id"],
            organization_id=w["org_id"],
            caller_connector_id=str(w["connector"]["id"]),
            body=_wg_body(w),
        )
    assert ei.value.reason == "connector_revoked"
    assert store.list_for_command(w["org_id"], w["command_id"]) == []


# ---------------------------------------------------------------------------
# H4+H5 — rollback execute 재사용·재prepare
# ---------------------------------------------------------------------------


def _to_rollback_pending(c, store, settings, key: str) -> tuple[dict, str, dict]:
    """partial world → prepare → rollback 승인 → (w, op_id, approval)."""
    w, op_id = _partial_world(c, store, settings, key)
    r = _prepare_rollback(c, op_id, f"{key}-prep")
    assert r.status_code == 202, r.text
    prep = r.json()
    assert prep["status"] == "rollback_pending"
    approval = prep["approval"]
    _approve_rollback(c, approval, key)
    return w, op_id, {**approval, "_plan_hash": prep["rollback_plan_hash"]}


def test_h4_rollback_execute_reuses_command_across_connector(
    env,
) -> None:
    """execute → 다른 connector enroll → 같은 승인으로 재execute해도
    restore target당 command는 1개만 유지된다(중복 복원 쓰기 차단)."""
    store, app, settings = env
    with TestClient(app) as c:
        w, op_id, approval = _to_rollback_pending(c, store, settings, "h4")
        plan_hash = approval["_plan_hash"]
        r = _execute_rollback(c, op_id, approval, plan_hash, "h4-exec")
        assert r.status_code == 202, r.text
        first_ids = _rollback_command_ids(store, op_id)
        assert len(first_ids) == 2
        first_cmds = {
            cid: cmd
            for cid in first_ids
            if (cmd := store.get_command(cid)) is not None
        }

        # 첫 복원 command의 머신에 새 connector를 enroll — 최신 생성
        # 커넥터가 _active_connector_for_machine에 선택되게 만든다.
        first_connector_id = str(first_cmds[first_ids[0]]["connector_id"])
        conn_row = store.get_connector(first_connector_id)
        machine_id = str(conn_row["machine_id"])
        plain2, _p2, hash2 = new_api_key()
        conn2 = store.create_connector(w["org_id"], machine_id, hash2)
        with store.tx() as tx:
            tx.execute(
                "UPDATE connectors SET created_at=? WHERE id=?",
                ("2999-01-01T00:00:00+00:00", str(conn2["id"])),
            )

        # 같은 승인·plan으로 재execute — 기존 command를 재사용해야 한다.
        r2 = _execute_rollback(c, op_id, approval, plan_hash, "h4-exec2")
        assert r2.status_code == 202, r2.text
        second_ids = _rollback_command_ids(store, op_id)
        assert sorted(second_ids) == sorted(first_ids)
        # 재사용된 command의 connector도 바뀌지 않는다 — conn2로 새
        # command가 생기지 않았다.
        for cid in second_ids:
            cmd = store.get_command(cid)
            assert cmd is not None
            assert str(cmd["connector_id"]) != str(conn2["id"])


def test_h5_reprepare_after_execute_then_full_rollback(env) -> None:
    """execute로 복원 target이 생긴 뒤 재prepare해도 plan_hash_mismatch가
    나지 않고, 재execute→결과 제출로 rolled_back까지 수렴한다."""
    store, app, settings = env
    with TestClient(app) as c:
        w, op_id, approval = _to_rollback_pending(c, store, settings, "h5")
        plan_hash = approval["_plan_hash"]
        r = _execute_rollback(c, op_id, approval, plan_hash, "h5-exec")
        assert r.status_code == 202, r.text
        assert len(_rollback_command_ids(store, op_id)) == 2

        # 재prepare — 복원 target 행이 계획에서 제외돼야 202다.
        r2 = _prepare_rollback(c, op_id, "h5-prep2")
        assert r2.status_code == 202, r2.text
        prep2 = r2.json()
        approval2 = prep2["approval"]
        _approve_rollback(c, approval2, "h5")

        # 재execute — command 재사용, 새 command 없음.
        r3 = _execute_rollback(
            c, op_id, approval2, prep2["rollback_plan_hash"], "h5-exec2"
        )
        assert r3.status_code == 202, r3.text
        assert len(_rollback_command_ids(store, op_id)) == 2

        # 복원 command 처리 — claim → grant(rollback) → verified results.
        for cmd_id in _rollback_command_ids(store, op_id):
            cmd = store.get_command(cmd_id)
            connector_id = str(cmd["connector_id"])
            plain = next(
                p
                for cid, p in zip(
                    w["connector_ids"], w["connector_plains"], strict=True
                )
                if cid == connector_id
            )
            claim = c.post(
                f"/api/v1/commands/{cmd_id}/claim",
                json={},
                headers={"Authorization": f"Bearer {plain}"},
            )
            assert claim.status_code == 200, claim.text
            claim = claim.json()
            grant = c.post(
                f"/api/v1/commands/{cmd_id}/authorize-write",
                json={
                    "fencing_token": claim["fencing_token"],
                    "plan_hash": prep2["rollback_plan_hash"],
                    "purpose": "rollback",
                    "step_key": "restore",
                    "expected_configuration_hash": "cfg-snap",
                    "recovery_epoch": 1,
                },
                headers={"Authorization": f"Bearer {plain}"},
            )
            assert grant.status_code == 200, grant.text
            token = claim["fencing_token"]
            body = {
                "fencing_token": token,
                "steps": [
                    {
                        "step_key": "restore",
                        "status": "succeeded",
                        "grant_id": grant.json()["grant_id"],
                        "detail": "restored",
                    }
                ],
                "before": {
                    "configuration_hash": "cfg-after-1",
                    "ref": f"backup:rb-{token}",
                },
                "after": {
                    "configuration_hash": "cfg-restored",
                    "ref": f"backup:ra-{token}",
                },
                "requery": {
                    "configuration_hash": "cfg-restored",
                    "evidence_ref": "evidence:restore",
                    "verified": True,
                },
                "result_refs": [f"backup:ra-{token}"],
            }
            rr = c.post(
                f"/api/v1/commands/{cmd_id}/results",
                json=body,
                headers={
                    "Authorization": f"Bearer {plain}",
                    "Idempotency-Key": f"h5-res-{cmd_id}",
                },
            )
            assert rr.status_code == 200, rr.text

        d = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        assert d["status"] == "rolled_back", d["status"]


def test_m2_prepare_operation_error_maps_to_recovery_error(
    env, monkeypatch
) -> None:
    """prepare tx 안의 OperationError(version_conflict 등)가
    RecoveryError로 변환돼 500이 아니라 409가 된다."""
    store, _app, settings = env
    org = store.create_organization("OrgPrep")
    org_id = str(org["id"])
    machine = store.create_machine(org_id, "mac-1")
    snap = store.create_inventory_snapshot(
        organization_id=org_id, machine_id=str(machine["id"]),
        configuration_hash="cfg-1",
    )
    source = store.create_source(organization_id=org_id, source_url="https://e.com")
    asset = store.create_asset(
        organization_id=org_id, source_id=str(source["id"]), name="t",
        asset_type="plugin",
    )
    version = store.create_asset_version(
        asset_id=str(asset["id"]), source_ref="v1", content_hash="ch-1"
    )
    op = store.create_change_operation(
        organization_id=org_id,
        action="install",
        asset_version_id=str(version["id"]),
        plan_hash="ph-x",
        created_by="u",
    )
    store.create_operation_targets(
        str(op["id"]),
        [
            {
                "machine_id": str(machine["id"]),
                "expected_snapshot_id": str(snap["id"]),
                "expected_configuration_hash": "cfg-1",
                "status": "pending",
            }
        ],
    )
    for to in ("scanning", "awaiting_approval", "applying", "verifying", "failed"):
        op = transition_operation(store, op, to)

    def _boom(*args, **kwargs):
        raise OperationError("version_conflict", "concurrent modification")

    monkeypatch.setattr(recovery_svc, "transition_operation", _boom)
    with pytest.raises(RecoveryError) as ei:
        prepare_rollback(
            store, settings, organization_id=org_id, operation_id=str(op["id"])
        )
    assert ei.value.reason == "version_conflict"


# ---------------------------------------------------------------------------
# H6 — commands 폴링 SQL pushdown(1000건 창 기아 해소)
# ---------------------------------------------------------------------------


def test_h6_command_polling_beyond_1000_rows(env) -> None:
    """queued command가 1000건을 넘어도 커서 페이지네이션으로 도달한다 —
    status·cursor가 SQL로 밀려 종료 행 누적에 굶지 않는다."""
    store, app, settings = env
    w = _make_world(store, n_machines=1)
    org_id = w["org_id"]
    connector_id = w["connector_ids"][0]
    machine_id = w["machine_ids"][0]
    op = store.create_change_operation(
        organization_id=org_id,
        action="install",
        asset_version_id=w["version_id"],
        plan_hash="ph-poll",
        created_by="u",
    )
    specs = [
        {
            "machine_id": machine_id,
            "expected_snapshot_id": w["snapshot_ids"][0],
            "expected_configuration_hash": "cfg-snap",
            "status": "pending",
        }
        for _ in range(1001)
    ]
    targets = store.create_operation_targets(str(op["id"]), specs)
    last_cmd_id = ""
    for t in targets:
        cmd = store.create_command(
            organization_id=org_id,
            operation_target_id=str(t["id"]),
            connector_id=connector_id,
            action="install",
            payload_hash="ph-poll",
            recovery_epoch=1,
            status="queued",
        )
        last_cmd_id = str(cmd["id"])
    # 종료 행도 섞어 넣는다 — 활성 필터가 SQL에서 걸러야 한다.
    with store.tx() as tx:
        tx.execute(
            "UPDATE commands SET status='completed' WHERE operation_target_id=?",
            (str(targets[0]["id"]),),
        )

    with TestClient(app) as c:
        headers = {"Authorization": f"Bearer {w['connector_plains'][0]}"}
        seen: list[str] = []
        cursor = ""
        for _ in range(10):
            url = f"/api/v1/connectors/{connector_id}/commands?limit=200"
            if cursor:
                url += f"&cursor={cursor}"
            r = c.get(url, headers=headers)
            assert r.status_code == 200, r.text
            data = r.json()
            seen.extend(str(i["id"]) for i in data["items"])
            cursor = data.get("next_cursor") or ""
            if not cursor:
                break
        assert last_cmd_id in seen
        assert len(seen) == 1001 - 1  # 첫 target의 command는 completed 처리


# ---------------------------------------------------------------------------
# M-로직 — writegrants/recovery 세부 수정
# ---------------------------------------------------------------------------


def test_mlogic1_reissue_returns_current_fencing_token(env) -> None:
    """재발급 시 fencing_token 컬럼도 갱신돼 응답이 최신 fence를 반환한다."""
    store, _app, settings = env
    w = _wg_world(store, settings)
    res1 = authorize_write(
        store,
        settings,
        command_id=w["command_id"],
        organization_id=w["org_id"],
        caller_connector_id=str(w["connector"]["id"]),
        body=_wg_body(w),
    )
    fence1 = int(w["command"]["fencing_token"])
    assert res1["fencing_token"] == fence1
    # 재claim으로 fence가 올랐다고 가정 — lease를 미래로 유지한 채 fence만 증가.
    with store.tx() as tx:
        tx.execute(
            "UPDATE commands SET fencing_token=? WHERE id=?",
            (fence1 + 4, w["command_id"]),
        )
    res2 = authorize_write(
        store,
        settings,
        command_id=w["command_id"],
        organization_id=w["org_id"],
        caller_connector_id=str(w["connector"]["id"]),
        body=_wg_body(w, fencing_token=fence1 + 4),
    )
    assert res2["reissued"] is True
    assert res2["grant_id"] == res1["grant_id"]
    assert res2["fencing_token"] == fence1 + 4
    row = store.get_write_authorization(res1["grant_id"])
    assert row is not None and int(row["fencing_token"]) == fence1 + 4


def test_mlogic5_expired_grant_reissue_replaces_row(env) -> None:
    """만료 grant의 delete+insert 재발급 — 새 행 id·새 TTL, 구 id는 무효."""
    store, _app, settings = env
    w = _wg_world(store, settings)
    res1 = authorize_write(
        store,
        settings,
        command_id=w["command_id"],
        organization_id=w["org_id"],
        caller_connector_id=str(w["connector"]["id"]),
        body=_wg_body(w),
    )
    with store.tx() as tx:
        tx.execute(
            "UPDATE command_write_authorizations SET expires_at=? WHERE id=?",
            ("2000-01-01T00:00:00+00:00", res1["grant_id"]),
        )
    res2 = authorize_write(
        store,
        settings,
        command_id=w["command_id"],
        organization_id=w["org_id"],
        caller_connector_id=str(w["connector"]["id"]),
        body=_wg_body(w),
    )
    assert res2["reissued"] is True
    assert res2["grant_id"] != res1["grant_id"]
    assert store.get_write_authorization(res1["grant_id"]) is None
    row = store.get_write_authorization(res2["grant_id"])
    assert row is not None and row["state"] == "issued"


# ---------------------------------------------------------------------------
# M-로직6/7 — cancel TOCTOU·shared_dependency
# ---------------------------------------------------------------------------


def test_mlogic7_authorize_write_blocked_by_shared_dependency(env) -> None:
    """remove op에 잔존 공유 의존성이 있으면 authorize-write 단계에서
    이미 차단된다 — 물리 쓰기 전 grant 발급 불가."""
    store, app, settings = env
    w = _make_world(store, n_machines=1)
    with TestClient(app) as c:
        world = _to_awaiting_action(c, store, settings, w, "m7a", "remove")
        op_id = world["operation_id"]
        approval = _approve(c, op_id, "m7a")
        ap = _post(
            c,
            f"/api/v1/operations/{op_id}/apply",
            {
                "expected_version": approval["expected_version"],
                "approval_id": approval["id"],
            },
            "m7a-apply",
        )
        assert ap.status_code == 202, ap.text
        _bind_targets(store, w, op_id)
        # apply 이후 외부 머신에 같은 자산 버전 설치 — 공유 의존성 잔존.
        machine3 = store.create_machine(w["org_id"], "mac-9")
        snap3 = store.create_inventory_snapshot(
            organization_id=w["org_id"],
            machine_id=str(machine3["id"]),
            configuration_hash="cfg-9",
        )
        store.create_installed_assets(
            str(snap3["id"]),
            [{"asset_version_id": w["version_id"], "native_id": "tool-1"}],
        )
        claim = _claim(c, w, 0)
        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        target = w["targets_by_machine"][0]["target"]
        cmd_id = w["targets_by_machine"][0]["command_id"]
        r = c.post(
            f"/api/v1/commands/{cmd_id}/authorize-write",
            json={
                "fencing_token": claim["fencing_token"],
                "plan_hash": op["plan_hash"],
                "purpose": "apply",
                "step_key": "remove",
                "expected_configuration_hash": str(
                    target["expected_configuration_hash"]
                ),
                "recovery_epoch": 1,
            },
            headers={
                "Authorization": f"Bearer {w['connector_plains'][0]}"
            },
        )
        assert r.status_code == 409, r.text
        assert r.json()["error"]["code"] == "shared_dependency"
        assert store.list_for_command(w["org_id"], cmd_id) == []


def test_mlogic7_results_shared_dependency_converges(env) -> None:
    """results의 공유 의존성 차단은 409를 반환하되 command=failed·
    target=unverified로 분류해 operation이 wedge되지 않는다."""
    store, app, settings = env
    w = _make_world(store, n_machines=1)
    with TestClient(app) as c:
        world = _to_awaiting_action(c, store, settings, w, "m7b", "remove")
        op_id = world["operation_id"]
        approval = _approve(c, op_id, "m7b")
        # dispatch 시점에는 잔존 의존성이 없어 apply가 성공한다.
        ap = _post(
            c,
            f"/api/v1/operations/{op_id}/apply",
            {
                "expected_version": approval["expected_version"],
                "approval_id": approval["id"],
            },
            "m7b-apply",
        )
        assert ap.status_code == 202, ap.text
        _bind_targets(store, w, op_id)
        # apply 이후 잔존 의존성 발생(인벤토리 스냅샷 기준).
        machine3 = store.create_machine(w["org_id"], "mac-9")
        snap3 = store.create_inventory_snapshot(
            organization_id=w["org_id"],
            machine_id=str(machine3["id"]),
            configuration_hash="cfg-9",
        )
        store.create_installed_assets(
            str(snap3["id"]),
            [{"asset_version_id": w["version_id"], "native_id": "tool-1"}],
        )
        claim = _claim(c, w, 0)
        body = _results_body(claim, verified=True, after_hash="cfg-after")
        r = _results(c, w, 0, claim, body, "m7b-res")
        assert r.status_code == 409, r.text
        assert r.json()["error"]["code"] == "shared_dependency"
        # wedge 없음 — command failed·target unverified·operation failed.
        cmd_id = w["targets_by_machine"][0]["command_id"]
        cmd = store.get_command(cmd_id)
        assert cmd is not None and cmd["status"] == "failed"
        target = store.get_operation_target(
            w["targets_by_machine"][0]["target"]["id"]
        )
        assert target is not None and target["status"] == "unverified"
        d = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        assert d["status"] == "failed", d["status"]
        # 동일 본문 재제출은 replay로 수렴(409 반복 아님).
        r2 = _results(c, w, 0, claim, body, "m7b-res2")
        assert r2.status_code == 200, r2.text
        assert r2.json()["replayed"] is True


def test_dispatch_shared_dependency_blocks_apply(env) -> None:
    """apply dispatch 단계에서도 잔존 공유 의존성을 차단한다 —
    승인·명령 발행 전."""
    store, app, settings = env
    w = _make_world(store, n_machines=1)
    # apply 전에 이미 잔존 의존성 존재.
    machine3 = store.create_machine(w["org_id"], "mac-9")
    snap3 = store.create_inventory_snapshot(
        organization_id=w["org_id"],
        machine_id=str(machine3["id"]),
        configuration_hash="cfg-9",
    )
    store.create_installed_assets(
        str(snap3["id"]),
        [{"asset_version_id": w["version_id"], "native_id": "tool-1"}],
    )
    with TestClient(app) as c:
        world = _to_awaiting_action(c, store, settings, w, "m7c", "remove")
        op_id = world["operation_id"]
        approval = _approve(c, op_id, "m7c")
        ap = _post(
            c,
            f"/api/v1/operations/{op_id}/apply",
            {
                "expected_version": approval["expected_version"],
                "approval_id": approval["id"],
            },
            "m7c-apply",
        )
        assert ap.status_code == 409, ap.text
        assert ap.json()["error"]["code"] == "shared_dependency"


# ---------------------------------------------------------------------------
# 계약 — epoch 코드·검증·감사·비밀 필드
# ---------------------------------------------------------------------------


def test_contract_epoch_mismatch_code_unified(env) -> None:
    """claim·authorize-write·results의 epoch 불일치는 모두
    recovery_epoch_mismatch로 통일된다."""
    store, app, settings = env
    w = _make_world(store, n_machines=1)
    with TestClient(app) as c:
        world = _to_applying(c, store, settings, w, key="ep")
        op_id = world["operation_id"]
        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        _bind_targets(store, w, op_id)
        cmd_id = w["targets_by_machine"][0]["command_id"]
        with store.tx() as tx:
            tx.execute(
                "UPDATE commands SET recovery_epoch=99 WHERE id=?", (cmd_id,)
            )
        # claim
        r1 = c.post(
            f"/api/v1/commands/{cmd_id}/claim",
            json={},
            headers={"Authorization": f"Bearer {w['connector_plains'][0]}"},
        )
        assert r1.status_code == 409
        assert r1.json()["error"]["code"] == "recovery_epoch_mismatch"
        # results — epoch가 fence보다 먼저 평가된다.
        r2 = c.post(
            f"/api/v1/commands/{cmd_id}/results",
            json={"fencing_token": 1, "steps": []},
            headers={
                "Authorization": f"Bearer {w['connector_plains'][0]}",
                "Idempotency-Key": "ep-res",
            },
        )
        assert r2.status_code == 409
        assert r2.json()["error"]["code"] == "recovery_epoch_mismatch"
        # epoch를 되돌리고 claim → authorize-write도 같은 코드.
        with store.tx() as tx:
            tx.execute(
                "UPDATE commands SET recovery_epoch=1 WHERE id=?", (cmd_id,)
            )
        claim = _claim(c, w, 0)
        with store.tx() as tx:
            tx.execute(
                "UPDATE commands SET recovery_epoch=99 WHERE id=?", (cmd_id,)
            )
        target = w["targets_by_machine"][0]["target"]
        r3 = c.post(
            f"/api/v1/commands/{cmd_id}/authorize-write",
            json={
                "fencing_token": claim["fencing_token"],
                "plan_hash": op["plan_hash"],
                "purpose": "apply",
                "step_key": "install",
                "expected_configuration_hash": str(
                    target["expected_configuration_hash"]
                ),
                "recovery_epoch": 1,
            },
            headers={"Authorization": f"Bearer {w['connector_plains'][0]}"},
        )
        assert r3.status_code == 409
        assert r3.json()["error"]["code"] == "recovery_epoch_mismatch"


def test_contract_authorize_write_input_validation(env) -> None:
    """purpose enum·expected_configuration_hash 필수 — 422 validation_failed."""
    store, app, settings = env
    w = _make_world(store, n_machines=1)
    with TestClient(app) as c:
        world = _to_applying(c, store, settings, w, key="cv")
        op_id = world["operation_id"]
        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        _bind_targets(store, w, op_id)
        claim = _claim(c, w, 0)
        target = w["targets_by_machine"][0]["target"]
        cmd_id = w["targets_by_machine"][0]["command_id"]
        headers = {"Authorization": f"Bearer {w['connector_plains'][0]}"}
        base = {
            "fencing_token": claim["fencing_token"],
            "plan_hash": op["plan_hash"],
            "purpose": "apply",
            "step_key": "install",
            "expected_configuration_hash": str(
                target["expected_configuration_hash"]
            ),
            "recovery_epoch": 1,
        }
        for override in (
            {"purpose": "bogus"},
            {"expected_configuration_hash": ""},
        ):
            r = c.post(
                f"/api/v1/commands/{cmd_id}/authorize-write",
                json={**base, **override},
                headers=headers,
            )
            assert r.status_code == 422, (override, r.text)
            assert r.json()["error"]["code"] == "validation_failed"


def test_contract_results_audit_has_grant_ids_and_performed_at(env) -> None:
    """command_results_recorded 감사 details에 grant_ids·performed_at."""
    store, app, settings = env
    w = _make_world(store, n_machines=1)
    with TestClient(app) as c:
        world = _to_applying(c, store, settings, w, key="au")
        op_id = world["operation_id"]
        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        _bind_targets(store, w, op_id)
        claim = _claim(c, w, 0)
        grant = _grant(c, w, 0, op, claim)
        body = _results_body(claim, verified=True, after_hash="cfg-after")
        body["steps"][0]["grant_id"] = grant["grant_id"]
        r = _results(c, w, 0, claim, body, "au-res")
        assert r.status_code == 200, r.text
        row = store._conn.execute(
            "SELECT redacted_details FROM audit_logs"
            " WHERE action='command_results_recorded'"
            " ORDER BY recorded_at DESC LIMIT 1"
        ).fetchone()
        assert row is not None
        details = json.loads(str(row["redacted_details"] or "{}"))
        assert details.get("grant_ids") == [grant["grant_id"]]
        assert details.get("performed_at")


def test_security_results_rejects_secret_fields(env) -> None:
    """제출 필드의 write_grant 평문·해시·시크릿 패턴은 422로 거부 —
    ledger에 비밀이 영구 저장되지 않는다."""
    store, app, settings = env
    w = _make_world(store, n_machines=1)
    with TestClient(app) as c:
        world = _to_applying(c, store, settings, w, key="sec")
        op_id = world["operation_id"]
        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        _bind_targets(store, w, op_id)
        claim = _claim(c, w, 0)
        grant = _grant(c, w, 0, op, claim)
        grant_sha = hashlib.sha256(
            grant["write_grant"].encode()
        ).hexdigest()

        def _body_with(**step_over):
            body = _results_body(claim, verified=True, after_hash="cfg-after")
            body["steps"][0]["grant_id"] = grant["grant_id"]
            body["steps"][0].update(step_over)
            return body

        # ① write_grant 평문을 detail에 재사용.
        r1 = _results(
            c, w, 0, claim,
            _body_with(detail=grant["write_grant"]),
            "sec-res1",
        )
        assert r1.status_code == 422, r1.text
        # ② grant SHA-256 해시를 result_refs에 재게재.
        body2 = _body_with()
        body2["result_refs"] = [grant_sha]
        r2 = _results(c, w, 0, claim, body2, "sec-res2")
        assert r2.status_code == 422, r2.text
        # ③ 일반 시크릿 패턴.
        r3 = _results(
            c, w, 0, claim,
            _body_with(detail="api_key=abcdef1234567890"),
            "sec-res3",
        )
        assert r3.status_code == 422, r3.text
        # ④ 정상 제출은 여전히 통과 — 오탐 없음.
        r4 = _results(c, w, 0, claim, _body_with(), "sec-res4")
        assert r4.status_code == 200, r4.text
        assert r4.json()["status"] == "completed"
