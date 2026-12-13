"""GET /api/v1/events, GET /api/v1/events/stream — 이벤트 이력·SSE (viewer+).

목록은 run/machine/type/session 필터, receive_cursor DESC 커서 페이지.
스트림은 권한 필터된 SSE — Last-Event-ID(또는 ?cursor=) 이후
receive_cursor ASC. 보존 기간 밖 커서는 410 cursor_expired.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

from ....services import sse as sse_svc
from ...deps import require_org
from ...pagination import (
    LIMIT_MAX as _LIMIT_MAX,
)
from ...pagination import (
    parse_limit as _parse_limit,
)
from ...pagination import (
    query_param as _q,
)
from ._common import _event_view


def register(app: FastAPI, ctx: Any) -> None:
    @app.get("/api/v1/events")
    def list_events(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        limit, err = _parse_limit(request, ctx)
        if err is not None:
            return err

        run_id = _q(request, "run_id", 128)
        machine_id = _q(request, "machine_id", 128)
        etype = _q(request, "type", 64)
        session_id = _q(request, "session_id", 128)

        # run_id — 내부 run id면 resolved_run_id로, 아니면 외부 run_id 원문으로.
        resolved_run_id = ""
        external_run_id = ""
        if run_id:
            run = store.get_run(run_id)
            if run is not None and str(run.get("organization_id") or "") == scope.org_id:
                resolved_run_id = run_id
            else:
                external_run_id = run_id

        if machine_id:
            # events는 이력 표면이다 — tombstone 머신의 과거 이벤트를
            # machine_id로 조회하는 것은 허용하되 조직 경계는 그대로 검증한다.
            machine = store.get_machine_including_retired(machine_id)
            if machine is None or str(machine.get("organization_id") or "") != scope.org_id:
                return ctx.err(404, "not_found", "machine not found", request)

        raw_cursor = _q(request, "cursor", 64)
        before_cursor: int | None = None
        if raw_cursor:
            try:
                before_cursor = int(raw_cursor)
                if before_cursor < 0:
                    raise ValueError
            except ValueError:
                return ctx.err(
                    422,
                    "invalid_cursor",
                    "cursor must be a receive_cursor integer",
                    request,
                )

        rows = store.list_events(
            scope.org_id,
            run_id=external_run_id,
            machine_id=machine_id,
            type=etype,
            session_id=session_id,
            resolved_run_id=resolved_run_id,
            before_cursor=before_cursor,
            limit=limit + 1,
        )
        # next_cursor는 페이지 마지막 행의 receive_cursor.
        page = rows[:limit]
        nc = None
        if len(rows) > limit and page:
            nc = str(page[-1].get("receive_cursor") or "")
        # 수집 메타 — 커서·limit과 무관한 필터 전체 규모와 마지막 수신 시각.
        stats = store.event_stats(
            scope.org_id,
            run_id=external_run_id,
            machine_id=machine_id,
            type=etype,
            session_id=session_id,
            resolved_run_id=resolved_run_id,
        )
        return {
            "items": [_event_view(r) for r in page],
            "next_cursor": nc,
            "meta": {
                "total": stats["total"],
                "shown": len(page),
                "limit": limit,
                "last_received_at": stats["last_received_at"],
            },
        }

    @app.get("/api/v1/events/stream")
    async def stream_events(request: Request) -> Any:
        store = request.app.state.store
        settings = request.app.state.settings
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None

        etype = _q(request, "type", 64)
        machine_id = _q(request, "machine_id", 128)
        run_id = _q(request, "run_id", 128)
        session_id = _q(request, "session_id", 128)

        # run_id 필터 — GET /events와 동일하게 내부/외부 id를 구분한다.
        sse_resolved_run_id = ""
        sse_external_run_id = ""
        if run_id:
            run = store.get_run(run_id)
            if run is not None and str(run.get("organization_id") or "") == scope.org_id:
                sse_resolved_run_id = run_id
            else:
                sse_external_run_id = run_id

        # 커서 해석 — Last-Event-ID 헤더 우선, ?cursor= 차선 (services/sse).
        after_cursor, cursor_err = sse_svc.resolve_after_cursor(
            store,
            scope.org_id,
            last_event_id=request.headers.get("last-event-id") or "",
            query_cursor=request.query_params.get("cursor") or "",
        )
        if cursor_err == "invalid_cursor":
            return ctx.err(
                422,
                "invalid_cursor",
                "cursor must be a receive_cursor integer",
                request,
            )
        if cursor_err == "cursor_expired":
            return ctx.err(
                410,
                "cursor_expired",
                "event cursor is older than the retention window",
                request,
            )
        assert after_cursor is not None

        poll = float(getattr(settings, "sse_poll_seconds", 1.0))
        keepalive = float(getattr(settings, "sse_keepalive_seconds", 15.0))

        async def event_stream():
            cursor = after_cursor or 0
            last_emit = asyncio.get_event_loop().time()
            try:
                while True:
                    rows = await asyncio.to_thread(
                        store.list_events,
                        scope.org_id,
                        run_id=sse_external_run_id,
                        machine_id=machine_id,
                        type=etype,
                        session_id=session_id,
                        resolved_run_id=sse_resolved_run_id,
                        after_cursor=cursor,
                        limit=_LIMIT_MAX,
                    )
                    for r in rows:
                        cursor = int(r.get("receive_cursor") or cursor)
                        view = _event_view(r)
                        data = json.dumps(view, ensure_ascii=False)
                        # SSE `event:` 라인 방어적 sanitize — ingest 검증을
                        # 거치지 않은 레거시/직접 삽입 행도 프레임 분할이
                        # 불가능하게 CR/LF를 제거하고 길이를 캡한다.
                        ev_type = (
                            "".join(
                                ch for ch in str(view.get("type") or "event") if ch not in "\r\n"
                            )[:128]
                            or "event"
                        )
                        yield f"id: {cursor}\nevent: {ev_type}\ndata: {data}\n\n"
                        last_emit = asyncio.get_event_loop().time()
                    now_t = asyncio.get_event_loop().time()
                    if now_t - last_emit >= keepalive:
                        yield ": keep-alive\n\n"
                        last_emit = now_t
                    await asyncio.sleep(poll)
            except asyncio.CancelledError:
                return

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )
