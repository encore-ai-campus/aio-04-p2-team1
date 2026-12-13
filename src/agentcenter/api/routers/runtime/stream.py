"""GET /api/v1/runtime/runs/{run_id}/stream — 실행 진행 안내 SSE (SV06-S1-a).

실행은 워커 프로세스가 하므로 DB 이벤트를 짧은 주기로 읽어 진행 안내(`progress`)를
내보내고, 실행이 끝나면 저장된 최종 답변을 `done`에 한 번에 담는다. 답변 조각(delta)은
S1-b 범위다. 권한은 `/runs/{id}/events`와 같다 — 실행 생성자 또는 operator만, 그 외는 404.

프레임: `progress {code,label,step}` ·
`done {run_id,status,answer,error_code,citations,skill_cards,structured_contracts}` ·
`error {code}`(스트림 시간 초과). `id:`는 events.receive_cursor라 Last-Event-ID로 이어받는다.
`done.answer`가 화면의 권위 있는 값이다. `citations`는 답의 근거 줄을 대화 제목·도구·시각·
발화자·인용으로 설명한 목록(`runtime/conversation/citations.py`, 근거 없으면 빈 목록).
감사 로그에는 run_id만 남기고 답변 내용은 담지 않는다.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

from ....runtime import skill_cards, storeio
from ....runtime.conversation.citations import describe_citations
from ....runtime.progress import LABEL_QUEUED, progress_for_event
from ....services import sse as sse_svc
from ...deps import principal_id, require_org
from ...pagination import LIMIT_MAX as _LIMIT_MAX
from ._common import _audit

_TERMINAL = frozenset({"completed", "failed", "cancelled"})
# 승인 대기에서는 스트림을 닫는다 — 재개(resume) 뒤 클라이언트가 다시 연결한다.
_PAUSED = frozenset({"waiting_approval"})
DEFAULT_POLL_SECONDS = 0.4
DEFAULT_MAX_SECONDS = 900.0


def _final_answer(store: Any, org: str, run_id: str, run: dict[str, Any]) -> str:
    """run이 만든 마지막 assistant 메시지(도구 호출 없는 것)를 돌려준다. 없으면 빈 문자열."""
    try:
        runtime_sid = storeio.resolve_runtime_session_id(store, str(run.get("session_id") or ""))
        if not runtime_sid:
            return ""
        messages = storeio.load_runtime_messages(store, runtime_sid, organization_id=org, limit=500)
    except Exception:
        return ""
    for message in reversed(messages):
        if message.get("role") != "assistant" or str(message.get("run_id") or "") != run_id:
            continue
        calls = storeio.loads_json(message.get("tool_calls"), [])
        content = str(message.get("content") or "").strip()
        if content and not calls:
            return content
    return ""


def _frame(event: str, data: dict[str, Any], cursor: int | None = None) -> str:
    head = f"id: {cursor}\n" if cursor is not None else ""
    return f"{head}event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def register(app: FastAPI, ctx: Any) -> None:
    @app.get("/api/v1/runtime/runs/{run_id}/stream")
    async def stream_run(request: Request, run_id: str) -> Any:
        store = request.app.state.store
        settings = request.app.state.settings
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        run = store.get_run(run_id)
        if (
            run is None
            or str(run.get("organization_id") or "") != scope.org_id
            or (
                scope.role != "operator" and str(run.get("created_by") or "") != principal_id(scope)
            )
        ):
            return ctx.err(404, "not_found", "run not found", request)

        # 커서가 없으면 처음부터(이 run의 이벤트 전체) 재생한다 — 조직 전체 SSE의 기본값(현재
        # 끝부터)과 다르다. Last-Event-ID 또는 ?cursor=가 있으면 그 이후부터 이어받는다.
        last_event_id = request.headers.get("last-event-id") or ""
        query_cursor = request.query_params.get("cursor") or ""
        after_cursor: int | None = 0
        if last_event_id or query_cursor:
            after_cursor, cursor_err = sse_svc.resolve_after_cursor(
                store, scope.org_id, last_event_id=last_event_id, query_cursor=query_cursor
            )
            if cursor_err == "invalid_cursor":
                return ctx.err(
                    422, "invalid_cursor", "cursor must be a receive_cursor integer", request
                )
            if cursor_err == "cursor_expired":
                return ctx.err(
                    410,
                    "cursor_expired",
                    "event cursor is older than the retention window",
                    request,
                )
        assert after_cursor is not None

        poll = float(getattr(settings, "runtime_stream_poll_seconds", DEFAULT_POLL_SECONDS))
        max_seconds = float(getattr(settings, "runtime_stream_max_seconds", DEFAULT_MAX_SECONDS))
        keepalive = float(getattr(settings, "sse_keepalive_seconds", 15.0))
        org = scope.org_id
        reader_id = str(scope.user_id or "") if scope.kind == "session" else ""
        _audit(request, ctx, "runtime_run_stream_opened", scope, {"run_id": run_id})

        async def event_stream():
            loop = asyncio.get_event_loop()
            started = last_emit = loop.time()
            cursor = after_cursor or 0
            error_code = ""
            if cursor == 0:
                yield _frame("progress", {"code": "queued", "label": LABEL_QUEUED, "step": None})
                last_emit = loop.time()
            try:
                while True:
                    # 상태를 먼저 읽고 이벤트를 읽는다 — 종료 직전까지의 이벤트를 놓치지 않는다.
                    current = await asyncio.to_thread(store.get_run, run_id) or run
                    status = str(current.get("status") or "")
                    rows = await asyncio.to_thread(
                        store.list_events,
                        org,
                        resolved_run_id=run_id,
                        after_cursor=cursor,
                        limit=_LIMIT_MAX,
                    )
                    for row in rows:
                        cursor = int(row.get("receive_cursor") or cursor)
                        try:
                            payload = json.loads(row.get("payload") or "{}")
                        except (TypeError, ValueError):
                            payload = {}
                        if not isinstance(payload, dict):
                            payload = {}
                        if row.get("type") == "runtime.error":
                            error_code = str(payload.get("code") or "")[:64]
                        item = progress_for_event(str(row.get("type") or ""), payload)
                        if item is not None:
                            yield _frame("progress", item, cursor)
                            last_emit = loop.time()
                    if not rows and (status in _TERMINAL or status in _PAUSED):
                        answer = ""
                        citations: list[dict[str, Any]] = []
                        cards: dict[str, Any] | None = None
                        if status == "completed":
                            answer = await asyncio.to_thread(
                                _final_answer, store, org, run_id, current
                            )
                            citations = await asyncio.to_thread(
                                describe_citations, store, org, answer
                            )
                            # assistant-skill-cards-v1 — 저장된 카드를 요청자 기준으로 다시 거른다.
                            cards = await asyncio.to_thread(
                                skill_cards.load_for_reader, store, org, run_id, reader_id, settings
                            )
                        yield _frame(
                            "done",
                            {
                                "run_id": run_id,
                                "status": status,
                                "answer": answer,
                                "error_code": error_code if status == "failed" else "",
                                "citations": citations,
                                # null = 이 답변에 구조화 결과 없음(스킬 도구 미사용·이전 실행)
                                "skill_cards": cards,
                                "structured_contracts": [skill_cards.CONTRACT],
                            },
                            cursor or None,
                        )
                        return
                    now = loop.time()
                    if now - started >= max_seconds:
                        yield _frame("error", {"code": "stream_timeout"})
                        return
                    if now - last_emit >= keepalive:
                        yield ": keep-alive\n\n"
                        last_emit = now
                    await asyncio.sleep(poll)
            except asyncio.CancelledError:
                return

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
