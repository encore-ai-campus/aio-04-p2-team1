"""operations 라우터 — 변경 계획 액션 라우트 (06_API §4.1, spec US5).

- POST /api/v1/operations/{id}/scan    — operator+ + Idempotency-Key,
    planned→scanning CAS + 202 {operation_id, job_id, status:"scanning"}.
    완료 시 operation_scan job이 정책 평가해 awaiting_approval/blocked로
    전이한다.
- POST /api/v1/operations/{id}/approval-requests — operator+ +
    Idempotency-Key, awaiting_approval → purpose·plan_hash 결합 pending
    승인 201(동일 조건 생존 pending은 200 재사용).
- POST /api/v1/operations/{id}/apply  — operator+ + Idempotency-Key,
    expected_version 필수. 승인·capability·snapshot·scope·connector를
    재검사한 뒤 단일 tx로 awaiting_approval→applying CAS + commands +
    outbox를 커밋, 202 {status:"applying", commands:[...]}.
- POST /api/v1/operations/{id}/cancel — operator+ + Idempotency-Key.
    쓰기 전 cancelled·미발행 명령 회수, 쓰기 후에는 증거 기반
    partial/failed/rollback_pending 분류(cancelled 은폐 금지, FR-010).
- POST /api/v1/operations/{id}/rollback — operator+ + Idempotency-Key.
    mode=prepare(외부 쓰기 0, 복원 계획 artifact+rollback_plan_hash+
    purpose=rollback pending 승인, 원 작업 rollback_pending) /
    mode=execute(approval_id·plan_hash·expected_version 검증 후 복원
    command 발행, 202 rollback_pending) — 06 §4.1, FR-011.
- POST /api/v1/operations/{id}/retry — operator+ + Idempotency-Key.
    failed/partial/cancelled/blocked 작업의 재시도 — parent_operation_id를
    가진 새 planned operation(201), 원 작업·승인 기록 불변.

CRUD 라우트(POST/GET /operations, GET /operations/{id})는
operations.py에 있다. 패키지 docstring 참조.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ....services import audit as audit_svc
from ....services.approvals import (
    APPROVAL_PURPOSES,
    ApprovalError,
    approval_to_json,
    request_approval,
)
from ....services.dispatch import DispatchError, apply_operation
from ....services.operations import (
    OperationError,
    cancel_operation,
    operation_covered_machine_ids,
    request_scan,
    retry_operation,
)
from ....services.recovery import RecoveryError, execute_rollback, prepare_rollback
from ...deps import principal_id, require_machine_owner_or_operator, require_org
from .common import (
    _approval_error,
    _begin_guard,
    _command_json,
    _dispatch_error,
    _op_error,
    _operation_json,
    _parse_body,
    _recovery_error,
    _target_json,
)


def _existing_operation_owner_guard(
    request: Request, ctx: Any, store: Any, scope: Any, operation_id: str
) -> JSONResponse | None:
    """기존 operation의 현재 target machine 소유권 검사.

    대상이 없거나 operation이 조직에 없으면 여기서 판단하지 않고 기존 서비스의
    not_found/invalid_state 의미를 유지한다. rollback 원본 target도 포함해
    viewer가 다른 사람 머신의 쓰기 결과를 복원 명령으로 바꾸지 못하게 한다."""
    operation = store.get_change_operation(operation_id)
    if operation is None or str(operation.get("organization_id") or "") != scope.org_id:
        return None
    machine_ids = operation_covered_machine_ids(store, scope.org_id, operation_id)
    return require_machine_owner_or_operator(
        request,
        ctx,
        store,
        scope,
        machine_ids,
        operation_id=operation_id,
    )


def register(app: FastAPI, ctx: Any) -> None:
    @app.post("/api/v1/operations/{operation_id}/scan")
    async def scan_operation(operation_id: str, request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="operator")
        if denied is not None:
            return denied
        assert scope is not None
        body = await request.body()
        guard = _begin_guard(request, store, scope, body)
        if isinstance(guard, JSONResponse):
            return guard
        if guard.replay_response is not None:
            return guard.replay_response
        # 본문은 선택 — 스캔 요청은 파라미터를 받지 않는다(계약 §4.1).
        # JSON이 아닌 본문은 무시하지 않고 422로 거부해 클라이언트 오류를
        # 숨기지 않는다.
        if body.strip():
            _, err = _parse_body(request, body, ctx)
            if err is not None:
                guard.release()
                return err
        try:
            result = request_scan(store, organization_id=scope.org_id, operation_id=operation_id)
        except OperationError as e:
            guard.release()
            return _op_error(request, ctx, e)
        operation = result["operation"]
        job = result["job"]
        resp = {
            "operation_id": operation.get("id"),
            "job_id": job.get("id"),
            # 06 §1 비동기 계약 — 202는 resource_id/resource_type/status_url을
            # 포함한다. 스캔 대상 리소스는 operation 자체(전이 결과는
            # GET /operations/{id}의 status로 관측).
            "resource_id": str(operation.get("id") or ""),
            "resource_type": "operation",
            "status_url": f"/api/v1/operations/{operation.get('id')}",
            "status": "scanning",
        }
        ctx._audit(
            request,
            "operation_scan_queued",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={
                "operation_id": operation.get("id"),
                "job_id": job.get("id"),
                "plan_hash": operation.get("plan_hash"),
            },
            operation_id=str(operation.get("id") or "") or None,
        )
        guard.store_response(status=202, payload=resp, resource_id=str(operation.get("id")))
        return JSONResponse(status_code=202, content=resp)

    @app.post("/api/v1/operations/{operation_id}/approval-requests")
    async def request_operation_approval(operation_id: str, request: Request) -> Any:
        """승인 요청 생성 — awaiting_approval 계획에 purpose·plan_hash 결합
        pending 승인(201). 동일 조건의 생존 pending은 재사용(200) —
        중복 승인 요청이 원장에 쌓이지 않는다."""
        store = request.app.state.store
        settings = request.app.state.settings
        scope, denied = require_org(request, ctx, store, min_role="operator")
        if denied is not None:
            return denied
        assert scope is not None
        body = await request.body()
        guard = _begin_guard(request, store, scope, body)
        if isinstance(guard, JSONResponse):
            return guard
        if guard.replay_response is not None:
            return guard.replay_response
        purpose = "apply"
        if body.strip():
            payload, err = _parse_body(request, body, ctx)
            if err is not None:
                guard.release()
                return err
            assert payload is not None
            raw_purpose = str(payload.get("purpose") or "apply").strip()
            if raw_purpose not in APPROVAL_PURPOSES:
                guard.release()
                return ctx.err(
                    422,
                    "validation_failed",
                    f"purpose must be one of {sorted(APPROVAL_PURPOSES)}",
                    request,
                    details={"field": "purpose"},
                )
            purpose = raw_purpose
        try:
            approval, created = request_approval(
                store,
                settings,
                organization_id=scope.org_id,
                operation_id=operation_id,
                purpose=purpose,
                requested_by=principal_id(scope),
            )
        except ApprovalError as e:
            guard.release()
            return _approval_error(request, ctx, e)
        resp = approval_to_json(approval)
        resp["created"] = created
        audit_svc.record(
            store,
            request,
            "approval_requested",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={
                "approval_id": approval.get("id"),
                "operation_id": approval.get("operation_id"),
                "purpose": approval.get("purpose"),
                "plan_hash": approval.get("plan_hash"),
                "expected_version": approval.get("expected_version"),
                "expires_at": approval.get("expires_at"),
                "reused": not created,
            },
            operation_id=str(approval.get("operation_id") or "") or None,
        )
        guard.store_response(
            status=201 if created else 200,
            payload=resp,
            resource_id=str(approval.get("id") or ""),
        )
        return JSONResponse(status_code=201 if created else 200, content=resp)

    @app.post("/api/v1/operations/{operation_id}/apply")
    async def apply_operation_route(operation_id: str, request: Request) -> Any:
        """apply — 유효 승인·capability·snapshot·권한 재검사 후 202 applying.

        body: {approval_id?, plan_hash?, expected_version} — expected_version은
        필수(06 §4.1 'apply 요청은 expected_version을 받는다'). CAS·명령
        원장·outbox는 services.dispatch.apply_operation의 단일 tx에서
        원자 커밋된다(FR-005). viewer는 모든 대상 머신을 현재 소유해야 한다."""
        store = request.app.state.store
        settings = request.app.state.settings
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        denied = _existing_operation_owner_guard(request, ctx, store, scope, operation_id)
        if denied is not None:
            return denied
        body = await request.body()
        guard = _begin_guard(request, store, scope, body)
        if isinstance(guard, JSONResponse):
            return guard
        if guard.replay_response is not None:
            return guard.replay_response
        payload, err = _parse_body(request, body, ctx)
        if err is not None:
            guard.release()
            return err
        assert payload is not None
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
        try:
            result = apply_operation(
                store,
                settings,
                organization_id=scope.org_id,
                operation_id=operation_id,
                expected_version=expected_version,
                approval_id=str(payload.get("approval_id") or ""),
                plan_hash=str(payload.get("plan_hash") or ""),
                actor_id=principal_id(scope),
                request_id=str(getattr(request.state, "request_id", "") or ""),
            )
        except DispatchError as e:
            # 거부된 apply도 감사에 남긴다 — decision=denied + 오류 코드.
            audit_svc.record(
                store,
                request,
                "operation_apply_denied",
                organization_id=scope.org_id,
                actor_type=scope.kind,
                actor_id=principal_id(scope),
                decision="denied",
                reason=e.reason,
                details={
                    "operation_id": operation_id,
                    "approval_id": str(payload.get("approval_id") or ""),
                    "error": str(e),
                    **e.details,
                },
                operation_id=operation_id,
            )
            guard.release()
            return _dispatch_error(request, ctx, e)
        operation = result["operation"]
        approval = result["approval"]
        commands = result["commands"]
        resp = {
            "operation_id": operation.get("id"),
            # 06 §1 비동기 계약 — 202는 resource_id/resource_type/status_url.
            "resource_id": str(operation.get("id") or ""),
            "resource_type": "operation",
            "status_url": f"/api/v1/operations/{operation.get('id')}",
            "status": "applying",
            "approval_id": approval.get("id"),
            "commands": [_command_json(c) for c in commands],
        }
        guard.store_response(status=202, payload=resp, resource_id=str(operation.get("id")))
        return JSONResponse(status_code=202, content=resp)

    @app.post("/api/v1/operations/{operation_id}/cancel")
    async def cancel_operation_route(operation_id: str, request: Request) -> Any:
        """cancel — 쓰기 전 cancelled, 쓰기 후 증거 기반 분류 (FR-010).

        본문은 선택 — 취소 사유는 reason 필드로 받되 상태 판정에는 쓰지
        않는다. JSON이 아닌 본문은 422. viewer는 모든 대상 머신 소유자여야 한다."""
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        denied = _existing_operation_owner_guard(request, ctx, store, scope, operation_id)
        if denied is not None:
            return denied
        body = await request.body()
        guard = _begin_guard(request, store, scope, body)
        if isinstance(guard, JSONResponse):
            return guard
        if guard.replay_response is not None:
            return guard.replay_response
        reason = ""
        if body.strip():
            payload, err = _parse_body(request, body, ctx)
            if err is not None:
                guard.release()
                return err
            assert payload is not None
            reason = str(payload.get("reason") or "")[:500]
        try:
            result = cancel_operation(
                store,
                organization_id=scope.org_id,
                operation_id=operation_id,
                actor_id=principal_id(scope),
                actor_type=scope.kind,
                request_id=str(getattr(request.state, "request_id", "") or ""),
                user_reason=reason,
            )
        except OperationError as e:
            guard.release()
            return _op_error(request, ctx, e)
        operation = result["operation"]
        resp = {
            "operation_id": operation.get("id"),
            "status": operation.get("status"),
            "classification": result.get("classification"),
            "commands_cancelled": result.get("commands_cancelled"),
            "version": operation.get("version"),
        }
        # 감사는 서비스 계층이 단일 기록한다 — operation_cancelled /
        # operation_cancel_classified (도메인 전이 + request_id + user_reason).
        guard.store_response(status=200, payload=resp, resource_id=str(operation.get("id")))
        return JSONResponse(status_code=200, content=resp)

    @app.post("/api/v1/operations/{operation_id}/rollback")
    async def rollback_operation_route(operation_id: str, request: Request) -> Any:
        """rollback — mode=prepare/execute (06 §4.1, FR-011).

        prepare: {mode:"prepare"} → 복원 계획 artifact·rollback_plan_hash·
        purpose=rollback pending 승인 생성, 외부 쓰기 0회, 202
        rollback_pending.
        execute: {mode:"execute", approval_id, plan_hash, expected_version}
        → 별도 Idempotency-Key 아래 승인·해시·버전 검증 후 복원 command
        발행, 202 rollback_pending(재조회 확인까지 상태 유지). viewer는 모든
        원본 대상 머신을 현재 소유해야 한다."""
        store = request.app.state.store
        settings = request.app.state.settings
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        denied = _existing_operation_owner_guard(request, ctx, store, scope, operation_id)
        if denied is not None:
            return denied
        body = await request.body()
        guard = _begin_guard(request, store, scope, body)
        if isinstance(guard, JSONResponse):
            return guard
        if guard.replay_response is not None:
            return guard.replay_response
        payload, err = _parse_body(request, body, ctx)
        if err is not None:
            guard.release()
            return err
        assert payload is not None
        mode = str(payload.get("mode") or "").strip()
        if mode not in ("prepare", "execute"):
            guard.release()
            return ctx.err(
                422,
                "validation_failed",
                "mode must be 'prepare' or 'execute'",
                request,
                details={"field": "mode"},
            )
        try:
            if mode == "prepare":
                result = prepare_rollback(
                    store,
                    settings,
                    organization_id=scope.org_id,
                    operation_id=operation_id,
                    requested_by=principal_id(scope),
                )
                operation = result["operation"]
                approval = result["approval"]
                resp = {
                    "operation_id": operation.get("id"),
                    "status": operation.get("status"),
                    "mode": "prepare",
                    "rollback_plan_hash": result.get("rollback_plan_hash"),
                    "artifact_id": (result.get("artifact") or {}).get("id"),
                    "approval": approval_to_json(approval),
                    "reused": result.get("reused"),
                }
                audit_action = "rollback_prepared"
            else:
                expected_version = payload.get("expected_version")
                if expected_version is None:
                    guard.release()
                    return ctx.err(
                        422,
                        "validation_failed",
                        "expected_version is required for mode=execute",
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
                result = execute_rollback(
                    store,
                    settings,
                    organization_id=scope.org_id,
                    operation_id=operation_id,
                    approval_id=str(payload.get("approval_id") or ""),
                    plan_hash=str(payload.get("plan_hash") or ""),
                    expected_version=expected_version,
                    actor_id=principal_id(scope),
                    request_id=str(getattr(request.state, "request_id", "") or ""),
                )
                operation = result["operation"]
                approval = result["approval"]
                resp = {
                    "operation_id": operation.get("id"),
                    # 06 §1 비동기 계약 — 202는 resource_id/resource_type/status_url.
                    "resource_id": str(operation.get("id") or ""),
                    "resource_type": "operation",
                    "status_url": f"/api/v1/operations/{operation.get('id')}",
                    "status": "rollback_pending",
                    "mode": "execute",
                    "rollback_plan_hash": result.get("rollback_plan_hash"),
                    "approval_id": approval.get("id"),
                    "commands": [_command_json(c) for c in result.get("commands") or []],
                }
                audit_action = "rollback_executed"
        except RecoveryError as e:
            # 거부된 rollback 시도도 감사에 남긴다 — decision=denied.
            audit_svc.record(
                store,
                request,
                "operation_rollback_denied",
                organization_id=scope.org_id,
                actor_type=scope.kind,
                actor_id=principal_id(scope),
                decision="denied",
                reason=e.reason,
                details={
                    "operation_id": operation_id,
                    "mode": mode,
                    "approval_id": str(payload.get("approval_id") or ""),
                    "error": str(e),
                    **e.details,
                },
                operation_id=operation_id,
            )
            guard.release()
            return _recovery_error(request, ctx, e)
        audit_svc.record(
            store,
            request,
            audit_action,
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={
                "operation_id": operation_id,
                "mode": mode,
                "approval_id": approval.get("id"),
                "plan_hash": approval.get("plan_hash"),
                "rollback_plan_hash": resp.get("rollback_plan_hash"),
            },
            operation_id=operation_id,
        )
        guard.store_response(status=202, payload=resp, resource_id=str(operation.get("id")))
        return JSONResponse(status_code=202, content=resp)

    @app.post("/api/v1/operations/{operation_id}/retry")
    async def retry_operation_route(operation_id: str, request: Request) -> Any:
        """retry — 실패·중단 작업을 parent_operation_id로 연결된 새
        planned operation으로 재시도 (07 §6 '재시도는 새 ID'). viewer는 모든
        원본 대상 머신을 현재 소유해야 한다."""
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        denied = _existing_operation_owner_guard(request, ctx, store, scope, operation_id)
        if denied is not None:
            return denied
        body = await request.body()
        guard = _begin_guard(request, store, scope, body)
        if isinstance(guard, JSONResponse):
            return guard
        if guard.replay_response is not None:
            return guard.replay_response
        if body.strip():
            _, err = _parse_body(request, body, ctx)
            if err is not None:
                guard.release()
                return err
        try:
            result = retry_operation(
                store,
                organization_id=scope.org_id,
                operation_id=operation_id,
                created_by=principal_id(scope),
                actor_type=scope.kind,
                request_id=str(getattr(request.state, "request_id", "") or ""),
            )
        except OperationError as e:
            guard.release()
            return _op_error(request, ctx, e)
        operation = result["operation"]
        targets = result["targets"]
        resp = _operation_json(operation)
        resp["expected_snapshot_id"] = (
            str(targets[0].get("expected_snapshot_id") or "") if targets else ""
        )
        resp["targets"] = [_target_json(t) for t in targets]
        # 감사는 서비스 계층이 단일 기록한다 — operation_retried
        # (request_id 컬럼 + parent/invalidated 상세 포함).
        guard.store_response(status=201, payload=resp, resource_id=str(operation["id"]))
        return JSONResponse(status_code=201, content=resp)
