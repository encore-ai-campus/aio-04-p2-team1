# mypy: disable-error-code="attr-defined"
"""복구(rollback) execute — spec 003 US2 (FR-011/FR-012/FR-013,
06_API §4.1, 07_DB §6).

승인·plan_hash·expected_version 검증 후 복원 command를 발행한다.
복원 command는 apply와 같은 claim→authorize-write→results 프로토콜을
탄다 — command.action은 'rollback', payload_hash는 rollback_plan_hash,
authorization_ref는 승인 id. 재조회 증거가 확인될 때까지 operation은
rollback_pending에 머물고, 전원 검증 시 results 계층이 rolled_back으로
전이한다(services.results._finalize_operation).

외부에서 보이는 이름은 패키지 __init__이 그대로 재수출한다."""

from __future__ import annotations

import json
from typing import Any

from ...ops import recovery_epoch as epoch_ctl
from ...store.db import Store
from ...store.util import _iso, _now
from .. import approvals as approval_svc
from ..dispatch import _active_connector_for_machine
from ..operations import (
    OperationError,
    get_operation_or_error,
    is_lock_contention_error,
)
from .common import RecoveryError, _parse_epoch, logger
from .targets import _restore_target_specs, _restore_targets_by_source
from .verify import (
    _load_rollback_plan,
    _plan_targets_current,
    _recheck_rollback_capability,
    _verify_limited_recovery_scope,
)

_ROLLBACK_COMMAND_ACTION = "rollback"


