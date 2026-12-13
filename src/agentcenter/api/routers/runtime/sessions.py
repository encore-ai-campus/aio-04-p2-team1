"""Sessions — POST/GET /api/v1/runtime/sessions, GET .../{id}/messages."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from ....runtime import skill_cards, storeio
from ....runtime.conversation.citations import describe_citations
from ....runtime.models import SessionIn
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
    # ---- Sessions ----

    @app.post("/api/v1/runtime/sessions", status_code=201)
    async def create_session(request: Request) -> Any:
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
            model = SessionIn.model_validate(payload)
        except ValidationError as e:
            return _model_error(request, ctx, e, guard)
        try:
            svc = _runtime_service()
            # agent 존재·조직 스코프 확인 — 다른 조직 agent_id는 404로 숨긴다.
            agent = svc.get_agent_definition(store, scope.org_id, model.agent_id)
            if agent is None:
                return guard.error(request, ctx, 404, "not_found", "agent definition not found")
            row = svc.create_session(
                store,
                organization_id=scope.org_id,
                agent_id=model.agent_id,
                title=model.title,
                actor=principal_id(scope),
            )
        except Exception as e:
            return _svc_error(request, ctx, e, guard)
        resp = dict(row) if isinstance(row, dict) else {"id": str(row)}
        _audit(
            request,
            ctx,
            "runtime_session_created",
            scope,
            {"session_id": resp.get("id"), "agent_id": model.agent_id},
        )
        guard.store_response(status=201, payload=resp, resource_id=str(resp.get("id") or ""))
        return JSONResponse(status_code=201, content=resp)

    @app.get("/api/v1/runtime/sessions")
    def list_sessions(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        limit, cursor, err = _list_params(request, ctx)
        if err is not None:
            return err
        agent_id = _q(request, "agent_id", 128)
        try:
            svc = _runtime_service()
            rows = svc.list_sessions(
                store,
                scope.org_id,
                agent_id=agent_id or None,
                created_by=None if scope.role == "operator" else principal_id(scope),
                limit=limit + 1,
                cursor=cursor,
            )
        except Exception as e:
            return _svc_error(request, ctx, e, None)
        items = [dict(r) for r in rows[:limit]]
        return {"items": items, "next_cursor": _page_cursor(rows, limit)}

    @app.get("/api/v1/runtime/sessions/{session_id}/messages")
    def list_session_messages(request: Request, session_id: str) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        limit, cursor, err = _list_params(request, ctx)
        if err is not None:
            return err
        try:
            svc = _runtime_service()
            session = svc.get_session(store, scope.org_id, session_id)
            if session is None or (
                scope.role != "operator"
                and str(session.get("created_by") or "") != principal_id(scope)
            ):
                return ctx.err(404, "not_found", "session not found", request)
            rows = svc.list_session_messages(
                store,
                scope.org_id,
                session_id,
                limit=limit + 1,
                cursor=cursor,
            )
        except Exception as e:
            return _svc_error(request, ctx, e, None)
        items = [dict(r) for r in rows[:limit]]
        # assistant-skill-cards-v1 — 실행별 마지막 최종 답(도구 호출 없음)에만 카드를 붙인다.
        # 저장된 과거 스냅샷이며 요청자 기준으로 다시 거른다. 카드가 없는 답은 키 없음.
        reader_id = str(scope.user_id or "") if scope.kind == "session" else ""
        last_final: dict[str, dict[str, Any]] = {}
        for item in items:
            if (
                item.get("role") == "assistant"
                and item.get("run_id")
                and str(item.get("content") or "").strip()
                and not storeio.loads_json(item.get("tool_calls"), [])
            ):
                last_final[str(item["run_id"])] = item
        for rid, item in last_final.items():
            cards = skill_cards.load_for_reader(
                store, scope.org_id, rid, reader_id, request.app.state.settings
            )
            if cards is not None:
                item["skill_cards"] = cards
        for item in items:  # 답의 근거 줄 → 화면용 원문 근거 목록(근거 없는 메시지는 키 없음)
            if item.get("role") == "assistant" and "근거:" in str(item.get("content") or ""):
                citations = describe_citations(store, scope.org_id, str(item["content"]))
                if citations:
                    item["citations"] = citations
        return {"items": items, "next_cursor": _page_cursor(rows, limit)}
