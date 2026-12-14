"""operations 라이프사이클 — US2 취소 분류·재시도 (FR-010, spec US2 AC-1/2/7).

cancel_operation은 쓰기 증거 유무로 cancelled/partial/failed/
rollback_pending을 분류한다 — 어떤 경로도 쓰기 후 상태를 cancelled로
기록하지 않는다(FR-010: 쓰기 후 cancelled 은폐 금지). retry_operation은
parent_operation_id를 가진 새 planned operation을 만든다(07 §6 '재시도는
새 ID')."""

from __future__ import annotations

from typing import Any, NamedTuple

from ...store.db import Store
from ...store.util import _iso, _now
from .common import (
    OperationError,
    get_operation_or_error,
    is_lock_contention_error,
    logger,
)
from .plan import create_operation
from .state_machine import transition_operation

# 쓰기 전 단계 — cancel은 곧바로 cancelled가 될 수 있다.
_PRE_WRITE_STATUSES = frozenset({"planned", "scanning", "awaiting_approval"})
# 쓰기 가능 단계 — cancel은 증거 기반 분류가 필요하다.
_WRITE_PHASE_STATUSES = frozenset({"applying", "verifying"})
# operation_targets.status 중 '결과가 기록된' 분류 — _TARGET_REPORTED와
# 같은 어휘(results.py와 동기화).
_TARGET_REPORTED = frozenset({"succeeded", "failed", "unverified"})
# 재시도 가능한 종결·중단 상태 — completed·rolled_back·cancelled?
# cancelled도 재시도 대상이다(사용자가 다시 시도하는 정상 경로).
_RETRYABLE_STATUSES = frozenset({"failed", "partial", "cancelled", "blocked"})