def execute_rollback(
    store: Store,
    settings: Any,
    *,
    organization_id: str,
    operation_id: str,
    approval_id: str,
    plan_hash: str,
    expected_version: int,
    actor_id: str = "",
    request_id: str = "",
) -> dict[str, Any]:
    """POST /operations/{id}/rollback mode=execute 본체.

    검증: status=rollback_pending → 승인 purpose=rollback·decision=
    approved·미만료·plan_hash·expected_version 결합 → 복원 계획 artifact
    존재·무결성 → 제한 복구 범위 → 대상·epoch·connector 재검증 → 단일 tx로
    복원 target + command + outbox + 감사 커밋. 모든 검증은 쓰기 전
    read-only — 실패 시 외부 쓰기 0회.

    반환: {"operation","approval","commands","restore_targets",
    "rollback_plan_hash"}. 실패는 RecoveryError."""
    try:
        op = get_operation_or_error(store, organization_id, operation_id)
    except OperationError as e:
        raise RecoveryError(e.reason, str(e)) from e
    if str(op.get("status") or "") != "rollback_pending":
        raise RecoveryError(
            "invalid_state",
            f"rollback execute requires status=rollback_pending, got {op.get('status')}",
        )
    approval_id = str(approval_id or "").strip()
    plan_hash = str(plan_hash or "").strip()
    if not approval_id:
        raise RecoveryError("validation_failed", "approval_id is required")
    if not plan_hash:
        raise RecoveryError("validation_failed", "plan_hash is required")

    store.expire_stale_approvals(organization_id=organization_id)
    try:
        approval = approval_svc.get_approval_or_error(store, organization_id, approval_id)
    except approval_svc.ApprovalError as e:
        raise RecoveryError(e.reason, str(e)) from e
    if str(approval.get("operation_id") or "") != str(op.get("id") or ""):
        raise RecoveryError("approval_invalid", "approval belongs to another operation")
    if str(approval.get("purpose") or "") != "rollback":
        raise RecoveryError("approval_invalid", "approval purpose is not rollback")
    decision = str(approval.get("decision") or "")
    if decision == "expired" or approval_svc.approval_is_expired(approval):
        raise RecoveryError("approval_expired", "rollback approval has expired")
    if decision != "approved":
        raise RecoveryError(
            "approval_invalid",
            f"rollback approval decision is {decision or 'pending'}, not approved",
        )
    if str(approval.get("plan_hash") or "") != plan_hash:
        raise RecoveryError(
            "plan_hash_mismatch",
            "plan_hash does not match the rollback approval",
        )
    try:
        given_version = int(expected_version)
    except (TypeError, ValueError):
        raise RecoveryError("validation_failed", "expected_version must be an integer") from None
    if given_version != int(approval.get("expected_version") or 0):
        raise RecoveryError(
            "version_conflict",
            "expected_version does not match the rollback approval",
        )
    if int(approval.get("expected_version") or 0) != int(op.get("version") or 0):
        raise RecoveryError(
            "version_conflict",
            "operation version changed since rollback approval",
        )

    # 복원 계획 artifact 로드·무결성 — 만료·삭제·누락·변조는 명시 차단.
    plan = _load_rollback_plan(store, settings, approval, plan_hash)
    # 계획이 현재 운영 복구 세대와 다르면(복원 후 epoch 상승) 재prepare 요구.
    plan_epoch = _parse_epoch(plan.get("recovery_epoch"))
    # 체크 시점에 제어 저장소 재조회 — settings 스냅샷은 복원 후 bump를 놓친다.
    current_epoch = _parse_epoch(epoch_ctl.current_epoch(settings))
    if plan_epoch != current_epoch:
        raise RecoveryError(
            "recovery_epoch_mismatch",
            "rollback plan belongs to a different recovery epoch — re-prepare required",
        )
    now_iso = _iso(_now()) or ""
    _verify_limited_recovery_scope(approval, plan, now_iso)
    _plan_targets_current(store, organization_id, str(op.get("id") or ""), plan)
    # 승인~execute 사이 capability 회수·만료 재검증 — 쓰기 전 차단(R4).
    _recheck_rollback_capability(store, organization_id, op, plan)

    # 대상별 connector·scope 재검증 — apply와 같은 규칙(머신 조직·귀속·
    # 활성 connector·recovery_epoch). 실패는 쓰기 전 read-only 차단.
    connectors: dict[str, dict[str, Any]] = {}
    for entry in plan.get("targets") or []:
        if not isinstance(entry, dict):
            continue
        machine_id = str(entry.get("machine_id") or "")
        if machine_id in connectors:
            continue
        connector = _active_connector_for_machine(store, organization_id, machine_id)
        if connector is None:
            raise RecoveryError(
                "connector_revoked",
                "no active connector for rollback target machine",
                details={"machine_id": machine_id},
            )
        conn_epoch = str(connector.get("recovery_epoch") or "").strip()
        if conn_epoch and conn_epoch != str(current_epoch):
            raise RecoveryError(
                "recovery_epoch_mismatch",
                "connector recovery_epoch does not match current epoch",
                details={"machine_id": machine_id},
            )
        connectors[machine_id] = connector

    # ---- 원자 커밋: 복원 target + command + outbox + 감사 ----
    command_ids: list[str] = []
    commands: list[dict[str, Any]] = []
    restore_targets: list[dict[str, Any]] = []
    # BEGIN IMMEDIATE — 복원 target 생성과 command 발행의 read-then-write
    # 경합(동시 execute)을 직렬화한다. PG는 op 행 FOR UPDATE가 같은
    # 직렬화를 제공한다 — tx 첫 문장에서 op를 잠그고 status/version/
    # 승인을 재검증해, 검증~커밋 사이에 cancel·재prepare·승인 번복이
    # 끼어든 stale execute를 차단한다(spec 003 fix-diff R1/R2-b).
    try:
        with store.tx(immediate=True):
            locked_op = store.get_change_operation_for_update(str(op.get("id") or ""))
            if locked_op is None or str(locked_op.get("organization_id") or "") != organization_id:
                raise RecoveryError("not_found", "operation not found")
            if str(locked_op.get("status") or "") != "rollback_pending":
                raise RecoveryError(
                    "invalid_state",
                    "operation left rollback_pending before execute commit",
                )
            if int(locked_op.get("version") or 0) != given_version:
                raise RecoveryError(
                    "version_conflict",
                    "operation version changed during rollback execute",
                )
            # 승인 상태도 잠금 안에서 재판독 — decide·expire와의 경합을
            # 좁힌다(승인 행 자체는 op 잠금과 무관하게 갱신될 수 있으나
            # 문장 시점 스냅샷이 검증~커밋 창을 최소화한다).
            fresh_approval = store.get_approval(approval_id)
            fresh_decision = str((fresh_approval or {}).get("decision") or "")
            if (
                fresh_approval is None
                or fresh_decision != "approved"
                or approval_svc.approval_is_expired(fresh_approval)
                or str((fresh_approval or {}).get("plan_hash") or "") != plan_hash
            ):
                raise RecoveryError(
                    "approval_invalid",
                    "rollback approval is no longer valid at commit time",
                )
            # 복원 target은 '아직 없는' 상태에서만 생성 — 같은 plan의 재실행
            # (응답 유실 후 재시도)은 result.kind='rollback_target'로 기존 행을
            # 찾아 재사용한다. 원 target 행은 건드리지 않는다.
            existing_targets = store.list_operation_targets(
                organization_id,
                operation_id=str(op.get("id") or ""),
                limit=1000,
            )
            restore_by_source = _restore_targets_by_source(existing_targets)
            plan_entries = [e for e in (plan.get("targets") or []) if isinstance(e, dict)]
            original_by_id = {str(t.get("id") or ""): t for t in existing_targets}
            # 부분 UNIQUE(operation_id, rollback_source_target_id) 경합 —
            # 동시 execute가 같은 원본 target의 복원 행을 동시에 INSERT하면
            # 패자는 integrity error를 받는다. 롤백 후 승자의 행을 다시 읽어
            # 재사용 판정으로 수렴시킨다(R1 — 중복 복원 target 0건).
            for _attempt in range(2):
                missing_entries = [
                    e
                    for e in plan_entries
                    if str(e.get("target_id") or "") not in restore_by_source
                ]
                if not missing_entries:
                    break
                specs = _restore_target_specs(plan, missing_entries, original_by_id)
                try:
                    # 중첩 tx = PG savepoint — 부분 UNIQUE 충돌이 바깥
                    # tx 전체를 abort시키지 않고 savepoint까지만 롤백된다.
                    with store.tx():
                        created = store.create_operation_targets(str(op.get("id") or ""), specs)
                except store._integrity_errors:
                    # 승자 커밋을 반영한 최신 target 목록으로 재구성.
                    existing_targets = store.list_operation_targets(
                        organization_id,
                        operation_id=str(op.get("id") or ""),
                        limit=1000,
                    )
                    restore_by_source = _restore_targets_by_source(existing_targets)
                    original_by_id = {str(t.get("id") or ""): t for t in existing_targets}
                    continue
                for t in created:
                    res = t.get("result")
                    if isinstance(res, str):
                        try:
                            res = json.loads(res)
                        except (TypeError, ValueError):
                            res = {}
                    if isinstance(res, dict):
                        restore_by_source[str(res.get("source_target_id") or "")] = t
                break
            else:
                raise RecoveryError(
                    "invalid_state",
                    "rollback restore targets could not be materialized",
                )
            # plans 대상 순서대로 복원 target을 확정한다.
            restore_targets = [
                restore_by_source[str(e.get("target_id") or "")]
                for e in plan_entries
                if str(e.get("target_id") or "") in restore_by_source
            ]
            if len(restore_targets) != len(plan_entries):
                raise RecoveryError(
                    "invalid_state",
                    "rollback restore targets could not be materialized",
                )

            for rt in restore_targets:
                res = rt.get("result")
                if isinstance(res, str):
                    try:
                        res = json.loads(res)
                    except (TypeError, ValueError):
                        res = {}
                source_target_id = str((res or {}).get("source_target_id") or "")
                plan_entry = next(
                    (e for e in plan_entries if str(e.get("target_id") or "") == source_target_id),
                    {},
                )
                connector = connectors.get(str(plan_entry.get("machine_id") or ""))
                if connector is None:
                    raise RecoveryError(
                        "connector_revoked",
                        "no active connector for rollback target",
                        details={"target_id": rt.get("id")},
                    )
                # commands UNIQUE는 (connector_id, operation_target_id) —
                # 같은 restore target에 connector만 다른 command를 또 만들
                # 수 있다(재execute·재enroll 경합의 중복 복원 쓰기). 따라서
                # INSERT 전에 target 기준 기존 command를 connector 무관하게
                # 조회해 재사용한다.
                existing_cmd = store.get_command_by_target(organization_id, str(rt.get("id") or ""))
                if existing_cmd is not None:
                    cmd = existing_cmd
                else:
                    try:
                        # 중첩 tx = PG savepoint — UNIQUE 충돌이 바깥 tx를
                        # abort시키지 않게 해 아래 재조회가 가능하게 한다.
                        with store.tx():
                            cmd = store.create_command(
                                organization_id=organization_id,
                                operation_target_id=str(rt.get("id") or ""),
                                connector_id=str(connector.get("id") or ""),
                                action=_ROLLBACK_COMMAND_ACTION,
                                payload_hash=plan_hash,
                                authorization_ref=str(approval.get("id") or ""),
                                recovery_epoch=current_epoch,
                                status="queued",
                            )
                    except store._integrity_errors:
                        # 동일 복원 target의 command가 이미 있다 — 재실행 재사용.
                        raced = store.get_command_by_target(
                            organization_id, str(rt.get("id") or "")
                        )
                        if raced is None:
                            raise
                        cmd = raced
                commands.append(cmd)
                command_ids.append(str(cmd.get("id") or ""))

            store.enqueue_outbox(
                str(op.get("id") or ""),
                "operation.rollback_executing",
                organization_id=organization_id,
                payload_ref=json.dumps(
                    {
                        "operation_id": op.get("id"),
                        "approval_id": approval.get("id"),
                        "rollback_plan_hash": plan_hash,
                        "command_ids": command_ids,
                    },
                    ensure_ascii=False,
                ),
            )
            store.audit(
                organization_id,
                "system",
                actor_id or "recovery",
                "operation_rollback_executed",
                {
                    "operation_id": op.get("id"),
                    "approval_id": approval.get("id"),
                    "rollback_plan_hash": plan_hash,
                    "command_ids": command_ids,
                    "restore_target_ids": [str(t.get("id") or "") for t in restore_targets],
                    "recovery_epoch": current_epoch,
                    "request_id": request_id,
                },
                decision="rollback_pending",
                operation_id=str(op.get("id") or "") or None,
                request_id=request_id,
            )
    except Exception as e:
        if is_lock_contention_error(e):
            # PG deadlock(40P01)·SQLite busy — tx는 롤백됐다. 409로
            # 변환해 재시도에 맡긴다(복원 target·command 미생성).
            raise RecoveryError(
                "version_conflict",
                "concurrent modification deadlock — retry the rollback execute",
            ) from e
        raise
    logger.info(
        "rollback executed op=%s approval=%s commands=%d",
        op.get("id"),
        approval.get("id"),
        len(commands),
    )
    return {
        "operation": op,
        "approval": approval,
        "commands": commands,
        "restore_targets": restore_targets,
        "rollback_plan_hash": plan_hash,
    }
