"""conversation_ingest 라우터 — 대화 턴 수집 (1209-SV02).

POST /api/v1/conversations/turns — connector Bearer 전용 + Idempotency-Key 필수.
세션 메타와 턴 묶음을 받아 턴마다 inserted|unchanged|updated|rejected로 응답한다.
봉투 오류만 4xx이고 턴 단위 오류는 200 + results(부분 수용).
본문 텍스트는 감사 기록에 남기지 않는다(건수만).
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ...services import conversations as conv_svc
from ..deps import principal_id
from ..idempotency import IdempotencyGuard
from .observability_ingest import (
    _connector_scope,
    _load_json_object,
    _rate_limit_ingest,
    _reject_claimed_bindings,
    ctx_settings,
)


def register(app: FastAPI, ctx: Any) -> None:
    @app.post("/api/v1/conversations/turns")
    async def post_conversation_turns(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = _connector_scope(request, ctx)
        if denied is not None:
            return denied
        assert scope is not None
        limited = _rate_limit_ingest(request, ctx, scope)
        if limited is not None:
            return limited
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
        payload, err = _load_json_object(body, request, ctx)
        if err is not None:
            guard.release()
            return err
        assert payload is not None
        binding_err = _reject_claimed_bindings(request, ctx, scope, payload)
        if binding_err is not None:
            guard.release()
            return binding_err

        settings = ctx_settings(request)
        try:
            outcome = conv_svc.process_turns(
                store,
                organization_id=scope.org_id,
                machine_id=scope.machine_id,
                connector_id=scope.connector_id,
                payload=payload,
                max_turns=int(settings.conversation_batch_max_turns),
                max_chars=int(settings.conversation_text_max_chars),
                retention_days=int(settings.conversation_retention_days),
            )
        except conv_svc.ConversationEnvelopeError as e:
            return guard.error(request, ctx, 422, "validation_failed", str(e))

        resp = {
            "summary": outcome["summary"],
            "results": outcome["results"],
            "agent_session_id": outcome["agent_session_id"],
        }
        ctx._audit(
            request,
            "conversation_turns_batch",
            organization_id=scope.org_id,
            actor_type="connector",
            actor_id=principal_id(scope),
            details={
                "machine_id": scope.machine_id,
                "agent_session_id": outcome["agent_session_id"],
                "total": len(payload.get("turns") or []),
                **outcome["summary"],
            },
        )
        if any(r.get("reason") == "internal_error" for r in outcome["results"]):
            # 일시적 저장 실패를 완료 응답으로 캐시하면 같은 키의 재시도가
            # 실패만 재생한다. 저장된 턴은 content_hash로 중복 방지된다.
            guard.release()
        else:
            guard.store_response(status=200, payload=resp)
        return resp
