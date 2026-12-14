# mypy: disable-error-code="attr-defined"
"""복구(rollback) prepare — spec 003 US2 (FR-011/FR-012/FR-013,
06_API §4.1, 07_DB §6).

prepare 본체와 그 사전 단계(복원 증거 검증 → 계획·해시 → artifact 고정
→ rollback_pending CAS → purpose=rollback pending 승인 생성)를 담당한다.
execute 측 계획 로드·검증은 verify.py, 복원 target 행 처리는
targets.py, 커밋은 execute.py에 있다. 외부에서 보이는 이름은 패키지
__init__이 그대로 재수출한다."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

# 순환 import이지만 호출 시점에 패키지 속성으로 해석한다 — 분할 전 단일
# 모듈에서 prepare_rollback이 모듈 전역 transition_operation을 호출하던
# 것과 동일하게, services.recovery.transition_operation에 대한 monkeypatch가
# 이 호출에도 적용되도록 패키지 네임스페이스를 경유한다.
from agentcenter.services import recovery as _recovery_pkg

from ...artifacts.base import ArtifactNotFound, create_ref
from ...artifacts.local import LocalArtifactStore
from ...ops import recovery_epoch as epoch_ctl
from ...store.db import Store
from ...store.util import _iso, _now
from .. import approvals as approval_svc
from ..operations import OperationError, get_operation_or_error
from .common import (
    RecoveryError,
    _canonical,
    _is_restore_target_row,
    _parse_epoch,
    _sha256_hex,
    logger,
)

# rollback prepare가 허용되는 operation 상태 — partial/failed는 적용 결과가
# 확정된 복구 대상, rollback_pending은 재prepare(계획 drift 시 재승인).
_PREPARE_STATUSES = frozenset({"partial", "failed", "rollback_pending"})

# 결과가 기록돼 실제 쓰기·변경이 있었을 가능성이 있는 target 상태.
_REPORTED_TARGET_STATUSES = frozenset({"succeeded", "failed", "unverified"})

_PLAN_MEDIA_TYPE = "application/vnd.agentcenter.rollback-plan+json"


def _current_configuration_hash(store: Store, organization_id: str, machine_id: str) -> str:
    """대상 머신의 최신 인벤토리 스냅샷 configuration_hash — 복원 계획의
    '현재 구성 해시'다. 스냅샷이 없으면 빈 문자열(미관측 — 안전으로
    위장하지 않는다)."""
    rows = store.list_inventory_snapshots(organization_id, machine_id=machine_id, limit=1)
    if not rows:
        return ""
    return str(rows[0].get("configuration_hash") or "")


def _artifact_ref_problems(
    store: Store,
    organization_id: str,
    before_ref: str,
    now_iso: str,
) -> list[str]:
    """before_ref가 artifact 참조('artifact:<id>')이면 artifact_refs 행의
    존재·삭제·보존 기한을 검증한다. 스킴이 없는 ref는 커넥터 관리 증거로
    간주해 통과시킨다(서버가 검증할 수 없는 외부 증거는 존재 자체를
    지어내지 않는다 — 복원 가능성은 snapshot/before_ref 존재로 판정)."""
    ref = before_ref.strip()
    if not ref.startswith("artifact:"):
        return []
    artifact_id = ref.split(":", 1)[1].strip()
    if not artifact_id:
        return ["artifact_ref_empty"]
    row = store.get_artifact_ref(artifact_id)
    if row is None or str(row.get("organization_id") or "") != organization_id:
        return ["artifact_missing"]
    if row.get("deleted_at"):
        return ["artifact_deleted"]
    retention = str(row.get("retention_until") or "")
    if retention and retention <= now_iso:
        return ["artifact_expired"]
    return []


def _restore_evidence_problems(
    store: Store,
    organization_id: str,
    target: dict[str, Any],
    now_iso: str,
) -> list[str]:
    """대상 1건의 복원 증거 검증 — 문제가 있으면 사유 코드 목록."""
    problems: list[str] = []
    snapshot_id = str(target.get("expected_snapshot_id") or "")
    if snapshot_id:
        snap = store.get_inventory_snapshot(snapshot_id)
        if snap is None or str(snap.get("organization_id") or "") != organization_id:
            problems.append("snapshot_missing")
    before_ref = str(target.get("before_ref") or "").strip()
    reported = str(target.get("status") or "") in _REPORTED_TARGET_STATUSES
    if reported and not before_ref:
        # 쓰기·변경이 기록된 대상에 before 증거가 없으면 복원 근거를
        # 만들 수 없다 — 미실행 대상은 before_ref 없이도 '현재=기대'를
        # 재조회로 확인하는 복원이 가능하다.
        problems.append("before_ref_missing")
    problems.extend(_artifact_ref_problems(store, organization_id, before_ref, now_iso))
    return problems


def _build_restore_plan(
    store: Store,
    settings: Any,
    operation: dict[str, Any],
    targets: list[dict[str, Any]],
) -> tuple[dict[str, Any], str]:
    """복원 계획 본문 + rollback_plan_hash 생성 — 무결성 검증 포함.

    반환: (plan 문서, plan hash). 복원 불가 대상이 하나라도 있으면
    RecoveryError('restore_impossible') — prepare 자체를 차단한다."""
    organization_id = str(operation.get("organization_id") or "")
    now_iso = _iso(_now()) or ""
    entries: list[dict[str, Any]] = []
    unrestorable: list[dict[str, Any]] = []
    for t in sorted(targets, key=lambda r: str(r.get("id") or "")):
        problems = _restore_evidence_problems(store, organization_id, t, now_iso)
        if problems:
            unrestorable.append(
                {
                    "target_id": str(t.get("id") or ""),
                    "machine_id": str(t.get("machine_id") or ""),
                    "problems": problems,
                }
            )
            continue
        entries.append(
            {
                "target_id": str(t.get("id") or ""),
                "machine_id": str(t.get("machine_id") or ""),
                "client_id": str(t.get("client_id") or ""),
                "project_id": str(t.get("project_id") or ""),
                "scope": str(t.get("scope") or ""),
                "expected_snapshot_id": str(t.get("expected_snapshot_id") or ""),
                "restore_configuration_hash": str(t.get("expected_configuration_hash") or ""),
                "before_ref": str(t.get("before_ref") or ""),
                "current_configuration_hash": _current_configuration_hash(
                    store, organization_id, str(t.get("machine_id") or "")
                ),
            }
        )
    if unrestorable:
        raise RecoveryError(
            "restore_impossible",
            "rollback plan cannot be built: restore evidence missing or expired",
            details={"unrestorable_targets": unrestorable},
        )
    plan = {
        "v": 1,
        "kind": "rollback_plan",
        "organization_id": organization_id,
        "operation_id": str(operation.get("id") or ""),
        "source_plan_hash": str(operation.get("plan_hash") or ""),
        "action": str(operation.get("action") or ""),
        "recovery_epoch": _parse_epoch(epoch_ctl.current_epoch(settings)),
        "targets": entries,
    }
    return plan, _sha256_hex(_canonical(plan))


def _store_plan_artifact(
    store: Store,
    settings: Any,
    organization_id: str,
    plan: dict[str, Any],
    plan_hash: str,
    *,
    retention_until: str,
) -> dict[str, Any]:
    """복원 계획을 불변 artifact로 고정 — blob 저장 + artifact_refs 행.

    문서에는 계산된 rollback_plan_hash를 함께 싣는다(실행 시 재계산
    대조용). 저장 실패는 artifact_unavailable — prepare를 진행시키지
    않는다(복원 계획 없는 rollback_pending은 실행 불가 상태를 만든다)."""
    doc = dict(plan)
    doc["rollback_plan_hash"] = plan_hash
    data = (json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    try:
        astore = LocalArtifactStore(getattr(settings, "artifact_root", None) or "data/artifacts")
        put = astore.put(organization_id, data, media_type=_PLAN_MEDIA_TYPE)
    except (ArtifactNotFound, OSError, ValueError) as e:
        raise RecoveryError(
            "artifact_unavailable", f"rollback plan artifact store failed: {e}"
        ) from e
    try:
        return create_ref(
            store,
            organization_id,
            put,
            media_type=_PLAN_MEDIA_TYPE,
            retention_until=retention_until or None,
        )
    except store._integrity_errors as e:
        # 동일 내용(content-addressed)의 동시 prepare — 기존 ref를 재사용.
        existing = store.get_artifact_ref_by_key(str(put.get("storage_key") or ""))
        if existing is not None:
            return existing
        raise RecoveryError("artifact_unavailable", "rollback plan artifact ref conflict") from e


def _find_pending_rollback_approval(
    store: Store, organization_id: str, operation_id: str, plan_hash: str
) -> dict[str, Any] | None:
    """동일 plan_hash의 생존 pending rollback 승인 — prepare 재호출이
    중복 pending을 만들지 않게 한다(request_approval과 같은 수렴 규칙)."""
    for row in store.list_approvals(
        organization_id, operation_id=operation_id, decision="pending", limit=100
    ):
        if (
            str(row.get("purpose") or "") == "rollback"
            and str(row.get("plan_hash") or "") == plan_hash
            and not approval_svc.approval_is_expired(row)
        ):
            return row
    return None


def prepare_rollback(
    store: Store,
    settings: Any,
    *,
    organization_id: str,
    operation_id: str,
    requested_by: str = "",
) -> dict[str, Any]:
    """POST /operations/{id}/rollback mode=prepare 본체 — 외부 쓰기 0회.

    순서: 복원 증거 검증 → 계획·해시 → artifact 고정 → 원 작업
    rollback_pending CAS → purpose=rollback pending 승인 생성(승인의
    plan_hash=rollback_plan_hash, expected_version=전이 후 version).

    반환: {"operation","approval","rollback_plan_hash","artifact",
    "reused"}. 실패는 RecoveryError."""
    try:
        op = get_operation_or_error(store, organization_id, operation_id)
    except OperationError as e:
        raise RecoveryError(e.reason, str(e)) from e
    status = str(op.get("status") or "")
    if status not in _PREPARE_STATUSES:
        raise RecoveryError(
            "invalid_state",
            f"rollback prepare requires status in {sorted(_PREPARE_STATUSES)}, got {status}",
        )
    # 복원 target 행(kind='rollback_target')은 이전 execute가 만든 산출물 —
    # 계획 대상이 아니므로 제외한다. 포함하면 _plan_targets_current의
    # '계획↔현재' 대조에서 복원 행 id가 current에 없어 plan_hash_mismatch로
    # 재prepare가 영구 실패한다.
    targets = [
        t
        for t in store.list_operation_targets(
            organization_id, operation_id=str(op.get("id") or ""), limit=500
        )
        if not _is_restore_target_row(t)
    ]
    if not targets:
        raise RecoveryError("invalid_state", "operation has no targets")

    plan, plan_hash = _build_restore_plan(store, settings, op, targets)

    # 승인 TTL만큼 artifact 보존 — 승인 만료 후에도 명시적으로 만료된
    # 복원 계획은 execute에서 restore_impossible으로 차단된다.
    try:
        ttl_hours = int(getattr(settings, "approval_ttl_hours", 24) or 24)
    except (TypeError, ValueError):
        ttl_hours = 24
    expires_at = _iso(_now() + timedelta(hours=max(1, ttl_hours))) or ""
    artifact = _store_plan_artifact(
        store,
        settings,
        organization_id,
        plan,
        plan_hash,
        retention_until=expires_at,
    )

    # 상태 전이 CAS + 승인 생성은 op 행 잠금 아래 단일 tx로 — 같은
    # operation의 동시 prepare가 pending 승인을 중복 생성하지 못하게
    # 한다(spec 003 fix-diff R3). PG는 SELECT ... FOR UPDATE가 행 락을
    # 잡고, SQLite는 BEGIN IMMEDIATE가 같은 직렬화를 제공한다 — 후행
    # 트랜잭션은 선행 커밋을 본 뒤 pending 재조회를 수행한다.
    with store.tx(immediate=True):
        locked_op = store.get_change_operation_for_update(str(op.get("id") or ""))
        if locked_op is None or str(locked_op.get("organization_id") or "") != organization_id:
            raise RecoveryError("not_found", "operation not found")
        locked_status = str(locked_op.get("status") or "")
        if locked_status not in _PREPARE_STATUSES:
            raise RecoveryError(
                "invalid_state",
                f"rollback prepare requires status in {sorted(_PREPARE_STATUSES)}, "
                f"got {locked_status}",
            )
        # 상태 전이 CAS — partial/failed→rollback_pending, 이미
        # rollback_pending이면 같은 상태 조기 반환(버전 불변).
        # 동시 prepare 경합의 version_conflict·invalid_state는
        # OperationError로 새어 500이 되지 않게 RecoveryError(409)로 변환.
        try:
            updated = _recovery_pkg.transition_operation(
                store,
                locked_op,
                "rollback_pending",
                audit_action="operation_rollback_prepared",
                actor_type="user",
                actor_id=requested_by or "operator",
                reason="rollback_prepare",
                details={
                    "rollback_plan_hash": plan_hash,
                    "artifact_id": str(artifact.get("id") or ""),
                },
            )
        except OperationError as e:
            raise RecoveryError(e.reason, str(e)) from e
        # 동일 계획의 생존 pending 승인을 잠금 안에서 재조회 — tx 밖
        # 판독은 동시 prepare 사이에 stale해 중복 pending을 만들 수 있다.
        existing = _find_pending_rollback_approval(
            store, organization_id, str(updated.get("id") or op.get("id") or ""), plan_hash
        )
        if existing is not None:
            approval = existing
            reused = True
        else:
            scope_snapshot = {
                "kind": "rollback_plan",
                "rollback_plan_hash": plan_hash,
                "artifact_id": str(artifact.get("id") or ""),
                "storage_key": str(artifact.get("storage_key") or ""),
                "source_plan_hash": str(op.get("plan_hash") or ""),
                "source_operation_version": int(op.get("version") or 0),
                "plan": plan,
            }
            approval = store.create_approval(
                organization_id=organization_id,
                operation_id=str(updated.get("id") or op.get("id") or ""),
                purpose="rollback",
                plan_hash=plan_hash,
                expected_version=int(updated.get("version") or 0),
                requested_by=requested_by,
                expires_at=expires_at,
                scope_snapshot=scope_snapshot,
            )
            reused = False
    logger.info(
        "rollback prepared op=%s plan_hash=%s approval=%s reused=%s",
        op.get("id"),
        plan_hash,
        approval.get("id"),
        reused,
    )
    return {
        "operation": updated,
        "approval": approval,
        "rollback_plan_hash": plan_hash,
        "artifact": artifact,
        "reused": reused,
    }
