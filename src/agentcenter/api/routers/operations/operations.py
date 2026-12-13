"""operations 라우터 — 변경 계획 CRUD (06_API §4.1, spec US5).

- POST /api/v1/operations              — {action, asset_version_id,
    expected_snapshot_id, targets[], merge_proposal_id?},
    operator+ + Idempotency-Key → 201 planned + plan_hash + version.
- GET  /api/v1/operations              — viewer+, 조직·대상(machine_id/
    project_id)·상태 필터 + cursor(created_at,id DESC).
- GET  /api/v1/operations/{id}         — viewer+, 조직 스코프. 계획·
    targets·최신 스캔 요약·승인 목록 반환.

액션 라우트(scan/approval-requests/apply/cancel/rollback/retry)는
actions.py에 있다. 패키지 docstring 참조.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ....services.approvals import approval_to_json
from ....services.operations import (
    _MAX_TARGETS,
    OPERATION_STATUSES,
    OperationError,
    create_operation,
    get_operation_or_error,
)
from ...deps import principal_id, require_machine_owner_or_operator, require_org
from ...pagination import next_cursor
from ...pagination import parse_cursor as _parse_cursor
from ...pagination import parse_limit as _parse_limit
from .common import (
    _begin_guard,
    _op_error,
    _operation_json,
    _operation_list_item,
    _parse_body,
    _scan_brief,
    _target_json,
)


def register(app: FastAPI, ctx: Any) -> None:
    @app.post("/api/v1/operations")
    async def create_operation_route(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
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
        raw_targets = payload.get("targets")
        target_machine_ids = [
            str(target.get("machine_id") or "")
            for target in raw_targets
            if isinstance(target, dict)
        ] if isinstance(raw_targets, list) else []
        # Oversized target lists are rejected by create_operation before any target
        # mutation, so do not spend one machine lookup per attacker-controlled id.
        if isinstance(raw_targets, list) and len(raw_targets) <= _MAX_TARGETS:
            denied = require_machine_owner_or_operator(
                request, ctx, store, scope, target_machine_ids
            )
            if denied is not None:
                guard.release()
                return denied
        try:
            result = create_operation(
                store,
                organization_id=scope.org_id,
                action=str(payload.get("action") or ""),
                asset_version_id=str(payload.get("asset_version_id") or ""),
                expected_snapshot_id=str(payload.get("expected_snapshot_id") or ""),
                targets=payload.get("targets"),
                created_by=principal_id(scope),
                merge_proposal_id=str(payload.get("merge_proposal_id") or ""),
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
        ctx._audit(
            request,
            "operation_created",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={
                "operation_id": operation.get("id"),
                "action": operation.get("action"),
                "plan_hash": operation.get("plan_hash"),
                "target_count": len(targets),
            },
            operation_id=str(operation.get("id") or "") or None,
        )
        guard.store_response(status=201, payload=resp, resource_id=str(operation["id"]))
        return JSONResponse(status_code=201, content=resp)

    @app.get("/api/v1/operations")
    def list_operations(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        limit, err = _parse_limit(request, ctx)
        if err is not None:
            return err
        cursor, err = _parse_cursor(request, ctx)
        if err is not None:
            return err
        status = (request.query_params.get("status") or "").strip()
        if status and status not in OPERATION_STATUSES:
            return ctx.err(
                422,
                "validation_failed",
                f"status must be one of {sorted(OPERATION_STATUSES)}",
                request,
                details={"field": "status"},
            )
        action = (request.query_params.get("action") or "").strip()
        machine_id = (request.query_params.get("machine_id") or "").strip()
        project_id = (request.query_params.get("project_id") or "").strip()
        if machine_id or project_id:
            rows = store.list_change_operations_by_target(
                scope.org_id,
                machine_id=machine_id,
                project_id=project_id,
                status=status,
                action=action,
                limit=limit + 1,
                cursor=cursor,
            )
        else:
            rows = store.list_change_operations(
                scope.org_id,
                status=status,
                action=action,
                limit=limit + 1,
                cursor=cursor,
            )
        page = rows[:limit]
        nc = next_cursor(
            rows,
            limit,
            key=lambda r: (str(r.get("created_at") or ""), str(r.get("id") or "")),
        )
        targets = store.list_operation_targets_for_operations(
            scope.org_id, [str(r.get("id") or "") for r in page]
        )
        by_op: dict[str, list[dict[str, Any]]] = {}
        for t in targets:
            by_op.setdefault(str(t.get("operation_id") or ""), []).append(t)
        return {
            "items": [_operation_list_item(r, by_op) for r in page],
            "next_cursor": nc,
        }

    @app.get("/api/v1/operations/{operation_id}")
    def get_operation(operation_id: str, request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        try:
            op = get_operation_or_error(store, scope.org_id, operation_id)
        except OperationError as e:
            return _op_error(request, ctx, e)
        targets = store.list_operation_targets(scope.org_id, operation_id=operation_id, limit=500)
        resp = _operation_json(op)
        resp["expected_snapshot_id"] = (
            str(targets[0].get("expected_snapshot_id") or "") if targets else ""
        )
        resp["targets"] = [_target_json(t) for t in targets]
        resp["scan"] = _scan_brief(store, scope.org_id, str(op.get("asset_version_id") or ""))
        # 승인 원장(spec 003) — 최신순 목록. 없으면 빈 배열로 '승인 없음'을
        # 명시한다(필드 생략으로 미구현과 구분하지 않는다).
        approvals = store.list_approvals(scope.org_id, operation_id=operation_id, limit=50)
        resp["approvals"] = [approval_to_json(a) for a in approvals]
        # 복구 가능 여부 — partial/failed/rollback_pending에서만 rollback
        # prepare가 의미를 가진다(services.recovery._PREPARE_STATUSES).
        resp["recovery"] = {
            "supported": str(op.get("status") or "") in ("partial", "failed", "rollback_pending")
        }
        return resp
