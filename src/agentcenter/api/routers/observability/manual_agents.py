"""POST /api/v1/manual-agents, PATCH /api/v1/manual-agents/{agent_id} — 수동 등록 (operator+).

POST는 201 + IdempotencyGuard 멱등 처리, PATCH는 expected_version CAS.
클라이언트 provenance 필드(evidence/registration_mode 등)는 서버가
강제하므로 요청 본문에서 받지 않는다.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ....services import manual_agents as manual_svc
from ...deps import org_resource, principal_id, require_org
from ...idempotency import IdempotencyGuard
from ._common import _FIELD_MAX, _agent_view, _field_err, _str_field


def register(app: FastAPI, ctx: Any) -> None:
    @app.post("/api/v1/manual-agents", status_code=201)
    async def create_manual_agent(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="operator")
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
            return ctx.err(422, "validation_failed", "request body must be a JSON object", request)
        if not isinstance(payload, dict):
            guard.release()
            return ctx.err(422, "validation_failed", "request body must be a JSON object", request)

        # 클라이언트 provenance 필드는 받지 않는다 — 서버가 manual로 강제.
        forbidden = {
            "evidence",
            "registration_mode",
            "response_model",
            "confirmed_by",
            "last_confirmed_at",
            "connection_state",
        }
        claimed = forbidden & set(payload)
        if claimed:
            return guard.error(
                request,
                ctx,
                422,
                "validation_failed",
                f"server-owned fields cannot be set: {sorted(claimed)}",
            )

        machine_id, bad = _str_field(payload, "machine_id", required=True, max_len=128)
        ferr = _field_err(request, ctx, "machine_id", bad, guard=guard)
        if ferr is not None:
            return ferr
        assert machine_id is not None
        machine = org_resource(store, scope.org_id, "machine", machine_id)
        if machine is None:
            return guard.error(request, ctx, 404, "not_found", "machine not found")
        client_name, bad = _str_field(payload, "client_name", required=True)
        ferr = _field_err(request, ctx, "client_name", bad, guard=guard)
        if ferr is not None:
            return ferr
        assert client_name is not None

        fields: dict[str, str] = {}
        for name in (
            "client_version",
            "provider_family",
            "surface",
            "model_label",
            "reported_work_status",
        ):
            v, bad = _str_field(payload, name)
            ferr = _field_err(request, ctx, name, bad, guard=guard)
            if ferr is not None:
                return ferr
            fields[name] = v or ""

        # expected_version — POST에서는 생성 전 버전이 없으므로 0/미지정만 허용.
        ev = payload.get("expected_version")
        if ev is not None and ev != 0:
            return guard.error(
                request,
                ctx,
                422,
                "validation_failed",
                "expected_version must be 0 or omitted on create",
            )

        agent = manual_svc.create_manual_agent(
            store,
            organization_id=scope.org_id,
            user_id=scope.user_id or principal_id(scope),
            machine_id=machine_id,
            client_name=client_name,
            client_version=str(fields.get("client_version") or ""),
            provider_family=str(fields.get("provider_family") or ""),
            surface=str(fields.get("surface") or ""),
            model_label=fields.get("model_label") or None,
            reported_work_status=fields.get("reported_work_status") or None,
        )
        view = _agent_view(store, request.app.state.settings, agent, {})
        ctx._audit(
            request,
            "manual_agent_registered",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={
                "agent_id": agent.get("id"),
                "machine_id": machine_id,
                "client_name": client_name,
            },
        )
        guard.store_response(status=201, payload=view, resource_id=str(agent.get("id")))
        return JSONResponse(status_code=201, content=view)

    @app.patch("/api/v1/manual-agents/{agent_id}")
    async def update_manual_agent(request: Request, agent_id: str) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="operator")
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
            return ctx.err(422, "validation_failed", "request body must be a JSON object", request)
        if not isinstance(payload, dict):
            guard.release()
            return ctx.err(422, "validation_failed", "request body must be a JSON object", request)

        ev = payload.get("expected_version")
        if not isinstance(ev, int) or isinstance(ev, bool) or ev < 1:
            return guard.error(
                request,
                ctx,
                422,
                "validation_failed",
                "expected_version (positive integer) is required",
            )

        # agents 스키마상 NOT NULL인 patchable 필드 — null을 허용하면
        # UPDATE가 IntegrityError(500)로 실패한다. 422로 사전 거부.
        not_null_fields = {"display_name", "client_name", "provider_family", "surface"}
        fields: dict[str, Any] = {}
        for name in manual_svc.PATCHABLE_AGENT_FIELDS:
            if name not in payload:
                continue
            v = payload[name]
            if v is None and name in not_null_fields:
                return guard.error(request, ctx, 422, "validation_failed", f"{name} cannot be null")
            if v is not None and not isinstance(v, str):
                return guard.error(
                    request, ctx, 422, "validation_failed", f"{name} must be a string"
                )
            if isinstance(v, str) and len(v.strip()) > _FIELD_MAX:
                return guard.error(request, ctx, 422, "validation_failed", f"{name} too long")
            fields[name] = (v or "").strip() if isinstance(v, str) else v
        client_version_raw = payload.get("client_version")
        client_version: str | None = None
        if client_version_raw is not None:
            if not isinstance(client_version_raw, str):
                return guard.error(
                    request,
                    ctx,
                    422,
                    "validation_failed",
                    "client_version must be a string",
                )
            client_version = client_version_raw.strip()[:256]

        try:
            updated = manual_svc.update_manual_agent(
                store,
                organization_id=scope.org_id,
                agent_id=agent_id,
                user_id=scope.user_id or principal_id(scope),
                expected_version=ev,
                fields=fields,
                client_version=client_version,
            )
        except manual_svc.ManualAgentError as e:
            status = {
                "not_found": 404,
                "version_conflict": 409,
                "not_manual_agent": 409,
            }.get(e.code, 422)
            code = {
                "not_found": "not_found",
                "version_conflict": "version_conflict",
                "not_manual_agent": "not_manual_agent",
            }.get(e.code, "validation_failed")
            return guard.error(request, ctx, status, code, e.message)

        view = _agent_view(store, request.app.state.settings, updated, {})
        ctx._audit(
            request,
            "manual_agent_updated",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={"agent_id": agent_id, "fields": sorted(fields)},
        )
        guard.store_response(status=200, payload=view, resource_id=agent_id)
        return view