def _operation_commands(
    store: Store, organization_id: str, targets: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """operation 대상별 최신 command 행 — (connector_id,target) UNIQUE라
    대상당 최대 1행이 apply 경로의 계약이다."""
    commands: list[dict[str, Any]] = []
    for t in targets:
        cmd = store.get_command_by_target(organization_id, str(t.get("id") or ""))
        if cmd is not None:
            commands.append(cmd)
    return commands


def _has_write_evidence(
    store: Store,
    organization_id: str,
    targets: list[dict[str, Any]],
    commands: list[dict[str, Any]],
) -> bool:
    """'쓰기 0건' 반증 — 하나라도 있으면 cancelled로 분류할 수 없다.

    증거: ① 결과가 기록된 target(succeeded/failed/unverified) ② 완료된
    command ③ 발급된 write grant(command_write_authorizations 행 존재).
    queued/running command 자체는 쓰기 증거가 아니다 — claim·grant 없이는
    커넥터가 authorize-write를 통과할 수 없다(17 §4의 잔여 경합 창은
    grant 발급 이후 물리 쓰기 구간 — 별도 문서화된 한계)."""
    for t in targets:
        if str(t.get("status") or "") in _TARGET_REPORTED:
            return True
    for cmd in commands:
        if str(cmd.get("status") or "") == "completed":
            return True
        grants = store.list_for_command(organization_id, str(cmd.get("id") or ""), limit=500)
        if grants:
            return True
    return False


class _InflightCancelResult(NamedTuple):
    """_cancel_inflight_commands 결과 — 취소 집계 + CAS 성패 명세.

    reclaimed_ids: 이번 tx에서 queued→cancelled 또는 running→cancelled
    CAS가 실제 성공한 command id — 이 집합의 grant만 revoke 대상이다
    (CAS 실패 command는 재claim됐거나 이미 종료 — 새 fence의 grant를
    건드리면 안 된다).
    cas_failed_ids: 읽은 시점엔 queued/running이었으나 CAS가 실패한
    command id — 그 사이 commit된 results·재claim이 있다는 뜻이므로
    호출부는 증거를 재조회해 fail-closed로 분류해야 한다."""

    cancelled: int
    reclaimed_ids: frozenset[str]
    cas_failed_ids: frozenset[str]


def _cancel_inflight_commands(
    store: Store,
    *,
    organization_id: str,
    commands: list[dict[str, Any]],
    actor_id: str,
    reason: str,
) -> _InflightCancelResult:
    """미완료 command 회수 — queued는 직접 cancelled, running은 현재
    fencing_token CAS로 cancelled. 종료된 command는 건드리지 않는다
    (terminal 기록 불변)."""
    cancelled = 0
    reclaimed: set[str] = set()
    cas_failed: set[str] = set()
    now_iso = _iso(_now()) or ""
    for cmd in commands:
        status = str(cmd.get("status") or "")
        cid = str(cmd.get("id") or "")
        if status == "queued":
            with store.tx():
                cur = store._conn.execute(
                    "UPDATE commands SET status='cancelled', updated_at=?"
                    " WHERE id=? AND status='queued'",
                    (now_iso, cid),
                )
            if int(getattr(cur, "rowcount", 0) or 0) > 0:
                cancelled += 1
                reclaimed.add(cid)
            else:
                # 읽기~CAS 사이 상태 변화(claim·종료 커밋) — 증거 재조회 대상.
                cas_failed.add(cid)
        elif status == "running":
            # finish_command의 fence CAS — 그 사이 재claim됐거나 이미
            # 종료됐으면 실패한다. 실패를 집계하지 않으면 stale 증거로
            # cancelled가 커밋될 수 있다(C1).
            if store.finish_command(
                cid,
                fencing_token=int(cmd.get("fencing_token") or 0),
                status="cancelled",
            ):
                cancelled += 1
                reclaimed.add(cid)
            else:
                cas_failed.add(cid)
    # 회수에 성공한 command의 미소비 grant만 폐기 — command가 cancelled라
    # authorize-write는 어차피 stale_fence로 거부되지만 원장 상태를
    # revoked로 맞춰 '발급됐지만 쓰기 불가'를 명시한다. CAS 실패 command의
    # grant는 건드리지 않는다 — 재claim된 새 fence의 정상 grant를 revoked로
    # 만들면 안 된다(H1).
    for cid in reclaimed:
        store.revoke_unfinished_write_authorizations(organization_id, cid)
    if cancelled or actor_id:
        logger.info(
            "operation cancel reclaimed %d in-flight commands actor=%s reason=%s",
            cancelled,
            actor_id,
            reason,
        )
    return _InflightCancelResult(
        cancelled=cancelled,
        reclaimed_ids=frozenset(reclaimed),
        cas_failed_ids=frozenset(cas_failed),
    )


def _classify_post_write_cancel(
    targets: list[dict[str, Any]],
) -> str:
    """쓰기 증거가 있는 cancel의 목표 상태 — cancelled는 절대 반환하지
    않는다(FR-010: 쓰기 후 cancelled 은폐 금지).

    - 결과 미기록 target만 남은 경우( grant 발급 후 결과 없음) →
      rollback_pending — 쓰기 여부가 불명확하므로 복구 판단이 필요.
    - 전원 보고 + 전원 실패/미검증 → failed.
    - 그 외(일부 성공·일부 실패·일부 미실행 혼합) → partial."""
    if not targets:
        return "rollback_pending"
    reported = [t for t in targets if str(t.get("status") or "") in _TARGET_REPORTED]
    if not reported:
        return "rollback_pending"
    if len(reported) == len(targets) and all(
        str(t.get("status") or "") in ("failed", "unverified") for t in reported
    ):
        return "failed"
    return "partial"


def cancel_operation(
    store: Store,
    *,
    organization_id: str,
    operation_id: str,
    actor_id: str = "",
    actor_type: str = "user",
    request_id: str = "",
    user_reason: str = "",
) -> dict[str, Any]:
    """POST /operations/{id}/cancel 본체 (FR-010, 06 §4.1).

    - planned/scanning/awaiting_approval → cancelled + 미발행 command 회수
      + 미종결 승인 invalidated.
    - applying/verifying → 쓰기 증거가 0이면 cancelled, 있으면
      partial/failed/rollback_pending으로 분류 — 어떤 경로도 쓰기 후
      상태를 cancelled로 기록하지 않는다.
    - 그 외 상태(completed/blocked/failed/partial/rollback_pending/
      rolled_back/cancelled)는 invalid_state — 종결·복구 진행 중 작업의
      재취소는 의미가 없다.

    반환: {"operation", "classification", "commands_cancelled"}."""
    op = get_operation_or_error(store, organization_id, operation_id)
    status = str(op.get("status") or "")
    targets = store.list_operation_targets(
        organization_id, operation_id=str(op.get("id") or ""), limit=500
    )
    commands = _operation_commands(store, organization_id, targets)

    if status in _PRE_WRITE_STATUSES:
        n = _cancel_inflight_commands(
            store,
            organization_id=organization_id,
            commands=commands,
            actor_id=actor_id,
            reason="pre_write_cancel",
        ).cancelled
        # 승인 원장도 정리 — cancelled 작업의 pending/approved 승인이
        # 나중에 다른 경로로 쓰기에 쓰이지 않게 한다(승인 CAS는
        # decision='pending' 조건이라 동시 결정과 직렬화된다).
        from .. import approvals as approval_svc  # 지연 import — 순환 방지

        approval_svc.invalidate_approvals_for_operation(
            store,
            organization_id=organization_id,
            operation_id=str(op.get("id") or ""),
            actor_id=actor_id or "cancel",
        )
        updated = transition_operation(
            store,
            op,
            "cancelled",
            audit_action="operation_cancelled",
            actor_type=actor_type,
            actor_id=actor_id or "operator",
            reason="pre_write_cancel",
            request_id=request_id,
            details={
                "commands_cancelled": n,
                "user_reason": user_reason,
            },
        )
        return {
            "operation": updated,
            "classification": "cancelled",
            "commands_cancelled": n,
        }

    if status in _WRITE_PHASE_STATUSES:
        # 증거 스냅샷·command 회수·상태 전이를 하나의 즉시 tx로 묶는다 —
        # 읽기와 cancelled CAS 사이에 커밋된 results가 'cancelled인데
        # target succeeded' 모순을 만들지 않게 tx 안에서 대상을 다시
        # 읽고 분류한다(BEGIN IMMEDIATE로 writers를 직렬화).
        # 잠금 순서는 command→grant→operation — results.submit_results의
        # tx(command→target→grant→operation)와 같은 순서를 따라 PG
        # 다중 인스턴스 deadlock을 피한다. 잔여 경합은 40P01을 409로 변환.
        try:
            with store.tx(immediate=True):
                targets = store.list_operation_targets(
                    organization_id, operation_id=str(op.get("id") or ""), limit=500
                )
                commands = _operation_commands(store, organization_id, targets)
                zero_writes = not _has_write_evidence(store, organization_id, targets, commands)
                cancel_result = _cancel_inflight_commands(
                    store,
                    organization_id=organization_id,
                    commands=commands,
                    actor_id=actor_id,
                    reason="post_write_cancel",
                )
                n = cancel_result.cancelled
                # 증거는 command CAS 이후에 항상 재조회한다 — 첫 스냅샷은
                # 행 잠금 전에 읽은 것이라, CAS 성공/실패와 무관하게 사이에
                # 커밋된 grant INSERT·results를 놓칠 수 있다. command CAS가
                # 행 잠금을 잡은 뒤의 재조회는 그 이전 커밋을 보고 이후
                # 시도는 FOR UPDATE/UPDATE 대기로 직렬화된다.
                targets = store.list_operation_targets(
                    organization_id,
                    operation_id=str(op.get("id") or ""),
                    limit=500,
                )
                commands = _operation_commands(store, organization_id, targets)
                zero_writes = not _has_write_evidence(store, organization_id, targets, commands)
                if zero_writes:
                    # 쓰기 0건이 증명된 applying/verifying — cancelled 허용.
                    # (grant 미발급·결과 미기록·완료 command 없음)
                    updated = transition_operation(
                        store,
                        op,
                        "cancelled",
                        audit_action="operation_cancelled",
                        actor_type=actor_type,
                        actor_id=actor_id or "operator",
                        reason="zero_write_cancel",
                        request_id=request_id,
                        details={
                            "commands_cancelled": n,
                            "user_reason": user_reason,
                        },
                    )
                    return {
                        "operation": updated,
                        "classification": "cancelled",
                        "commands_cancelled": n,
                    }
                classification = _classify_post_write_cancel(targets)
                updated = transition_operation(
                    store,
                    op,
                    classification,
                    audit_action="operation_cancel_classified",
                    actor_type=actor_type,
                    actor_id=actor_id or "operator",
                    reason="post_write_cancel",
                    request_id=request_id,
                    details={
                        "classification": classification,
                        "commands_cancelled": n,
                        "user_reason": user_reason,
                    },
                )
                return {
                    "operation": updated,
                    "classification": classification,
                    "commands_cancelled": n,
                }
        except Exception as e:
            if is_lock_contention_error(e):
                # PG deadlock·SQLite busy — tx는 이미 롤백됐다. 409로
                # 변환해 클라이언트 재시도에 맡긴다(상태는 미변경).
                raise OperationError(
                    "version_conflict",
                    "concurrent modification deadlock — retry the cancel",
                ) from e
            raise

    raise OperationError(
        "invalid_state",
        f"operation in status={status} cannot be cancelled",
    )


def retry_operation(
    store: Store,
    *,
    organization_id: str,
    operation_id: str,
    created_by: str = "",
    actor_type: str = "",
    request_id: str = "",
) -> dict[str, Any]:
    """실패·중단 작업의 재시도 — parent_operation_id를 가진 새 planned
    operation 생성 (07 §6 '재시도는 새 ID', spec US2 AC-7, IT-015).

    - 원 작업은 terminal/blocked/partial/cancelled 상태여야 한다 —
      진행 중(completed 제외 적용 단계) 작업의 재시도는 invalid_state.
    - 원 작업의 pending/approved 승인은 invalidated — 이전 승인이 새
      계획에 재사용되지 않는다(FR-003).
    - 원 작업의 행·targets·commands·감사 기록은 변경하지 않는다
      (종료 기록 불변).
    - 새 operation은 동일 action·asset_version·대상·스냅샷으로 planned
      부터 다시 시작한다 — 스캔·승인·apply 전 과정을 재거친다.

    반환: create_operation과 같은 {"operation", "targets"} +
    "parent_operation_id"."""
    op = get_operation_or_error(store, organization_id, operation_id)
    status = str(op.get("status") or "")
    if status not in _RETRYABLE_STATUSES:
        raise OperationError(
            "invalid_state",
            f"operation in status={status} cannot be retried",
        )
    old_targets = store.list_operation_targets(
        organization_id, operation_id=str(op.get("id") or ""), limit=500
    )
    if not old_targets:
        raise OperationError("invalid_state", "operation has no targets to retry")
    snapshot_id = str(old_targets[0].get("expected_snapshot_id") or "")
    target_specs = [
        {
            "machine_id": t.get("machine_id"),
            "client_id": t.get("client_id"),
            "project_id": t.get("project_id"),
            "scope": t.get("scope"),
        }
        for t in old_targets
    ]
    # 기존 승인은 새 계획이 생기기 전에 무효화 — 실패 작업의 승인이
    # 재시도된 계획에 잘못 결합되지 않게 한다.
    from .. import approvals as approval_svc  # 지연 import — 순환 방지

    invalidated = approval_svc.invalidate_approvals_for_operation(
        store,
        organization_id=organization_id,
        operation_id=str(op.get("id") or ""),
        actor_id=created_by or "retry",
    )
    result = create_operation(
        store,
        organization_id=organization_id,
        action=str(op.get("action") or ""),
        asset_version_id=str(op.get("asset_version_id") or ""),
        expected_snapshot_id=snapshot_id,
        targets=target_specs,
        created_by=created_by or str(op.get("created_by") or ""),
        merge_proposal_id=str(op.get("merge_proposal_id") or ""),
        parent_operation_id=str(op.get("id") or ""),
    )
    store.audit(
        organization_id,
        actor_type or ("user" if created_by else "system"),
        created_by or "retry",
        "operation_retried",
        {
            "operation_id": result["operation"].get("id"),
            "parent_operation_id": op.get("id"),
            "parent_status": status,
            "invalidated_approvals": invalidated,
            "plan_hash": result["operation"].get("plan_hash"),
            "target_count": len(result.get("targets") or []),
            "request_id": request_id,
        },
        decision="planned",
        operation_id=str(result["operation"].get("id") or "") or None,
        request_id=request_id,
    )
    return result
