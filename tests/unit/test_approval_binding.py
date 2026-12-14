"""spec 003 US1 단위 테스트 — 승인 원장 바인딩·결정 CAS·만료·무효화.

services/approvals.py 계약 검증(store 직접, API 없이):
- request_approval: awaiting_approval에서만 생성, plan_hash·
  expected_version·expires_at(approval_ttl_hours)·scope_snapshot 결합,
  동일 조건 pending 재사용.
- record_decision: approve/reject 매핑, pending CAS 1회 전이,
  plan_hash·expected_version 불일치 거부, 만료 결정 차단 + op blocked,
  reject 시 op blocked.
- invalidate_approvals_for_operation: pending/approved → invalidated,
  rejected/expired는 유지.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentcenter.services.approvals import (
    ApprovalError,
    invalidate_approvals_for_operation,
    record_decision,
    request_approval,
)
from agentcenter.store.db import Store


@pytest.fixture()
def store(tmp_path: Path):
    s = Store(tmp_path / "approvals.db")
    yield s
    s.close()


@pytest.fixture()
def settings():
    return SimpleNamespace(approval_ttl_hours=24, recovery_epoch=1)


def _past_iso() -> str:
    return (datetime.now(UTC) - timedelta(hours=1)).isoformat()


def _future_iso(hours: int = 1) -> str:
    return (datetime.now(UTC) + timedelta(hours=hours)).isoformat()


def _op_at(store: Store, org_id: str, status: str = "awaiting_approval") -> dict:
    """desired 상태까지 store CAS로 전이한 operation + target 1건."""
    op = store.create_change_operation(
        organization_id=org_id,
        action="install",
        asset_version_id="ver-1",
        plan_hash="ph-" + org_id,
        created_by="user-1",
    )
    path = {
        "planned": [],
        "scanning": ["scanning"],
        "awaiting_approval": ["scanning", "awaiting_approval"],
    }
    for target in path.get(status, []):
        op = store.update_change_operation_status(
            str(op["id"]),
            expected_version=int(op["version"]),
            status=target,
        )
        assert op is not None
    store.create_operation_targets(
        str(op["id"]),
        [
            {
                "machine_id": "m-1",
                "client_id": "",
                "project_id": "",
                "scope": "user",
                "expected_snapshot_id": "snap-1",
                "expected_configuration_hash": "cfg-1",
            }
        ],
    )
    return op


# ---------- request_approval ----------


def test_request_approval_binds_plan_version_expiry_scope(store: Store, settings) -> None:
    op = _op_at(store, "org1")
    approval, created = request_approval(
        store,
        settings,
        organization_id="org1",
        operation_id=str(op["id"]),
        requested_by="user-1",
    )
    assert created is True
    assert approval["decision"] == "pending"
    assert approval["purpose"] == "apply"
    assert approval["plan_hash"] == op["plan_hash"]
    assert approval["expected_version"] == op["version"]
    assert approval["requested_by"] == "user-1"
    # expires_at ≈ now + 24h — 만료 없는 승인은 계약 위반.
    exp = datetime.fromisoformat(str(approval["expires_at"]))
    delta = exp - datetime.now(UTC)
    assert timedelta(hours=23) < delta <= timedelta(hours=24, minutes=1)
    # scope_snapshot — 대상·권한·scope·해시 결합(FR-003).
    snap = json.loads(approval["scope_snapshot"])
    assert snap["plan_hash"] == op["plan_hash"]
    assert snap["targets"][0]["machine_id"] == "m-1"
    assert snap["targets"][0]["expected_configuration_hash"] == "cfg-1"


def test_request_approval_reuses_live_pending(store: Store, settings) -> None:
    op = _op_at(store, "org1")
    first, created1 = request_approval(
        store, settings, organization_id="org1", operation_id=str(op["id"])
    )
    second, created2 = request_approval(
        store, settings, organization_id="org1", operation_id=str(op["id"])
    )
    assert created1 is True and created2 is False
    assert second["id"] == first["id"]
    assert len(store.list_approvals("org1", operation_id=str(op["id"]))) == 1


def test_request_approval_requires_awaiting_approval(store: Store, settings) -> None:
    op = _op_at(store, "org1", status="planned")
    with pytest.raises(ApprovalError) as ei:
        request_approval(store, settings, organization_id="org1", operation_id=str(op["id"]))
    assert ei.value.reason == "invalid_state"


def test_request_approval_cross_org_not_found(store: Store, settings) -> None:
    op = _op_at(store, "org1")
    with pytest.raises(ApprovalError) as ei:
        request_approval(store, settings, organization_id="org2", operation_id=str(op["id"]))
    assert ei.value.reason == "not_found"


def test_request_approval_bad_purpose(store: Store, settings) -> None:
    op = _op_at(store, "org1")
    with pytest.raises(ApprovalError) as ei:
        request_approval(
            store,
            settings,
            organization_id="org1",
            operation_id=str(op["id"]),
            purpose="bogus",
        )
    assert ei.value.reason == "validation_failed"


# ---------- record_decision ----------


def _pending(store: Store, settings, org: str = "org1") -> tuple[dict, dict]:
    op = _op_at(store, org)
    approval, _ = request_approval(
        store, settings, organization_id=org, operation_id=str(op["id"])
    )
    return op, approval


def test_decision_approve_then_cas_blocks_second(store: Store, settings) -> None:
    op, approval = _pending(store, settings)
    decided = record_decision(
        store,
        organization_id="org1",
        approval_id=str(approval["id"]),
        decision="approve",
        decided_by="approver-1",
        plan_hash=str(approval["plan_hash"]),
        expected_version=int(approval["expected_version"]),
    )
    assert decided["decision"] == "approved"
    assert decided["decided_by"] == "approver-1"
    assert decided["decided_at"] is not None
    # operation은 awaiting_approval 유지 — apply만이 applying으로 진행.
    fresh = store.get_change_operation(str(op["id"]))
    assert fresh is not None and fresh["status"] == "awaiting_approval"
    # 두 번째 결정 — CAS 실패 → approval_decided.
    with pytest.raises(ApprovalError) as ei:
        record_decision(
            store,
            organization_id="org1",
            approval_id=str(approval["id"]),
            decision="reject",
            decided_by="approver-2",
            plan_hash=str(approval["plan_hash"]),
            expected_version=int(approval["expected_version"]),
        )
    assert ei.value.reason == "approval_decided"


def test_decision_reject_blocks_operation(store: Store, settings) -> None:
    op, approval = _pending(store, settings)
    decided = record_decision(
        store,
        organization_id="org1",
        approval_id=str(approval["id"]),
        decision="reject",
        decided_by="approver-1",
        plan_hash=str(approval["plan_hash"]),
        expected_version=int(approval["expected_version"]),
    )
    assert decided["decision"] == "rejected"
    fresh = store.get_change_operation(str(op["id"]))
    assert fresh is not None and fresh["status"] == "blocked"


def test_decision_plan_hash_mismatch_rejected(store: Store, settings) -> None:
    _op, approval = _pending(store, settings)
    with pytest.raises(ApprovalError) as ei:
        record_decision(
            store,
            organization_id="org1",
            approval_id=str(approval["id"]),
            decision="approve",
            decided_by="approver-1",
            plan_hash="tampered-hash",
            expected_version=int(approval["expected_version"]),
        )
    assert ei.value.reason == "plan_hash_mismatch"
    # 결정되지 않음 — pending 유지.
    fresh = store.get_approval(str(approval["id"]))
    assert fresh is not None and fresh["decision"] == "pending"


def test_decision_expected_version_mismatch(store: Store, settings) -> None:
    _op, approval = _pending(store, settings)
    with pytest.raises(ApprovalError) as ei:
        record_decision(
            store,
            organization_id="org1",
            approval_id=str(approval["id"]),
            decision="approve",
            decided_by="approver-1",
            plan_hash=str(approval["plan_hash"]),
            expected_version=int(approval["expected_version"]) + 1,
        )
    assert ei.value.reason == "version_conflict"


def test_decision_expired_pending(store: Store, settings) -> None:
    op, approval = _pending(store, settings)
    # expires_at을 과거로 — pending 스윕 없이 결정 경로만으로 만료 강제.
    with store.tx():
        store._conn.execute(
            "UPDATE approvals SET expires_at=? WHERE id=?",
            (_past_iso(), approval["id"]),
        )
    with pytest.raises(ApprovalError) as ei:
        record_decision(
            store,
            organization_id="org1",
            approval_id=str(approval["id"]),
            decision="approve",
            decided_by="approver-1",
            plan_hash=str(approval["plan_hash"]),
            expected_version=int(approval["expected_version"]),
        )
    assert ei.value.reason == "approval_expired"
    fresh = store.get_approval(str(approval["id"]))
    assert fresh is not None and fresh["decision"] == "expired"
    operation = store.get_change_operation(str(op["id"]))
    assert operation is not None and operation["status"] == "blocked"


def test_decision_cross_org_404(store: Store, settings) -> None:
    _op, approval = _pending(store, settings)
    with pytest.raises(ApprovalError) as ei:
        record_decision(
            store,
            organization_id="org2",
            approval_id=str(approval["id"]),
            decision="approve",
            decided_by="approver-1",
            plan_hash=str(approval["plan_hash"]),
            expected_version=1,
        )
    assert ei.value.reason == "not_found"


def test_decision_bad_decision_value(store: Store, settings) -> None:
    _op, approval = _pending(store, settings)
    with pytest.raises(ApprovalError) as ei:
        record_decision(
            store,
            organization_id="org1",
            approval_id=str(approval["id"]),
            decision="maybe",
            decided_by="approver-1",
        )
    assert ei.value.reason == "validation_failed"


# ---------- invalidate ----------


def test_invalidate_pending_and_approved_only(store: Store, settings) -> None:
    op = _op_at(store, "org1")
    a1, _ = request_approval(store, settings, organization_id="org1", operation_id=str(op["id"]))
    # a1을 결정해 두 번째 pending을 만든다 — dedupe는 pending만 보므로
    # decided 행은 새 요청을 막지 않는다.
    record_decision(
        store,
        organization_id="org1",
        approval_id=str(a1["id"]),
        decision="reject",
        decided_by="approver-1",
        plan_hash=str(a1["plan_hash"]),
        expected_version=int(a1["expected_version"]),
    )
    # reject로 op이 blocked — awaiting_approval로 되돌릴 수 없으므로
    # 무효화 대상 행을 직접 만든다.
    a2 = store.create_approval(
        organization_id="org1",
        operation_id=str(op["id"]),
        purpose="apply",
        plan_hash=str(op["plan_hash"]),
        expected_version=int(op["version"]),
        requested_by="user-1",
        expires_at=_future_iso(),
    )
    a3 = store.create_approval(
        organization_id="org1",
        operation_id=str(op["id"]),
        purpose="apply",
        plan_hash=str(op["plan_hash"]),
        expected_version=int(op["version"]),
        requested_by="user-1",
        expires_at=_future_iso(),
    )
    store.update_approval_decision(
        str(a3["id"]), decision="approved", decided_by="ap", expected_decision="pending"
    )
    n = invalidate_approvals_for_operation(
        store, organization_id="org1", operation_id=str(op["id"]), actor_id="dispatch"
    )
    assert n == 2  # pending a2 + approved a3 — rejected a1은 유지
    assert store.get_approval(str(a2["id"]))["decision"] == "invalidated"
    assert store.get_approval(str(a3["id"]))["decision"] == "invalidated"
    assert store.get_approval(str(a1["id"]))["decision"] == "rejected"
