"""spec 003 US2 단위 테스트 — UT-022 적용 중 취소, UT-023 복구 승인 경계.

- UT-022: applying/verifying cancel은 쓰기 증거로 분류한다 — grant 미발급·
  결과 미기록·완료 command 없음이 증명될 때만 cancelled, 하나라도 있으면
  partial/failed/rollback_pending이며 cancelled로 은폐하지 않는다.
- UT-023: rollback prepare는 purpose=rollback pending 승인을 rollback_plan_hash에
  결합하고, execute는 승인·plan_hash·expected_version·artifact 무결성을
  모두 검증한다. apply 승인은 rollback에 재사용할 수 없고(purpose 분리),
  authorize-write도 purpose=rollback 명령에 apply 승인을 인정하지 않는다.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from agentcenter.config import Settings
from agentcenter.services.operations import (
    OperationError,
    cancel_operation,
    transition_operation,
)
from agentcenter.services.recovery import (
    RecoveryError,
    execute_rollback,
    prepare_rollback,
)
from agentcenter.services.writegrants import WriteGrantError, authorize_write
from agentcenter.store.db import Store


def _future_iso(hours: int = 24) -> str:
    return (datetime.now(UTC) + timedelta(hours=hours)).isoformat()


@pytest.fixture()
def env(tmp_path):
    store = Store(tmp_path / "agentcenter.db")
    settings = Settings(
        mode="debug",
        db_path=tmp_path / "agentcenter.db",
        artifact_root=tmp_path / "artifacts",
        recovery_epoch=1,
        approval_ttl_hours=24,
        write_grant_ttl_seconds=300,
        command_lease_seconds=120,
    )
    yield store, settings
    store.close()


def _make_world(store: Store, *, target_count: int = 2) -> dict:
    """org + 머신/스냅샷 + 자산 버전 + planned operation + targets."""
    org = store.create_organization("OrgRb")
    org_id = str(org["id"])
    source = store.create_source(organization_id=org_id, source_url="https://example.com")
    asset = store.create_asset(
        organization_id=org_id, source_id=str(source["id"]), name="tool", asset_type="skill"
    )
    version = store.create_asset_version(
        asset_id=str(asset["id"]), source_ref="v1", content_hash="ch-1"
    )
    targets_in = []
    machine_ids = []
    for i in range(target_count):
        machine = store.create_machine(org_id, f"mac-{i + 1}")
        machine_id = str(machine["id"])
        machine_ids.append(machine_id)
        store.create_connector(
            org_id, machine_id, credential_hash=f"cred-{machine_id}", recovery_epoch="1"
        )
        snap = store.create_inventory_snapshot(
            organization_id=org_id,
            machine_id=machine_id,
            configuration_hash=f"cfg-{i + 1}",
        )
        targets_in.append(
            {
                "machine_id": machine_id,
                "expected_snapshot_id": str(snap["id"]),
                "expected_configuration_hash": f"cfg-{i + 1}",
                "status": "pending",
            }
        )
    store.upsert_capability_record(
        organization_id=org_id,
        client_family="",
        action="install",
        support_level="verified_auto",
        evidence_ref="ut023-evidence",
        verified=True,
    )
    op = store.create_change_operation(
        organization_id=org_id,
        action="install",
        asset_version_id=str(version["id"]),
        plan_hash="ph-" + "a" * 60,
        created_by="user-1",
    )
    targets = store.create_operation_targets(str(op["id"]), targets_in)
    return {
        "org_id": org_id,
        "operation": op,
        "targets": targets,
        "machine_ids": machine_ids,
        "version_id": str(version["id"]),
    }


def _to_applying(store: Store, w: dict) -> dict:
    op = w["operation"]
    for to in ("scanning", "awaiting_approval", "applying"):
        op = transition_operation(store, op, to)
    return op


def _add_apply_approval(store: Store, w: dict, op: dict) -> dict:
    approval = store.create_approval(
        organization_id=w["org_id"],
        operation_id=str(op["id"]),
        purpose="apply",
        plan_hash=str(op["plan_hash"]),
        expected_version=int(op["version"]),
        requested_by="user-1",
        expires_at=_future_iso(),
    )
    store.update_approval_decision(
        str(approval["id"]), decision="approved", decided_by="approver-1"
    )
    return approval


def _add_commands(store: Store, w: dict, op: dict, connector_id: str = "conn-1") -> list[dict]:
    cmds = []
    for t in w["targets"]:
        cmds.append(
            store.create_command(
                organization_id=w["org_id"],
                operation_target_id=str(t["id"]),
                connector_id=connector_id,
                action="install",
                payload_hash=str(op["plan_hash"]),
                recovery_epoch=1,
            )
        )
    return cmds


def _report_target(
    store: Store,
    target: dict,
    status: str,
    *,
    before_ref: str = "ref:before",
) -> None:
    store.update_operation_target_status(
        str(target["id"]),
        status=status,
        before_ref=before_ref,
        after_ref="ref:after",
        result={"phase": "apply", "verified": status == "succeeded"},
    )


# ---------------------------------------------------------------------------
# UT-022 — 적용 중 취소 분류
# ---------------------------------------------------------------------------


def test_ut022_cancel_applying_zero_writes_is_cancelled(env) -> None:
    """grant 미발급·결과 미기록·완료 command 없음 — 쓰기 0건 증명 → cancelled."""
    store, settings = env
    w = _make_world(store)
    op = _to_applying(store, w)
    cmds = _add_commands(store, w, op)
    result = cancel_operation(
        store, organization_id=w["org_id"], operation_id=str(op["id"]), actor_id="op-1"
    )
    assert result["classification"] == "cancelled"
    assert result["operation"]["status"] == "cancelled"
    # queued command 전부 회수 — 재claim 불가.
    for cmd in cmds:
        fresh = store.get_command(str(cmd["id"]))
        assert fresh is not None and fresh["status"] == "cancelled"
    # 종료 상태는 되돌릴 수 없다.
    with pytest.raises(OperationError) as ei:
        transition_operation(store, result["operation"], "applying")
    assert ei.value.reason == "invalid_state"


def test_ut022_cancel_applying_with_grant_is_not_cancelled(env) -> None:
    """write grant가 발급됐으면 쓰기 가능성이 있다 — cancelled 금지,
    결과 미기록이면 rollback_pending으로 분류한다."""
    store, settings = env
    w = _make_world(store)
    op = _to_applying(store, w)
    cmds = _add_commands(store, w, op)
    # 첫 command를 claim하고 grant를 발급 — 아직 결과는 없다.
    claimed = store.claim_command(str(cmds[0]["id"]), owner="conn-1")
    assert claimed is not None
    store.create_write_authorization(
        organization_id=w["org_id"],
        command_id=str(cmds[0]["id"]),
        step_key="install",
        purpose="apply",
        plan_hash=str(op["plan_hash"]),
        configuration_hash="cfg-1",
        fencing_token=int(claimed["fencing_token"]),
        recovery_epoch=1,
        expires_at=_future_iso(hours=1),
        state="issued",
    )
    result = cancel_operation(
        store, organization_id=w["org_id"], operation_id=str(op["id"]), actor_id="op-1"
    )
    assert result["classification"] == "rollback_pending"
    assert result["operation"]["status"] == "rollback_pending"
    # running command는 fence CAS로 회수되고 grant는 revoked.
    fresh_cmd = store.get_command(str(cmds[0]["id"]))
    assert fresh_cmd is not None and fresh_cmd["status"] == "cancelled"
    grants = store.list_for_command(w["org_id"], str(cmds[0]["id"]))
    assert grants and all(g["state"] == "revoked" for g in grants)


def test_ut022_cancel_applying_partial_evidence(env) -> None:
    """한 대상 성공·다른 대상 미실행 → partial. cancelled가 아니다."""
    store, settings = env
    w = _make_world(store)
    op = _to_applying(store, w)
    _add_commands(store, w, op)
    _report_target(store, w["targets"][0], "succeeded")
    result = cancel_operation(
        store, organization_id=w["org_id"], operation_id=str(op["id"]), actor_id="op-1"
    )
    assert result["classification"] == "partial"
    assert result["operation"]["status"] == "partial"


def test_ut022_cancel_applying_all_failed(env) -> None:
    """전원 보고 + 전원 실패/미검증 → failed."""
    store, settings = env
    w = _make_world(store)
    op = _to_applying(store, w)
    _add_commands(store, w, op)
    _report_target(store, w["targets"][0], "failed", before_ref="ref:b1")
    _report_target(store, w["targets"][1], "unverified", before_ref="ref:b2")
    result = cancel_operation(
        store, organization_id=w["org_id"], operation_id=str(op["id"]), actor_id="op-1"
    )
    assert result["classification"] == "failed"
    assert result["operation"]["status"] == "failed"


def test_ut022_cancel_terminal_status_rejected(env) -> None:
    """completed·partial·rollback_pending 등은 cancel 대상이 아니다."""
    store, settings = env
    w = _make_world(store)
    op = _to_applying(store, w)
    for to in ("verifying", "completed"):
        op = transition_operation(store, op, to)
    with pytest.raises(OperationError) as ei:
        cancel_operation(
            store, organization_id=w["org_id"], operation_id=str(op["id"])
        )
    assert ei.value.reason == "invalid_state"


# ---------------------------------------------------------------------------
# UT-023 — 복구 승인 경계
# ---------------------------------------------------------------------------


def _make_partial(store: Store, w: dict) -> dict:
    """applying + t1 succeeded + t2 failed → partial operation."""
    op = _to_applying(store, w)
    _add_apply_approval(store, w, op)
    _add_commands(store, w, op)
    _report_target(store, w["targets"][0], "succeeded", before_ref="ref:before-1")
    _report_target(store, w["targets"][1], "failed", before_ref="ref:before-2")
    # partial로 수동 전이 — results._finalize_operation은 HTTP 경로가
    # 담당하므로 여기서는 상태 기계 계약만 이용한다.
    return transition_operation(store, op, "partial")


def test_ut023_prepare_creates_rollback_approval_and_no_writes(env) -> None:
    """prepare: rollback_plan_hash 결합 purpose=rollback pending 승인 +
    원 작업 rollback_pending + 외부 쓰기(command) 0회."""
    store, settings = env
    w = _make_world(store)
    op = _make_partial(store, w)
    before_commands = store._conn.execute(
        "SELECT COUNT(*) c FROM commands WHERE organization_id=?", (w["org_id"],)
    ).fetchone()["c"]
    result = prepare_rollback(
        store,
        settings,
        organization_id=w["org_id"],
        operation_id=str(op["id"]),
        requested_by="op-1",
    )
    assert result["operation"]["status"] == "rollback_pending"
    approval = result["approval"]
    assert approval["purpose"] == "rollback"
    assert approval["decision"] == "pending"
    assert approval["plan_hash"] == result["rollback_plan_hash"]
    assert approval["plan_hash"] != str(op["plan_hash"])
    # scope_snapshot에 artifact 결합 + 계획 본문이 들어 있다.
    scope = approval["scope_snapshot"]
    scope = json.loads(scope) if isinstance(scope, str) else scope
    assert scope["artifact_id"] == result["artifact"]["id"]
    assert scope["plan"]["kind"] == "rollback_plan"
    assert len(scope["plan"]["targets"]) == 2
    # 외부 쓰기 0회 — command 수 불변.
    after_commands = store._conn.execute(
        "SELECT COUNT(*) c FROM commands WHERE organization_id=?", (w["org_id"],)
    ).fetchone()["c"]
    assert after_commands == before_commands


def test_ut023_execute_requires_approved_rollback_approval(env) -> None:
    """pending 상태의 rollback 승인은 execute를 통과하지 못한다."""
    store, settings = env
    w = _make_world(store)
    op = _make_partial(store, w)
    prep = prepare_rollback(
        store, settings, organization_id=w["org_id"], operation_id=str(op["id"])
    )
    approval = prep["approval"]
    with pytest.raises(RecoveryError) as ei:
        execute_rollback(
            store,
            settings,
            organization_id=w["org_id"],
            operation_id=str(op["id"]),
            approval_id=str(approval["id"]),
            plan_hash=prep["rollback_plan_hash"],
            expected_version=int(prep["operation"]["version"]),
        )
    assert ei.value.reason == "approval_invalid"


def test_ut023_apply_approval_cannot_be_reused_for_rollback(env) -> None:
    """apply용 approved 승인을 rollback execute의 approval_id로 제시해도
    purpose 분리로 거부된다(UT-023)."""
    store, settings = env
    w = _make_world(store)
    op = _make_partial(store, w)
    apply_approval = _add_apply_approval(store, w, op)  # 이미 approved
    prep = prepare_rollback(
        store, settings, organization_id=w["org_id"], operation_id=str(op["id"])
    )
    # rollback 승인을 approved로 만든 뒤 apply 승인을 approval_id로 시도.
    store.update_approval_decision(
        str(prep["approval"]["id"]), decision="approved", decided_by="approver-1"
    )
    with pytest.raises(RecoveryError) as ei:
        execute_rollback(
            store,
            settings,
            organization_id=w["org_id"],
            operation_id=str(op["id"]),
            approval_id=str(apply_approval["id"]),
            plan_hash=prep["rollback_plan_hash"],
            expected_version=int(prep["operation"]["version"]),
        )
    assert ei.value.reason == "approval_invalid"


def test_ut023_execute_validates_hash_and_version(env) -> None:
    """plan_hash·expected_version 불일치는 execute를 차단한다."""
    store, settings = env
    w = _make_world(store)
    op = _make_partial(store, w)
    prep = prepare_rollback(
        store, settings, organization_id=w["org_id"], operation_id=str(op["id"])
    )
    store.update_approval_decision(
        str(prep["approval"]["id"]), decision="approved", decided_by="approver-1"
    )
    ver = int(prep["operation"]["version"])
    # 잘못된 plan_hash → plan_hash_mismatch (승인 해시와 다름).
    with pytest.raises(RecoveryError) as ei:
        execute_rollback(
            store,
            settings,
            organization_id=w["org_id"],
            operation_id=str(op["id"]),
            approval_id=str(prep["approval"]["id"]),
            plan_hash="0" * 64,
            expected_version=ver,
        )
    assert ei.value.reason == "plan_hash_mismatch"
    # 잘못된 expected_version → version_conflict.
    with pytest.raises(RecoveryError) as ei:
        execute_rollback(
            store,
            settings,
            organization_id=w["org_id"],
            operation_id=str(op["id"]),
            approval_id=str(prep["approval"]["id"]),
            plan_hash=prep["rollback_plan_hash"],
            expected_version=ver + 99,
        )
    assert ei.value.reason == "version_conflict"
    # 승인 없이/다른 operation의 승인 → 거부.
    with pytest.raises(RecoveryError) as ei:
        execute_rollback(
            store,
            settings,
            organization_id=w["org_id"],
            operation_id=str(op["id"]),
            approval_id="nonexistent",
            plan_hash=prep["rollback_plan_hash"],
            expected_version=ver,
        )
    assert ei.value.reason == "not_found"


def test_ut023_execute_issues_rollback_commands(env) -> None:
    """승인된 execute는 action='rollback'·payload_hash=rollback_plan_hash의
    command를 발행하고, 재실행은 같은 command를 재사용한다(중복 발행 0)."""
    store, settings = env
    w = _make_world(store)
    op = _make_partial(store, w)
    prep = prepare_rollback(
        store, settings, organization_id=w["org_id"], operation_id=str(op["id"])
    )
    store.update_approval_decision(
        str(prep["approval"]["id"]), decision="approved", decided_by="approver-1"
    )
    ver = int(prep["operation"]["version"])
    result = execute_rollback(
        store,
        settings,
        organization_id=w["org_id"],
        operation_id=str(op["id"]),
        approval_id=str(prep["approval"]["id"]),
        plan_hash=prep["rollback_plan_hash"],
        expected_version=ver,
    )
    commands = result["commands"]
    assert len(commands) == 2
    for cmd in commands:
        assert cmd["action"] == "rollback"
        assert cmd["payload_hash"] == prep["rollback_plan_hash"]
        assert cmd["status"] == "queued"
        assert cmd["authorization_ref"] == str(prep["approval"]["id"])
        assert cmd["recovery_epoch"] == 1
    # 복원 target 행이 별도로 생겼고 원 target 결과는 보존된다.
    all_targets = store.list_operation_targets(
        w["org_id"], operation_id=str(op["id"]), limit=100
    )
    assert len(all_targets) == 4
    restore = [
        t
        for t in all_targets
        if '"kind": "rollback_target"' in str(t.get("result") or "")
        or '"kind":"rollback_target"' in str(t.get("result") or "")
    ]
    assert len(restore) == 2
    # 재실행 — 같은 command 재사용, 새 행 없음.
    again = execute_rollback(
        store,
        settings,
        organization_id=w["org_id"],
        operation_id=str(op["id"]),
        approval_id=str(prep["approval"]["id"]),
        plan_hash=prep["rollback_plan_hash"],
        expected_version=ver,
    )
    assert {c["id"] for c in again["commands"]} == {c["id"] for c in commands}


def test_ut023_authorize_write_rejects_apply_approval_for_rollback(env) -> None:
    """purpose=rollback command의 authorize-write는 purpose=rollback 승인을
    요구한다 — apply 승인만으로는 grant가 나지 않는다."""
    store, settings = env
    w = _make_world(store)
    op = _make_partial(store, w)
    _add_apply_approval(store, w, op)  # approved apply 승인 존재
    prep = prepare_rollback(
        store, settings, organization_id=w["org_id"], operation_id=str(op["id"])
    )
    # rollback 승인은 pending — approved로 만들지 않는다.
    # execute는 승인 없이는 못 하므로 command를 직접 만들어 grant 경로만 검증.
    # (execute_rollback의 승인 검증은 위 테스트들이 커버)
    # 복원 target은 아직 없다 — 임시로 하나 만들어 command를 시뮬레이션.
    rt = store.create_operation_targets(
        str(op["id"]),
        [
            {
                "machine_id": w["machine_ids"][0],
                "expected_snapshot_id": w["targets"][0]["expected_snapshot_id"],
                "expected_configuration_hash": "cfg-1",
                "status": "pending",
                "result": {
                    "kind": "rollback_target",
                    "source_target_id": str(w["targets"][0]["id"]),
                },
            }
        ],
    )[0]
    cmd = store.create_command(
        organization_id=w["org_id"],
        operation_target_id=str(rt["id"]),
        connector_id="conn-1",
        action="rollback",
        payload_hash=prep["rollback_plan_hash"],
        recovery_epoch=1,
    )
    claimed = store.claim_command(str(cmd["id"]), owner="conn-1")
    assert claimed is not None
    body = {
        "fencing_token": int(claimed["fencing_token"]),
        "plan_hash": prep["rollback_plan_hash"],
        "purpose": "rollback",
        "step_key": "restore",
        "expected_configuration_hash": "cfg-1",
        "recovery_epoch": 1,
    }
    # rollback 승인 pending → approval_expired(유효 승인 없음).
    with pytest.raises(WriteGrantError) as ei:
        authorize_write(
            store,
            settings,
            command_id=str(cmd["id"]),
            organization_id=w["org_id"],
            body=body,
        )
    assert ei.value.reason == "approval_expired"
    # apply 승인만 approved여도 purpose=rollback 검증은 이를 인정하지 않는다.
    store.update_approval_decision(
        str(prep["approval"]["id"]), decision="approved", decided_by="approver-1"
    )
    grant = authorize_write(
        store,
        settings,
        command_id=str(cmd["id"]),
        organization_id=w["org_id"],
        body=body,
    )
    assert grant["write_grant"]
    # 같은 command에 purpose='apply'·apply plan_hash로 요청 → op.status가
    # rollback_pending이라 writable 상태가 아니어서 거부.
    # running lease 만료 전이라 재claim은 None일 수 있다.
    claimed2 = store.claim_command(str(cmd["id"]), owner="conn-1")
    if claimed2 is not None:
        with pytest.raises(WriteGrantError):
            authorize_write(
                store,
                settings,
                command_id=str(cmd["id"]),
                organization_id=w["org_id"],
                body={
                    "fencing_token": int(claimed2["fencing_token"]),
                    "plan_hash": str(op["plan_hash"]),
                    "purpose": "apply",
                    "step_key": "restore",
                    "expected_configuration_hash": "cfg-1",
                    "recovery_epoch": 1,
                },
            )


def test_ut023_restore_impossible_blocks_prepare(env) -> None:
    """복원 snapshot/artifact가 없으면 prepare 자체가 restore_impossible."""
    store, settings = env
    w = _make_world(store)
    op = _to_applying(store, w)
    # 대상의 expected_snapshot_id를 존재하지 않는 값으로 — snapshot_missing.
    store._conn.execute(
        "UPDATE operation_targets SET expected_snapshot_id='snap-gone' WHERE operation_id=?",
        (str(op["id"]),),
    )
    for to in ("verifying", "partial"):
        op = transition_operation(store, op, to)
    _report_target(store, w["targets"][0], "succeeded", before_ref="ref:b1")
    _report_target(store, w["targets"][1], "failed", before_ref="ref:b2")
    with pytest.raises(RecoveryError) as ei:
        prepare_rollback(
            store, settings, organization_id=w["org_id"], operation_id=str(op["id"])
        )
    assert ei.value.reason == "restore_impossible"
    # 차단됐으므로 op 상태는 partial 유지 — rollback_pending이 아니다.
    fresh = store.get_change_operation(str(op["id"]))
    assert fresh is not None and fresh["status"] == "partial"


def test_ut023_missing_before_ref_blocks_prepare(env) -> None:
    """쓰기 결과가 기록된 대상에 before_ref가 없으면 복원 불가."""
    store, settings = env
    w = _make_world(store)
    op = _make_partial(store, w)
    # succeeded target의 before_ref를 지운다.
    store._conn.execute(
        "UPDATE operation_targets SET before_ref='' WHERE id=?",
        (str(w["targets"][0]["id"]),),
    )
    with pytest.raises(RecoveryError) as ei:
        prepare_rollback(
            store, settings, organization_id=w["org_id"], operation_id=str(op["id"])
        )
    assert ei.value.reason == "restore_impossible"
    assert "before_ref_missing" in json.dumps(ei.value.details)
