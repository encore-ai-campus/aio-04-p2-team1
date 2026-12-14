"""operations 라우터 공용 헬퍼 — operations 패키지 내부 전용.

JSON 직렬화(_operation_json/_target_json/_command_json/_scan_brief),
서비스 예외→HTTP 매핑(_op_error/_approval_error/_dispatch_error/
_recovery_error), 본문 파싱·Idempotency-Key 가드(_parse_body/
_begin_guard), 목록 항목 조합(_operation_list_item).
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from ....services.approvals import ApprovalError
from ....services.dispatch import DispatchError
from ....services.operations import OperationError
from ....services.recovery import RecoveryError
from ...deps import principal_id
from ...idempotency import IdempotencyGuard


def _json_obj_field(raw: Any) -> Any:
    """store JSON TEXT 컬럼 → 파싱값. 파싱 실패는 원문 대신 None."""
    if raw is None or isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _operation_json(row: dict[str, Any]) -> dict[str, Any]:
    # DEFER(계약 편차): nullable 계약 필드를 ""로 반환한다 — NULL과
    # 빈 문자열 구분이 필요한 클라이언트는 후속 스펙에서 조정(리뷰 지적).
    return {
        "id": row.get("id"),
        "organization_id": row.get("organization_id") or "",
        "action": row.get("action") or "",
        "asset_version_id": row.get("asset_version_id") or "",
        "merge_proposal_id": row.get("merge_proposal_id") or "",
        "parent_operation_id": row.get("parent_operation_id") or "",
        "plan_hash": row.get("plan_hash") or "",
        "status": row.get("status") or "",
        "version": row.get("version"),
        "created_by": row.get("created_by") or "",
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _target_json(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "operation_id": row.get("operation_id") or "",
        "machine_id": row.get("machine_id") or "",
        "client_id": row.get("client_id") or "",
        "project_id": row.get("project_id") or "",
        "scope": row.get("scope") or "",
        "expected_snapshot_id": row.get("expected_snapshot_id") or "",
        "expected_configuration_hash": row.get("expected_configuration_hash") or "",
        "status": row.get("status") or "",
        "before_ref": row.get("before_ref") or "",
        "after_ref": row.get("after_ref") or "",
        "result": _json_obj_field(row.get("result")),
        "created_at": row.get("created_at"),
    }


def _scan_brief(store: Any, organization_id: str, asset_version_id: str) -> dict[str, Any] | None:
    """계획 자산 버전의 최신 스캔 요약 — GET /operations/{id}의 '검사'
    자리. 스캔 행이 없으면 None(미검사를 안전으로 위장하지 않는다)."""
    if not asset_version_id:
        return None
    rows = store.list_scan_reports(organization_id, asset_version_id=asset_version_id, limit=1)
    if not rows:
        return None
    row = rows[0]
    return {
        "id": row.get("id"),
        "status": row.get("status") or "",
        "risk": row.get("risk") or "",
        "completeness": row.get("completeness") or "",
        "rule_version": row.get("rule_version") or "",
        "created_at": row.get("created_at"),
    }


def _op_error(request: Request, ctx: Any, exc: OperationError) -> JSONResponse:
    if exc.reason == "not_found":
        return ctx.err(404, "not_found", str(exc), request)
    if exc.reason in (
        "invalid_state",
        "version_conflict",
        "proposal_not_ready",
        "proposal_blocked",
        "shared_dependency",
    ):
        return ctx.err(409, exc.reason, str(exc), request)
    return ctx.err(422, "validation_failed", str(exc), request)


def _approval_error(request: Request, ctx: Any, exc: ApprovalError) -> JSONResponse:
    if exc.reason == "not_found":
        return ctx.err(404, "not_found", str(exc), request)
    if exc.reason == "validation_failed":
        return ctx.err(422, "validation_failed", str(exc), request)
    return ctx.err(409, exc.reason, str(exc), request)


def _dispatch_error(request: Request, ctx: Any, exc: DispatchError) -> JSONResponse:
    if exc.reason == "skill_registration_blocked":
        return ctx.err(403, exc.reason, str(exc), request, details=exc.details or None)
    if exc.reason == "not_found":
        return ctx.err(404, "not_found", str(exc), request)
    if exc.reason == "validation_failed":
        return ctx.err(422, "validation_failed", str(exc), request)
    # invalid_state·version_conflict·approval_*·plan_hash_mismatch·
    # configuration_drift·scope_changed·unsupported_capability·
    # connector_revoked·recovery_epoch_mismatch 등 — 모두 409 계약.
    return ctx.err(409, exc.reason, str(exc), request, details=exc.details or None)


def _recovery_error(request: Request, ctx: Any, exc: RecoveryError) -> JSONResponse:
    if exc.reason == "not_found":
        return ctx.err(404, "not_found", str(exc), request)
    if exc.reason == "validation_failed":
        return ctx.err(422, "validation_failed", str(exc), request, details=exc.details or None)
    if exc.reason == "artifact_unavailable":
        return ctx.err(503, exc.reason, str(exc), request, details=exc.details or None)
    # invalid_state·version_conflict·approval_*·plan_hash_mismatch·
    # restore_impossible·recovery_epoch_mismatch·scope_changed·
    # unsupported_capability·connector_revoked·approval_expired 등 — 409.
    return ctx.err(409, exc.reason, str(exc), request, details=exc.details or None)


def _command_json(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "operation_target_id": row.get("operation_target_id") or "",
        "connector_id": row.get("connector_id") or "",
        "action": row.get("action") or "",
        "payload_hash": row.get("payload_hash") or "",
        "status": row.get("status") or "",
        "fencing_token": row.get("fencing_token"),
        "recovery_epoch": row.get("recovery_epoch"),
        "lease_owner": row.get("lease_owner"),
        "lease_until": row.get("lease_until"),
        "result_ref": row.get("result_ref") or "",
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _parse_body(
    request: Request, body: bytes, ctx: Any
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    try:
        payload = json.loads(body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, ctx.err(
            422, "validation_failed", "request body must be a JSON object", request
        )
    if not isinstance(payload, dict):
        return None, ctx.err(
            422, "validation_failed", "request body must be a JSON object", request
        )
    return payload, None


def _begin_guard(request: Request, store: Any, scope: Any, body: bytes) -> Any:
    return IdempotencyGuard.begin(
        request,
        store,
        principal_id=principal_id(scope),
        route=f"{request.method} {request.url.path}",
        body=body,
    )


def _operation_list_item(
    row: dict[str, Any], targets_by_op: dict[str, list[dict[str, Any]]]
) -> dict[str, Any]:
    """목록 항목 — 계획 필드 + 파생 expected_snapshot_id(모든 target이
    같은 스냅샷을 공유하므로 첫 target 값)와 target_count."""
    item = _operation_json(row)
    targets = targets_by_op.get(str(row.get("id") or ""), [])
    item["expected_snapshot_id"] = (
        str(targets[0].get("expected_snapshot_id") or "") if targets else ""
    )
    item["target_count"] = len(targets)
    return item
