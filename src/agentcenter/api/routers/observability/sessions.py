"""GET /api/v1/sessions — 에이전트 세션 목록 (viewer+).

agent/project/client_name/status(active|ended — ended_at 파생) 필터,
(updated_at,id) DESC 커서 페이지. agents 조인 + run_count 포함.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request

from ...deps import require_org
from ...pagination import (
    cursor_decode,
    next_cursor,
)
from ...pagination import (
    parse_limit as _parse_limit,
)
from ...pagination import (
    query_param as _q,
)
from ._common import _session_view


def register(app: FastAPI, ctx: Any) -> None:
    @app.get("/api/v1/sessions")
    def list_sessions(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        limit, err = _parse_limit(request, ctx)
        if err is not None:
            return err

        agent_id = _q(request, "agent_id", 128)
        project_id = _q(request, "project_id", 128)
        client_name = _q(request, "client_name")
        status = _q(request, "status", 32)
        if status and status not in ("active", "ended"):
            return ctx.err(
                422,
                "validation_failed",
                "status must be active or ended",
                request,
            )

        raw_cursor = _q(request, "cursor", 4096)
        cursor: tuple[str, str] | None = None
        if raw_cursor:
            dec = cursor_decode(raw_cursor, parts=2)
            if dec is None:
                return ctx.err(422, "invalid_cursor", "cursor is malformed", request)
            cursor = (dec[0], dec[1])

        rows = store.list_agent_sessions(
            scope.org_id,
            agent_id=agent_id,
            project_id=project_id,
            client_name=client_name,
            status=status,
            limit=limit + 1,
            cursor=cursor,
        )
        nc = next_cursor(
            rows,
            limit,
            key=lambda r: (str(r.get("updated_at") or ""), str(r.get("id") or "")),
        )
        return {"items": [_session_view(r) for r in rows[:limit]], "next_cursor": nc}
