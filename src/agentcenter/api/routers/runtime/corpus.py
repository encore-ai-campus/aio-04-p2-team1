"""Corpus (RAG) — POST/GET /api/v1/runtime/corpus/documents, DELETE .../{id}."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from ....runtime.models import CorpusDocumentIn
from ...deps import principal_id, require_org
from ._common import (
    _audit,
    _begin_guard,
    _json_body,
    _list_params,
    _model_error,
    _page_cursor,
    _runtime_service,
    _svc_error,
)


def register(app: FastAPI, ctx: Any) -> None:
    # ---- Corpus (RAG) ----

    @app.post("/api/v1/runtime/corpus/documents", status_code=201)
    async def create_corpus_document(request: Request) -> Any:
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
            model = CorpusDocumentIn.model_validate(payload)
        except ValidationError as e:
            return _model_error(request, ctx, e, guard)
        try:
            svc = _runtime_service()
            # ingest는 임베딩 httpx 호출(동기)을 포함 — 이벤트 루프 블로킹
            # 방지를 위해 스레드로 오프로드한다(runs.py judge 경로와 동일).
            row = await asyncio.to_thread(
                svc.create_corpus_document,
                store,
                organization_id=scope.org_id,
                actor=principal_id(scope),
                title=model.title,
                source_ref=model.source_ref,
                content=model.content,
            )
        except Exception as e:
            return _svc_error(request, ctx, e, guard)
        resp = dict(row) if isinstance(row, dict) else {"id": str(row)}
        _audit(
            request,
            ctx,
            "runtime_corpus_document_created",
            scope,
            {"document_id": resp.get("id"), "source_ref": model.source_ref},
        )
        guard.store_response(status=201, payload=resp, resource_id=str(resp.get("id") or ""))
        return JSONResponse(status_code=201, content=resp)

    @app.get("/api/v1/runtime/corpus/documents")
    def list_corpus_documents(request: Request) -> Any:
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
            rows = svc.list_corpus_documents(
                store,
                scope.org_id,
                limit=limit + 1,
                cursor=cursor,
            )
        except Exception as e:
            return _svc_error(request, ctx, e, None)
        items = [dict(r) for r in rows[:limit]]
        return {"items": items, "next_cursor": _page_cursor(rows, limit)}

    @app.delete("/api/v1/runtime/corpus/documents/{document_id}")
    async def delete_corpus_document(request: Request, document_id: str) -> Any:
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
            deleted = svc.delete_corpus_document(
                store, scope.org_id, document_id, actor=principal_id(scope)
            )
        except Exception as e:
            return _svc_error(request, ctx, e, guard)
        if not deleted:
            return guard.error(request, ctx, 404, "not_found", "corpus document not found")
        resp = {"id": document_id, "deleted": True}
        _audit(
            request,
            ctx,
            "runtime_corpus_document_deleted",
            scope,
            {"document_id": document_id},
        )
        guard.store_response(status=200, payload=resp, resource_id=document_id)
        return resp
