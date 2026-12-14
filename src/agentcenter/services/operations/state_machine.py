"""operations 상태 기계 — 상태 enum 정본·허용 전이 표·version CAS 전이.

04 §1.1 / FR-002 — 변경 상태 기계의 허용 전이 표.
planned→scanning→awaiting_approval→applying→verifying→completed가 정상
경로이고, 분기는 blocked/failed/cancelled/partial/rollback_pending/
rolled_back이다. 표에 없는 전이는 invalid_state로 거부한다 —
completed·rolled_back·cancelled는 종결 상태(재시도는 parent_operation_id를
가진 새 operation, 07 §6). rollback_pending→rolled_back 외 복구 분기는
spec 003 US2 범위지만 허용 전이 자체는 상태 기계 계약에 포함한다."""

from __future__ import annotations

from typing import Any

from ...store.db import Store
from .common import OperationError

# 07_DB §6 / 04 §1.1 — 변경 상태 enum 정본.
OPERATION_STATUSES = frozenset(
    {
        "planned",
        "scanning",
        "awaiting_approval",
        "applying",
        "verifying",
        "completed",
        "blocked",
        "failed",
        "rollback_pending",
        "rolled_back",
        "partial",
        "cancelled",
    }
)

OPERATION_TRANSITIONS: dict[str, frozenset[str]] = {
    "planned": frozenset({"scanning", "blocked", "cancelled"}),
    "scanning": frozenset({"awaiting_approval", "blocked", "failed", "cancelled"}),
    "awaiting_approval": frozenset({"applying", "blocked", "cancelled"}),
    # applying/verifying의 cancelled·rollback_pending은 US2 cancel이
    # '쓰기 0건이 증명된' 경우에만 cancelled를, 쓰기 증거가 있으나 결과가
    # 불명확한 경우에만 rollback_pending을 선택한다 — transition 표는
    # 허용 가능성만 열어두고 evidence 판정은 cancel_operation이 수행한다
    # (FR-010: 쓰기 후 cancelled 은폐 금지).
    "applying": frozenset(
        {"verifying", "partial", "failed", "blocked", "cancelled", "rollback_pending"}
    ),
    "verifying": frozenset(
        {"completed", "partial", "failed", "blocked", "cancelled", "rollback_pending"}
    ),
    "completed": frozenset(),
    "blocked": frozenset(),
    # failed는 적용 경로의 종결이지만 복구(rollback prepare)가 failed→
    # rollback_pending을 요구한다(06 §4.1, spec US2 AC-3).
    "failed": frozenset({"rollback_pending"}),
    "partial": frozenset({"rollback_pending"}),
    "rollback_pending": frozenset({"rolled_back", "failed", "partial"}),
    "rolled_back": frozenset(),
    "cancelled": frozenset(),
}


def transition_operation(
    store: Store,
    operation: dict[str, Any],
    to_status: str,
    *,
    audit_action: str = "",
    actor_type: str = "system",
    actor_id: str = "",
    decision: str = "",
    reason: str = "",
    request_id: str = "",
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """OPERATION_TRANSITIONS 허용 표 + version CAS 상태 전이.

    - 현재 상태가 표에 없거나 to_status가 허용 집합 밖이면
      OperationError("invalid_state") — 임의 상태 기록을 차단한다.
    - CAS는 store.update_change_operation_status(expected_version=현재
      version) — 동시 전이는 version_conflict로 실패한다.
    - 같은 상태로의 전이는 버전 증가 없이 현재 행을 그대로 반환한다
      (멱등 재진입 — 호출부가 중복 처리를 결정).
    - audit_action이 주어지면 전이와 같은 흐름에서 store.audit를 남긴다
      (별도 tx — 감사 실패가 전이를 되돌리지는 않되, 호출부는 audit을
      전이 전에 기록하고 싶으면 직접 store.audit를 사용할 것)."""
    current = str(operation.get("status") or "")
    target = str(to_status or "")
    if target == current:
        return operation
    if target not in OPERATION_TRANSITIONS.get(current, frozenset()):
        raise OperationError(
            "invalid_state",
            f"operation transition {current} -> {target} is not allowed",
        )
    updated = store.update_change_operation_status(
        str(operation.get("id") or ""),
        expected_version=int(operation.get("version") or 0),
        status=target,
    )
    if updated is None:
        raise OperationError("version_conflict", "operation was modified concurrently")
    if audit_action:
        store.audit(
            str(updated.get("organization_id") or operation.get("organization_id") or ""),
            actor_type,
            actor_id,
            audit_action,
            {
                "operation_id": updated.get("id"),
                "from_status": current,
                "to_status": target,
                "plan_hash": updated.get("plan_hash") or "",
                **(details or {}),
            },
            decision=decision or target,
            reason=reason,
            operation_id=str(updated.get("id") or "") or None,
            request_id=request_id,
        )
    return updated


def try_transition_operation(
    store: Store,
    operation: dict[str, Any],
    to_status: str,
    **kwargs: Any,
) -> dict[str, Any] | None:
    """transition_operation의 비차단 변형 — 허용되지 않은 전이·CAS 충돌이면
    None을 반환하고 원래 행을 유지한다. apply 실패 경로처럼 '전이 가능하면
    blocked로 내리고, 아니면 현 상태 유지'가 필요한 곳에서 사용한다."""
    try:
        return transition_operation(store, operation, to_status, **kwargs)
    except OperationError:
        return None
