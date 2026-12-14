# mypy: disable-error-code="attr-defined"
"""승인 원장 서비스 — pending 승인 생성·결정 CAS·만료·무효화 (spec 003 US1).

계약 (06_API §4.1, 07_DB §6, FR-003/FR-005):
- request_approval: awaiting_approval 상태의 operation에 대해 purpose·
  plan_hash·expected_version·scope_snapshot·expires_at(기본
  settings.approval_ttl_hours)을 결합한 pending 승인을 만든다. 동일
  operation+purpose+plan_hash의 미만료 pending 승인이 이미 있으면 새 행을
  만들지 않고 기존 행을 반환한다(중복 승인 요청 수렴).
- record_decision: {decision: approve|reject, plan_hash, expected_version}
  를 검증한 뒤 store.update_approval_decision의 pending→결정 CAS로 원자
  전이한다. plan_hash 불일치·expected_version 불일치는 결정하지 않고
  409 계열 오류로 거부한다. reject 결정 시 operation은 awaiting_approval→
  blocked로 내린다(거부·만료는 blocked, 04 §1.1).
- invalidate_approvals_for_operation: 계획 변경·drift 감지 시 pending·
  approved 승인을 invalidated로 전이한다(07 §6 — 승인 이후 계획 변경은
  승인을 무효화하고 새 planned 작업으로 진행).
- 만료는 두 경로로 처리한다: expire_stale_approvals가 pending 행을
  스윕하고, apply 시점에는 approved 행의 expires_at도 직접 검사한다
  (approved는 pending 스윕 대상이 아니므로 사용 시점 판정이 필요).
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from ..store.db import Store
from ..store.util import _iso, _now
from .operations import (
    OperationError,
    get_operation_or_error,
    try_transition_operation,
)

# 07 §6 / 06 §4.1 — 승인 purpose·decision enum 정본.
APPROVAL_PURPOSES = frozenset({"apply", "rollback"})
APPROVAL_DECISIONS = frozenset({"approved", "rejected", "expired", "invalidated"})

# 요청 decision(approve/reject) → 저장 decision(approved/rejected).
_REQUEST_TO_DECISION = {"approve": "approved", "reject": "rejected"}

# purpose별 승인을 요청할 수 있는 operation 상태 — apply는 스캔 평가를
# 통과한 awaiting_approval에서만. rollback 항목은 상태 기계 계약 문서화
# 용도일 뿐 request_approval에서는 purpose=rollback을 거부한다(아래
# 함수 docstring 참조) — 실제 rollback 승인은 prepare_rollback이
# store.create_approval로 직접 생성한다.
_APPROVAL_REQUESTABLE: dict[str, frozenset[str]] = {
    "apply": frozenset({"awaiting_approval"}),
    "rollback": frozenset(
        {"awaiting_approval", "applying", "partial", "failed", "rollback_pending"}
    ),
}


class ApprovalError(Exception):
    """approvals 도메인 실패 — reason이 호출부의 오류 분류·로그 코드다.

    reason: validation_failed | not_found | invalid_state |
    version_conflict | plan_hash_mismatch | approval_expired |
    approval_invalid | approval_decided"""

    def __init__(self, reason: str, message: str = "") -> None:
        self.reason = reason
        super().__init__(message or reason)


def _parse_json_obj(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            v = json.loads(raw)
            return v if isinstance(v, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def approval_is_expired(approval: dict[str, Any], *, now_iso: str | None = None) -> bool:
    """expires_at <= now 판정 — expires_at이 비어 있으면 만료 없음."""
    exp = str(approval.get("expires_at") or "")
    if not exp:
        return False
    return exp <= (now_iso or _iso(_now()) or "")


def get_approval_or_error(
    store: Store, organization_id: str, approval_id: str
) -> dict[str, Any]:
    """조직 스코프 승인 조회 — 없거나 다른 조직이면 not_found(존재 비공개)."""
    approval = store.get_approval(approval_id)
    if approval is None or str(approval.get("organization_id") or "") != organization_id:
        raise ApprovalError("not_found", "approval not found")
    return approval


def build_scope_snapshot(
    store: Store,
    operation: dict[str, Any],
    targets: list[dict[str, Any]],
) -> dict[str, Any]:
    """승인에 결합하는 scope 스냅샷 — 대상·권한·scope·asset hash·예상 구성.

    FR-003: 승인은 plan_hash 외에 대상·권한·적용 범위·asset hash·예상
    구성을 포함한다. apply 시점 재검증(dispatch)이 이 스냅샷과 현재
    상태를 비교할 수 있도록 결정적 JSON으로 저장한다."""
    version_id = str(operation.get("asset_version_id") or "")
    content_hash = ""
    asset_type = ""
    version = store.get_asset_version(version_id) if version_id else None
    if version is not None:
        content_hash = str(version.get("content_hash") or "")
        asset = store.get_asset(str(version.get("asset_id") or ""))
        asset_type = str((asset or {}).get("asset_type") or "")
    return {
        "action": str(operation.get("action") or ""),
        "asset_version_id": version_id,
        "asset_type": asset_type,
        "content_hash": content_hash,
        "plan_hash": str(operation.get("plan_hash") or ""),
        "targets": [
            {
                "id": str(t.get("id") or ""),
                "machine_id": str(t.get("machine_id") or ""),
                "client_id": str(t.get("client_id") or ""),
                "project_id": str(t.get("project_id") or ""),
                "scope": str(t.get("scope") or ""),
                "expected_snapshot_id": str(t.get("expected_snapshot_id") or ""),
                "expected_configuration_hash": str(t.get("expected_configuration_hash") or ""),
            }
            for t in targets
        ],
    }


def request_approval(
    store: Store,
    settings: Any,
    *,
    organization_id: str,
    operation_id: str,
    purpose: str = "apply",
    requested_by: str = "",
) -> tuple[dict[str, Any], bool]:
    """POST /operations/{id}/approval-requests 본체.

    반환: (approval 행, created 여부). 이미 동일 조건의 미만료 pending
    승인이 있으면 (기존 행, False) — 재요청이 중복 pending을 만들지 않는다.
    실패는 ApprovalError.

    이 함수는 POST /operations/{id}/approval-requests 본체 전용이다 —
    purpose=rollback은 거부한다(validation_failed → 422). rollback 승인은
    services.recovery.prepare_rollback이 rollback_plan_hash에 결합해
    store.create_approval로 직접 생성하는 전용 경로다. 이 경로로
    purpose=rollback을 허용하면 승인이 operation의 apply plan_hash에
    결합돼 authorize-write가 요구하는 rollback_plan_hash와 영원히
    불일치하는 승인 오염이 된다(계약 리뷰 N7)."""
    purpose = str(purpose or "apply").strip()
    if purpose not in APPROVAL_PURPOSES:
        raise ApprovalError(
            "validation_failed", f"purpose must be one of {sorted(APPROVAL_PURPOSES)}"
        )
    if purpose == "rollback":
        # rollback 승인은 prepare_rollback의 전용 경로(store.create_approval
        # 직접 호출)만이 rollback_plan_hash에 올바르게 결합한다 — 이
        # 함수는 operation의 apply plan_hash에 결합하므로 rollback 승인을
        # 만들 수 없다.
        raise ApprovalError(
            "validation_failed",
            "purpose=rollback approvals are created by the rollback prepare path",
        )
    # 만료 스윕 — 판정 전에 stale pending을 expired로 정리한다.
    store.expire_stale_approvals(organization_id=organization_id)
    try:
        op = get_operation_or_error(store, organization_id, operation_id)
    except OperationError as e:
        # OperationError.reason(not_found/invalid_state 등)은
        # ApprovalError.reason과 같은 코드 체계 — 호출부는 ApprovalError만
        # 잡으므로 여기서 변환한다.
        raise ApprovalError(e.reason, str(e)) from e
    allowed = _APPROVAL_REQUESTABLE.get(purpose, frozenset())
    if str(op.get("status") or "") not in allowed:
        raise ApprovalError(
            "invalid_state",
            f"approval request for purpose={purpose} requires status in "
            f"{sorted(allowed)}, got {op.get('status')}",
        )
    plan_hash = str(op.get("plan_hash") or "")
    # 동일 purpose·plan_hash의 생존 pending 승인은 재사용 — 같은 계획에
    # 대한 승인 요청이 둘 이상 pending으로 갈라지지 않게 한다.
    for row in store.list_approvals(
        organization_id, operation_id=str(op.get("id") or ""), decision="pending", limit=100
    ):
        if (
            str(row.get("purpose") or "") == purpose
            and str(row.get("plan_hash") or "") == plan_hash
            and not approval_is_expired(row)
        ):
            return row, False
    try:
        ttl_hours = int(getattr(settings, "approval_ttl_hours", 24) or 24)
    except (TypeError, ValueError):
        ttl_hours = 24
    expires_at = _iso(_now() + timedelta(hours=max(1, ttl_hours))) or ""
    targets = store.list_operation_targets(
        organization_id, operation_id=str(op.get("id") or ""), limit=500
    )
    snapshot = build_scope_snapshot(store, op, targets)
    approval = store.create_approval(
        organization_id=organization_id,
        operation_id=str(op.get("id") or ""),
        purpose=purpose,
        plan_hash=plan_hash,
        expected_version=int(op.get("version") or 0),
        requested_by=requested_by,
        expires_at=expires_at,
        scope_snapshot=snapshot,
    )
    return approval, True


def _block_operation_quietly(
    store: Store, operation: dict[str, Any] | None, *, reason: str
) -> None:
    """거부·만료된 승인의 작업을 blocked로 — 전이 불가 상태면 유지."""
    if operation is None:
        return
    try_transition_operation(
        store,
        operation,
        "blocked",
        audit_action="operation_blocked",
        actor_type="system",
        actor_id="approvals",
        reason=reason,
        details={"approval_reason": reason},
    )


def record_decision(
    store: Store,
    *,
    organization_id: str,
    approval_id: str,
    decision: str,
    decided_by: str,
    plan_hash: str = "",
    expected_version: int | None = None,
) -> dict[str, Any]:
    """POST /approvals/{id}/decisions 본체 — 결정 CAS + 연동 전이.

    decision은 'approve'|'reject'(저장값 approved|rejected로 변환).
    plan_hash·expected_version이 승인에 결합된 값과 다르면 결정하지 않고
    거부한다 — 승인은 '본 계획에 대한 결정'만 유효하다(FR-003).

    반환: 갱신된 approval 행."""
    decision = str(decision or "").strip()
    mapped = _REQUEST_TO_DECISION.get(decision)
    if mapped is None:
        raise ApprovalError(
            "validation_failed", "decision must be 'approve' or 'reject'"
        )
    approval = get_approval_or_error(store, organization_id, approval_id)
    # 이미 결정된 승인은 어떤 결정도 받지 않는다 — 동일 결정의 재시도는
    # 라우트의 Idempotency-Key 재생이 처리하고, 다른 키의 재결정은 409.
    current = str(approval.get("decision") or "")
    if current != "pending":
        raise ApprovalError(
            "approval_decided",
            f"approval already decided: {current}",
        )
    bound_hash = str(approval.get("plan_hash") or "")
    given_hash = str(plan_hash or "").strip()
    if bound_hash and given_hash != bound_hash:
        raise ApprovalError(
            "plan_hash_mismatch",
            "plan_hash does not match the approved plan",
        )
    if expected_version is not None:
        try:
            given_ver = int(expected_version)
        except (TypeError, ValueError):
            raise ApprovalError(
                "validation_failed", "expected_version must be an integer"
            ) from None
        if given_ver != int(approval.get("expected_version") or 0):
            raise ApprovalError(
                "version_conflict",
                "expected_version does not match the approval's bound version",
            )
    # 만료 판정 — pending 스윕을 거치지 않은 경로(직접 호출)에서도
    # 결정 시점에 만료를 강제한다. 만료 전이는 결정 CAS와 같은 규칙.
    if approval_is_expired(approval):
        store.update_approval_decision(
            approval_id,
            decision="expired",
            decided_by="system",
            expected_decision="pending",
        )
        operation = store.get_change_operation(str(approval.get("operation_id") or ""))
        _block_operation_quietly(store, operation, reason="approval_expired")
        raise ApprovalError("approval_expired", "approval has expired")
    updated = store.update_approval_decision(
        approval_id,
        decision=mapped,
        decided_by=decided_by,
        expected_decision="pending",
    )
    if updated is None:
        # CAS 실패 — 조회 이후 다른 결정이 선점했다. 현재 상태를 다시 읽어
        # 만료 전이인지 일반 충돌인지 구분한다.
        fresh = store.get_approval(approval_id)
        if fresh is not None and str(fresh.get("decision") or "") == "expired":
            raise ApprovalError("approval_expired", "approval has expired")
        raise ApprovalError("approval_decided", "approval was decided concurrently")
    # 거부·만료는 작업 blocked(04 §1.1) — 승인은 awaiting_approval에
    # 머물고 apply만이 applying으로 진행한다. approve는 상태를 바꾸지 않는다.
    if mapped == "rejected":
        operation = store.get_change_operation(str(approval.get("operation_id") or ""))
        _block_operation_quietly(store, operation, reason="approval_rejected")
    return updated


def invalidate_approvals_for_operation(
    store: Store,
    *,
    organization_id: str,
    operation_id: str,
    actor_id: str = "system",
) -> int:
    """계획 변경·drift 시 operation의 미종결 승인(pending/approved)을
    invalidated로 전이 — 07 §6 '승인 이후 계획 변경은 승인을 무효화'.

    각 행은 현재 decision을 expected_decision으로 하는 CAS로 전이하므로
    동시 결정·만료와 직렬화된다. 반환: 무효화된 행 수."""
    count = 0
    for row in store.list_approvals(organization_id, operation_id=operation_id, limit=200):
        current = str(row.get("decision") or "")
        if current not in ("pending", "approved"):
            continue
        done = store.update_approval_decision(
            str(row.get("id") or ""),
            decision="invalidated",
            decided_by=actor_id,
            expected_decision=current,
        )
        if done is not None:
            count += 1
    return count


def find_apply_approval(
    store: Store,
    organization_id: str,
    operation: dict[str, Any],
    *,
    approval_id: str = "",
) -> dict[str, Any] | None:
    """apply에 사용할 승인 조회 — approval_id 지정 또는 최신 approved.

    반환 None은 '사용 가능한 approved apply 승인 없음'. 존재하지만
    부적합한 경우의 세부 판정(purpose/decision/만료/해시)은 호출부
    (dispatch.apply_operation)가 승인 행을 받아 수행한다."""
    op_id = str(operation.get("id") or "")
    plan_hash = str(operation.get("plan_hash") or "")
    if approval_id:
        approval = get_approval_or_error(store, organization_id, approval_id)
        if str(approval.get("operation_id") or "") != op_id:
            raise ApprovalError("approval_invalid", "approval belongs to another operation")
        return approval
    candidates = [
        row
        for row in store.list_approvals(
            organization_id, operation_id=op_id, decision="approved", limit=100
        )
        if str(row.get("purpose") or "") == "apply"
        and str(row.get("plan_hash") or "") == plan_hash
    ]
    if not candidates:
        return None
    # 최신 결정 우선 — list는 created_at DESC라 첫 행이 최신.
    return candidates[0]


def approval_to_json(row: dict[str, Any]) -> dict[str, Any]:
    """approval 행 → API 응답 JSON — scope_snapshot은 저장된 JSON TEXT를
    파싱해 객체로 돌려준다(파싱 실패 시 None — 원문을 새지 않는다)."""
    raw_scope = row.get("scope_snapshot")
    scope: Any = raw_scope
    if isinstance(raw_scope, str) and raw_scope.strip():
        try:
            scope = json.loads(raw_scope)
        except (TypeError, ValueError):
            scope = None
    return {
        "id": row.get("id"),
        "organization_id": row.get("organization_id") or "",
        "operation_id": row.get("operation_id") or "",
        "purpose": row.get("purpose") or "",
        "plan_hash": row.get("plan_hash") or "",
        "expected_version": row.get("expected_version"),
        "decision": row.get("decision") or "",
        "requested_by": row.get("requested_by") or "",
        "decided_by": row.get("decided_by") or "",
        "expires_at": row.get("expires_at") or "",
        "decided_at": row.get("decided_at"),
        "scope_snapshot": scope,
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def scope_snapshot_targets(approval: dict[str, Any]) -> list[dict[str, Any]]:
    """승인 scope_snapshot의 targets 목록 — apply 재검증 입력."""
    snap = _parse_json_obj(approval.get("scope_snapshot"))
    targets = snap.get("targets")
    if not isinstance(targets, list):
        return []
    return [t for t in targets if isinstance(t, dict)]
