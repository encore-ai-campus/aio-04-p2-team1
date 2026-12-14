"""projects 라우터 — 프로젝트 목록·생성 (06_API §2).

- GET /api/v1/projects: viewer+, cursor 페이지네이션(items + next_cursor,
  created_at,id ASC — store.list_projects와 동일 정렬).
- POST /api/v1/projects: operator+ + Idempotency-Key 필수(§1.2).
  조직은 require_org가 해석한 scope.org_id — 본문 organization_id 주장은
  권한 확장에 쓰지 않는다(§1).
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ..deps import principal_id, require_org
from ..idempotency import IdempotencyGuard
from ..pagination import next_cursor
from ..pagination import parse_cursor as _parse_cursor
from ..pagination import parse_limit as _parse_limit

_NAME_MAX = 200


def _project_json(row: dict[str, Any]) -> dict[str, Any]:
    """API 응답용 프로젝트 표현 — 내부 컬럼만 노출."""
    return {
        "id": row["id"],
        "organization_id": row.get("organization_id") or "",
        "name": row.get("name") or "",
        "status": row.get("status") or "",
        "version": row.get("version"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def register(app: FastAPI, ctx: Any) -> None:
    @app.get("/api/v1/projects")
    def list_projects(request: Request) -> Any:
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
        # store는 요청 n에 대해 n+1을 읽고 n으로 자른다 — has_more 판정을 위해
        # limit+1을 요청한다(최대 200 클램프라 limit=200이면 +1 피크는 불가).
        rows = store.list_projects(scope.org_id, limit=limit + 1, cursor=cursor)
        page = rows[:limit]
        nc = next_cursor(
            rows,
            limit,
            key=lambda r: (str(r.get("created_at") or ""), str(r.get("id") or "")),
        )
        return {"items": [_project_json(r) for r in page], "next_cursor": nc}

    @app.post("/api/v1/projects")
    async def create_project(request: Request) -> Any:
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
        name = str(payload.get("name") or "").strip()
        if not name or len(name) > _NAME_MAX:
            guard.release()
            return ctx.err(
                422,
                "validation_failed",
                f"name is required and must be 1..{_NAME_MAX} characters",
                request,
                details={"field": "name"},
            )
        row = store.create_project(scope.org_id, name)
        resp = _project_json(row)
        ctx._audit(
            request,
            "project_created",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={"project_id": row["id"], "name": name},
        )
        guard.store_response(status=201, payload=resp, resource_id=str(row["id"]))
        return JSONResponse(status_code=201, content=resp)
