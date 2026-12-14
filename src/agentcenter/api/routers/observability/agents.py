"""GET /api/v1/agents — 관제 에이전트 목록 (viewer+).

machine/client/provider/registration_mode/connection_state 필터,
(created_at,id) ASC 커서 페이지. connection_state는 저장값이 아니라
connectors.last_seen_at으로 매 요청 재계산한다(읽기 경로의 단일 진실 —
30/90/300초 경계는 서버 수신 시각).
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request

from ....services import connection as conn_svc
from ...deps import org_resource, require_org
from ...pagination import (
    cursor_decode,
    cursor_encode,
)
from ...pagination import (
    parse_limit as _parse_limit,
)
from ...pagination import (
    query_param as _q,
)
from ._common import _agent_view


def register(app: FastAPI, ctx: Any) -> None:
    @app.get("/api/v1/agents")
    def list_agents(request: Request) -> Any:
        store = request.app.state.store
        settings = request.app.state.settings
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        limit, err = _parse_limit(request, ctx)
        if err is not None:
            return err

        machine_id = _q(request, "machine_id", 128)
        if machine_id:
            if org_resource(store, scope.org_id, "machine", machine_id) is None:
                return ctx.err(404, "not_found", "machine not found", request)
        client_name = _q(request, "client_name")
        provider_family = _q(request, "provider_family")
        registration_mode = _q(request, "registration_mode", 32)
        if registration_mode and registration_mode not in ("manual", "connector"):
            return ctx.err(
                422,
                "validation_failed",
                "registration_mode must be manual or connector",
                request,
            )
        conn_state_filter = _q(request, "connection_state", 32)
        if conn_state_filter and conn_state_filter not in conn_svc.CONNECTION_STATES:
            return ctx.err(
                422,
                "validation_failed",
                "connection_state must be online/stale/offline/unregistered",
                request,
            )

        raw_cursor = _q(request, "cursor", 4096)
        cursor: tuple[str, str] | None = None
        if raw_cursor:
            dec = cursor_decode(raw_cursor, parts=2)
            if dec is None:
                return ctx.err(422, "invalid_cursor", "cursor is malformed", request)
            cursor = (dec[0], dec[1])

        # connection_state 필터는 계산값이라 SQL로 못 거른다 — 필터가 있으면
        # 원본 페이지를 순회하며 매칭분만 채운다(최대 20페이지 비용 상한).
        # items가 limit에 도달하면 즉시 멈추고 커서는 "마지막으로 emit된 행"에
        # 둔다 — 페이지 끝까지 extend 후 truncate하면 잘려나간 매칭 행이
        # 다음 페이지 커서 뒤에 숨어 영구히 누락된다.
        conn_cache: dict[str, dict[str, Any] | None] = {}
        items: list[dict[str, Any]] = []
        next_cur: str | None = None
        page_cursor = cursor
        exhausted = False
        resume_row: dict[str, Any] | None = None
        for _ in range(20):
            # store는 limit을 그대로 자른다 — +1을 넘겨 has-more를 판정한다.
            rows = store.list_agents(
                scope.org_id,
                machine_id=machine_id,
                client_name=client_name,
                provider_family=provider_family,
                registration_mode=registration_mode,
                limit=limit + 1,
                cursor=page_cursor,
            )
            has_more = len(rows) > limit
            page = rows[:limit]
            if not page:
                exhausted = True
                break
            pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for r in page:
                v = _agent_view(store, settings, r, conn_cache)
                if not conn_state_filter or v["connection_state"] == conn_state_filter:
                    pairs.append((r, v))
            remaining = limit - len(items)
            take = pairs[:remaining]
            items.extend(v for _, v in take)
            if len(items) >= limit:
                # emit 상한 — 잘려나간 매칭 행이 있어도 커서는 마지막 emit 행.
                # 남은 매칭 또는 미검사 행이 있을 때만 next_cursor를 발급한다.
                resume_row = take[-1][0]
                if len(pairs) > len(take) or has_more:
                    next_cur = cursor_encode(
                        str(resume_row.get("created_at") or ""),
                        str(resume_row.get("id") or ""),
                    )
                break
            # 페이지를 끝까지 검사했다 — 재개점은 마지막 검사 행.
            resume_row = page[-1]
            if not has_more:
                exhausted = True
                break
            page_cursor = (
                str(page[-1].get("created_at") or ""),
                str(page[-1].get("id") or ""),
            )
        # 20페이지 상한까지 소진했는데 미소진 행이 남았으면 재개 커서 발급.
        if not exhausted and next_cur is None and resume_row is not None:
            next_cur = cursor_encode(
                str(resume_row.get("created_at") or ""),
                str(resume_row.get("id") or ""),
            )
        return {"items": items, "next_cursor": next_cur}
