"""사용자 피드백 (migration 12) — POST /api/v1/runtime/runs/{run_id}/feedback, GET .../feedback."""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from ....runtime.models import RuntimeFeedbackIn
from ...deps import principal_id, require_org
from ._common import (
    _LIMIT_MAX,
    _audit,
    _model_error,
    _parse_limit,
    _q,
)


def register(app: FastAPI, ctx: Any) -> None:
    # ---- 사용자 피드백 (migration 12) ----

    @app.post("/api/v1/runtime/runs/{run_id}/feedback")
    async def record_run_feedback(request: Request, run_id: str) -> Any:
        """메시지 단위 thumbs 기록 — (org, run, message_id) upsert라
        Idempotency-Key 없이 중복 클릭에 안전하다."""
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        run = store.get_run(run_id)
        # D11: viewer/approver는 본인이 만든 run에만 피드백을 남긴다(존재 여부도 숨김).
        if (
            run is None
            or str(run.get("organization_id") or "") != scope.org_id
            or (
                scope.role != "operator" and str(run.get("created_by") or "") != principal_id(scope)
            )
        ):
            return ctx.err(404, "not_found", "run not found", request)
        body = await request.body()
        try:
            payload = json.loads(body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return ctx.err(422, "validation_failed", "request body must be a JSON object", request)
        if not isinstance(payload, dict):
            return ctx.err(422, "validation_failed", "request body must be a JSON object", request)
        try:
            model = RuntimeFeedbackIn.model_validate(payload)
        except ValidationError as e:
            return _model_error(request, ctx, e, None)
        row = store.upsert_runtime_feedback(
            organization_id=scope.org_id,
            run_id=run_id,
            message_id=model.message_id,
            session_id=str(run.get("session_id") or ""),
            rating=model.rating,
            reason=model.reason,
            comment=model.comment,
            latency_ms=model.latency_ms,
            actor=principal_id(scope),
        )
        resp = dict(row)
        _audit(
            request,
            ctx,
            "runtime_feedback_recorded",
            scope,
            {
                "run_id": run_id,
                "message_id": model.message_id,
                "rating": model.rating,
            },
        )
        return JSONResponse(status_code=200, content=resp)

    @app.get("/api/v1/runtime/feedback")
    def list_feedback(request: Request) -> Any:
        """조직 스코프 피드백 목록 — run_id/rating 필터, updated_at DESC."""
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="operator")
        if denied is not None:
            return denied
        assert scope is not None
        limit, err = _parse_limit(request, ctx, max_limit=_LIMIT_MAX)
        if err is not None:
            return err
        run_id = _q(request, "run_id", 128)
        raw_rating = _q(request, "rating", 8)
        rating: int | None = None
        if raw_rating:
            try:
                rating = int(raw_rating)
            except ValueError:
                rating = 0
            if rating not in (-1, 1):
                return ctx.err(422, "validation_failed", "rating must be -1 or 1", request)
        items = store.list_runtime_feedback(
            organization_id=scope.org_id,
            run_id=run_id,
            rating=rating,
            limit=limit,
        )
        # 커서 기반 페이지네이션은 v2 — 현재는 limit 슬라이스만 반환한다.
        return {"items": items, "next_cursor": None}
