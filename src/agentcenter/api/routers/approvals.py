"""approvals 라우터 — 승인 결정 (06_API §4.1, spec 003 US1, FR-003).

- POST /api/v1/approvals/{approval_id}/decisions — approver+ +
  Idempotency-Key, body {decision: approve|reject, plan_hash,
  expected_version} → 200 승인 행. 결정은 pending→approved/rejected CAS로
  직렬화되고, plan_hash·expected_version 불일치는 409로 거부한다.
  reject 결정은 operation을 blocked로 내린다(서비스 계층).

권한: 결정은 approver 이상(viewer는 불가 — 승인 행위는 operator가 아닌
approver 역할의 영역). 다른 조직의 approval_id는 404로 존재를 숨긴다.
감사는 services.audit.record로 request_id를 포함해 남기고, 요청자
(requested_by)·결정자(decided_by)를 details로 분리 기록한다(FR-014,
IT-021 actor separation).
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ...services import audit as audit_svc
from ...services.approvals import ApprovalError, approval_to_json, record_decision
from ..deps import principal_id, require_org
from ..idempotency import IdempotencyGuard


def _approval_error(request: Request, ctx: Any, exc: ApprovalError) -> JSONResponse:
    if exc.reason == "not_found":
        return ctx.err(404, "not_found", str(exc), request)
    if exc.reason == "validation_failed":
        return ctx.err(422, "validation_failed", str(exc), request)
    # plan_hash_mismatch·version_conflict·approval_expired·
    # approval_invalid·approval_decided는 모두 동시성·정책 충돌 — 409.
    return ctx.err(409, exc.reason, str(exc), request)


def register(app: FastAPI, ctx: Any) -> None:
    @app.post("/api/v1/approvals/{approval_id}/decisions")
    async def decide_approval(approval_id: str, request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="approver")
        if denied is not None:
            return denied
        assert scope is not None
        body = await request.body()
        guard = IdempotencyGuard.begin(
            request,
            store,
            principal_id=principal_id(scope),
            route=f"{request.method} {request.url.path}",
            body=body,
        )
        if isinstance(guard, JSONResponse):
            return guard
        if guard.replay_response is not None:
            return guard.replay_response
        try:
            payload = json.loads(body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            guard.release()
            return ctx.err(
                422, "validation_failed", "request body must be a JSON object", request
            )
        if not isinstance(payload, dict):
            guard.release()
            return ctx.err(
                422, "validation_failed", "request body must be a JSON object", request
            )
        decision = str(payload.get("decision") or "").strip()
        if decision not in ("approve", "reject"):
            guard.release()
            return ctx.err(
                422,
                "validation_failed",
                "decision must be 'approve' or 'reject'",
                request,
                details={"field": "decision"},
            )
        plan_hash = str(payload.get("plan_hash") or "").strip()
        if not plan_hash:
            guard.release()
            return ctx.err(
                422,
                "validation_failed",
                "plan_hash is required",
                request,
                details={"field": "plan_hash"},
            )
        expected_version = payload.get("expected_version")
        if expected_version is None:
            guard.release()
            return ctx.err(
                422,
                "validation_failed",
                "expected_version is required",
                request,
                details={"field": "expected_version"},
            )
        try:
            expected_version = int(expected_version)
        except (TypeError, ValueError):
            guard.release()
            return ctx.err(
                422,
                "validation_failed",
                "expected_version must be an integer",
                request,
                details={"field": "expected_version"},
            )
        reason = payload.get("reason")
        if reason is not None and not isinstance(reason, str):
            guard.release()
            return ctx.err(
                422,
                "validation_failed",
                "reason must be a string",
                request,
                details={"field": "reason"},
            )
        reason = (reason or "").strip()[:500] or None
        try:
            updated = record_decision(
                store,
                organization_id=scope.org_id,
                approval_id=approval_id,
                decision=decision,
                decided_by=principal_id(scope),
                plan_hash=plan_hash,
                expected_version=expected_version,
            )
        except ApprovalError as e:
            # claim만 된 pending 행을 해제 — 같은 키 재시도가 409로 막히지 않게.
            guard.release()
            return _approval_error(request, ctx, e)
        resp = approval_to_json(updated)
        # actor separation — 요청자(requested_by)와 결정자(decided_by)를
        # 분리해 기록한다. 서비스 record()가 request_id·비밀 마스킹을 처리.
        audit_svc.record(
            store,
            request,
            "approval_decided",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            decision=str(updated.get("decision") or ""),
            details={
                "approval_id": approval_id,
                "operation_id": updated.get("operation_id"),
                "purpose": updated.get("purpose"),
                "plan_hash": updated.get("plan_hash"),
                "expected_version": updated.get("expected_version"),
                "requested_by": updated.get("requested_by"),
                "decided_by": updated.get("decided_by"),
                "decision_reason": reason,
            },
            operation_id=str(updated.get("operation_id") or "") or None,
        )
        guard.store_response(status=200, payload=resp, resource_id=approval_id)
        return resp
