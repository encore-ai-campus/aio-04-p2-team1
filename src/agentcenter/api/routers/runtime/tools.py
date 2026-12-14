"""Tools — POST/GET /api/v1/runtime/tools, PATCH .../{id}."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from ....runtime.models import ToolIn, ToolPatch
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
    # ---- Tools ----

    @app.post("/api/v1/runtime/tools", status_code=201)
    async def create_tool(request: Request) -> Any:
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
            model = ToolIn.model_validate(payload)
        except ValidationError as e:
            return _model_error(request, ctx, e, guard)
        fields = model.model_dump()
        # 계약: side_effect=write이면 requires_approval 강제 true.
        if fields["side_effect"] == "write":
            fields["requires_approval"] = True
        if not isinstance(fields["input_schema"], dict):
            return guard.error(
                request,
                ctx,
                422,
                "validation_failed",
                "input_schema must be a JSON Schema object",
            )
        try:
            svc = _runtime_service()
            row = svc.create_tool(
                store,
                organization_id=scope.org_id,
                actor=principal_id(scope),
                **fields,
            )
        except Exception as e:
            return _svc_error(request, ctx, e, guard)
        resp = dict(row) if isinstance(row, dict) else {"id": str(row)}
        _audit(request, ctx, "runtime_tool_created", scope, {"tool_id": resp.get("id")})
        guard.store_response(status=201, payload=resp, resource_id=str(resp.get("id") or ""))
        return JSONResponse(status_code=201, content=resp)

    @app.get("/api/v1/runtime/tools")
    def list_tools(request: Request) -> Any:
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
            rows = svc.list_tools(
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

    @app.patch("/api/v1/runtime/tools/{tool_id}")
    async def update_tool(request: Request, tool_id: str) -> Any:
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
            model = ToolPatch.model_validate(payload)
        except ValidationError as e:
            return _model_error(request, ctx, e, guard)
        fields = model.model_dump(exclude_unset=True)
        # 부분 수정 결과 side_effect=write + requires_approval=false 조합을
        # 방지 — 최종 상태 기준으로 강제한다. 현재 값은 get_tool으로 확인.
        if "side_effect" in fields or "requires_approval" in fields:
            try:
                svc = _runtime_service()
                current = svc.get_tool(store, scope.org_id, tool_id)
            except Exception as e:
                return _svc_error(request, ctx, e, guard)
            if current is None:
                return guard.error(request, ctx, 404, "not_found", "tool not found")
            merged_effect = fields.get("side_effect", current.get("side_effect") or "read")
            if merged_effect == "write":
                fields["requires_approval"] = True
        try:
            svc = _runtime_service()
            row = svc.update_tool(
                store,
                scope.org_id,
                tool_id,
                actor=principal_id(scope),
                **fields,
            )
        except Exception as e:
            return _svc_error(request, ctx, e, guard)
        if row is None:
            return guard.error(request, ctx, 404, "not_found", "tool not found")
        resp = dict(row)
        _audit(
            request,
            ctx,
            "runtime_tool_updated",
            scope,
            {"tool_id": tool_id, "fields": sorted(fields.keys())},
        )
        guard.store_response(status=200, payload=resp, resource_id=tool_id)
        return resp
