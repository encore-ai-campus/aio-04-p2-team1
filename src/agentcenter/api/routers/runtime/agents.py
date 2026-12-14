"""Agent definitions — POST/GET /api/v1/runtime/agents, GET/PATCH/DELETE .../{id}."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from ....runtime.models import AgentDefinitionIn, AgentDefinitionPatch
from ...deps import principal_id, require_org
from ._common import (
    _audit,
    _begin_guard,
    _json_body,
    _list_params,
    _model_error,
    _page_cursor,
    _q,
    _runtime_service,
    _svc_error,
)


def register(app: FastAPI, ctx: Any) -> None:
    # ---- Agent definitions ----

    @app.post("/api/v1/runtime/agents", status_code=201)
    async def create_agent(request: Request) -> Any:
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
        payload, err = await _json_body(request, ctx, guard)
        if err is not None:
            return err
        assert payload is not None
        try:
            model = AgentDefinitionIn.model_validate(payload)
        except ValidationError as e:
            return _model_error(request, ctx, e, guard)
        try:
            svc = _runtime_service()
            row = svc.create_agent_definition(
                store,
                organization_id=scope.org_id,
                actor=principal_id(scope),
                **model.model_dump(),
            )
        except Exception as e:
            return _svc_error(request, ctx, e, guard)
        resp = dict(row) if isinstance(row, dict) else {"id": str(row)}
        _audit(request, ctx, "runtime_agent_created", scope, {"agent_id": resp.get("id")})
        guard.store_response(status=201, payload=resp, resource_id=str(resp.get("id") or ""))
        return JSONResponse(status_code=201, content=resp)

    @app.get("/api/v1/runtime/agents")
    def list_agents(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        limit, cursor, err = _list_params(request, ctx)
        if err is not None:
            return err
        enabled_raw = _q(request, "enabled", 8).lower()
        enabled: bool | None = None
        if enabled_raw in ("1", "true", "yes"):
            enabled = True
        elif enabled_raw in ("0", "false", "no"):
            enabled = False
        elif enabled_raw:
            return ctx.err(
                422,
                "validation_failed",
                "enabled must be one of true/false",
                request,
                details={"field": "enabled"},
            )
        try:
            svc = _runtime_service()
            rows = svc.list_agent_definitions(
                store,
                scope.org_id,
                enabled=enabled,
                limit=limit + 1,
                cursor=cursor,
            )
        except Exception as e:
            return _svc_error(request, ctx, e, None)
        items = [dict(r) for r in rows[:limit]]
        return {"items": items, "next_cursor": _page_cursor(rows, limit)}

    @app.get("/api/v1/runtime/agents/{agent_id}")
    def get_agent(request: Request, agent_id: str) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        try:
            svc = _runtime_service()
            row = svc.get_agent_definition(store, scope.org_id, agent_id)
        except Exception as e:
            return _svc_error(request, ctx, e, None)
        if row is None:
            return ctx.err(404, "not_found", "agent definition not found", request)
        return dict(row)

    @app.patch("/api/v1/runtime/agents/{agent_id}")
    async def update_agent(request: Request, agent_id: str) -> Any:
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
        payload, err = await _json_body(request, ctx, guard)
        if err is not None:
            return err
        assert payload is not None
        try:
            model = AgentDefinitionPatch.model_validate(payload)
        except ValidationError as e:
            return _model_error(request, ctx, e, guard)
        fields = model.model_dump(exclude_unset=True)
        try:
            svc = _runtime_service()
            row = svc.update_agent_definition(
                store,
                scope.org_id,
                agent_id,
                actor=principal_id(scope),
                **fields,
            )
        except Exception as e:
            return _svc_error(request, ctx, e, guard)
        if row is None:
            return guard.error(request, ctx, 404, "not_found", "agent definition not found")
        resp = dict(row)
        _audit(
            request,
            ctx,
            "runtime_agent_updated",
            scope,
            {"agent_id": agent_id, "fields": sorted(fields.keys())},
        )
        guard.store_response(status=200, payload=resp, resource_id=agent_id)
        return resp

    @app.delete("/api/v1/runtime/agents/{agent_id}")
    async def delete_agent(request: Request, agent_id: str) -> Any:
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
        try:
            svc = _runtime_service()
            deleted = svc.delete_agent_definition(
                store, scope.org_id, agent_id, actor=principal_id(scope)
            )
        except Exception as e:
            return _svc_error(request, ctx, e, guard)
        if not deleted:
            return guard.error(request, ctx, 404, "not_found", "agent definition not found")
        resp = {"id": agent_id, "deleted": True}
        _audit(request, ctx, "runtime_agent_deleted", scope, {"agent_id": agent_id})
        guard.store_response(status=200, payload=resp, resource_id=agent_id)
        return resp
