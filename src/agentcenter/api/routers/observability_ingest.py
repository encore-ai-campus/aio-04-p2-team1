"""observability_ingest 라우터 — 커넥터 전용 수집 엔드포인트 (spec 005 US1).

- POST /api/v1/heartbeats — connector Bearer 전용. 서버가 credential에서
  connector_id·organization_id·machine_id를 도출하고 connectors.last_seen_at만
  갱신한다. Run 상태·이벤트를 만들지 않는다. Idempotency-Key는 요구하지
  않는다(선택 적용 결정 — heartbeat는 본질적으로 멱등이며 재연결 폭주 시
  422로 차단하면 안 된다는 판단, spec Edge Cases NEEDS CLARIFICATION 해소).
- POST /api/v1/events/batch — connector Bearer 전용 + Idempotency-Key 필수
  (FR-OBS-020). 배치 크기 상한 초과·봉투 오류는 4xx, 항목 단위 스키마 위반은
  부분 수용(200 + results[].status=rejected/conflict/duplicate/unresolved).

두 엔드포인트 모두 본문의 organization_id/machine_id 주장을 거부한다 —
credential 바인딩이 유일한 진실이다(FR-OBS-001).
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ...services import connection as conn_svc
from ...services import ingestion
from ...services.connectors import MACHINE_NAME_MAX, _clean_machine_text
from ..deps import OrgScope, principal_id, resolve_scope
from ..idempotency import IdempotencyGuard

_CLAIMED_BINDING_FIELDS = ("organization_id", "machine_id", "connector_id")


def _connector_scope(request: Request, ctx: Any) -> tuple[OrgScope | None, JSONResponse | None]:
    """커넥터 전용 scope — kind=="connector"만 허용한다."""
    store = request.app.state.store
    scope = resolve_scope(request, ctx, store)
    if scope is None or scope.kind != "connector":
        return None, ctx.err(
            403,
            "forbidden",
            "observability ingestion requires connector credentials",
            request,
        )
    return scope, None


def _reject_claimed_bindings(
    request: Request,
    ctx: Any,
    scope: OrgScope,
    payload: dict[str, Any],
) -> JSONResponse | None:
    """본문의 조직·머신·커넥터 주장이 credential 바인딩과 다르면 403.

    일치하는 주장은 허용한다(클라이언트가 자기 바인딩을 에코하는 경우)."""
    for f in _CLAIMED_BINDING_FIELDS:
        claimed = payload.get(f)
        if claimed is None:
            continue
        if not isinstance(claimed, str):
            return ctx.err(422, "validation_failed", f"{f} must be a string", request)
        bound = {
            "organization_id": scope.org_id,
            "machine_id": scope.machine_id,
            "connector_id": scope.connector_id,
        }[f]
        if claimed.strip() and claimed.strip() != bound:
            ctx._audit(
                request,
                "observability_ingest_rejected",
                organization_id=scope.org_id,
                actor_type="connector",
                actor_id=principal_id(scope),
                decision="deny",
                reason="binding_claim_mismatch",
                details={"field": f},
            )
            return ctx.err(
                403,
                "forbidden",
                f"claimed {f} does not match connector binding",
                request,
            )
    return None


def _load_json_object(
    body: bytes, request: Request, ctx: Any
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    try:
        payload = json.loads(body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, ctx.err(
            422, "validation_failed", "request body must be a JSON object", request
        )
    if not isinstance(payload, dict):
        return None, ctx.err(
            422, "validation_failed", "request body must be a JSON object", request
        )
    return payload, None


def _rate_limit_ingest(
    request: Request, ctx: Any, scope: OrgScope
) -> JSONResponse | None:
    """커넥터별 수집 요청 레이트리밋 — observability_batch_per_minute.

    인메모리 슬라이딩 윈도우(appctx._rate_hit) — 단일 프로세스 인스턴스
    기준이다. 다중 인스턴스 배포에서는 인스턴스별로 독립 집계되므로
    실효 상한은 인스턴스 수만큼 완화된다(문서화된 한계 — 프록시 측
    제한과 병행 권장)."""
    settings = ctx_settings(request)
    try:
        per_minute = int(getattr(settings, "observability_batch_per_minute", 600))
    except (TypeError, ValueError):
        per_minute = 600
    if per_minute <= 0:
        return None  # 0 이하 = 제한 해제(운영 설정)
    if ctx._rate_hit(
        "observability_ingest",
        f"connector:{scope.connector_id}",
        60.0,
        per_minute,
    ):
        return ctx.err(429, "too_many_attempts", "rate limit exceeded", request)
    return None


def register(app: FastAPI, ctx: Any) -> None:
    @app.post("/api/v1/heartbeats")
    async def post_heartbeat(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = _connector_scope(request, ctx)
        if denied is not None:
            return denied
        assert scope is not None
        limited = _rate_limit_ingest(request, ctx, scope)
        if limited is not None:
            return limited
        body = await request.body()
        payload, err = _load_json_object(body, request, ctx)
        if err is not None:
            return err
        assert payload is not None
        binding_err = _reject_claimed_bindings(request, ctx, scope, payload)
        if binding_err is not None:
            return binding_err

        observations = payload.get("runtime_observations")
        if observations is not None and (
            not isinstance(observations, dict)
            or any(
                key not in {
                    "codex", "codex-desktop", "claude-code", "claude-desktop",
                    "antigravity", "antigravity-desktop",
                }
                or not isinstance(value, str)
                or value not in {"running", "stopped", "unknown"}
                for key, value in observations.items()
            )
        ):
            return ctx.err(422, "validation_failed", "invalid runtime observations", request)

        # 서버 수신 시각으로 last_seen_at만 갱신 — Run 상태·이벤트는 건드리지
        # 않는다(FR-OBS-005, SC-002). heartbeat 자체는 멱등이라
        # Idempotency-Key를 요구하지 않는다(선택 적용 결정).
        store.touch_connector_seen(scope.connector_id)
        connector = store.get_connector(scope.connector_id) or {}
        # 수집기가 실어 보내는 호스트명으로 머신 이름을 동기화한다 — 등록
        # 시점의 탐지 실패(unknown)가 영구 고정되는 것을 막는다. 무효 값은
        # 무시하고 heartbeat 자체는 항상 성공시킨다(이름 동기화는 부가 기능).
        raw_hostname = payload.get("hostname")
        if isinstance(raw_hostname, str):
            hostname = _clean_machine_text(raw_hostname)
            if 0 < len(hostname) <= MACHINE_NAME_MAX:
                machine = store.get_machine(scope.machine_id)
                if machine is not None and machine.get("name") != hostname:
                    store.sync_machine_name(scope.machine_id, hostname)
        if observations:
            store.update_runtime_observations(
                scope.connector_id, observations, str(connector["last_seen_at"])
            )
        now_state = conn_svc.connection_state_for(
            connector,
            stale_after_seconds=float(ctx_settings(request).conn_stale_after_seconds),
            offline_after_seconds=float(ctx_settings(request).conn_offline_after_seconds),
        )
        # 해당 머신의 connector-mode agent에 수신 시각·상태를 전파한다 —
        # manual agent는 연결 상태를 갖지 않으므로 건드리지 않는다.
        store.touch_machine_agents_seen(
            scope.org_id,
            scope.machine_id,
            last_seen_at=str(connector.get("last_seen_at") or ""),
            connection_state=now_state,
        )
        ctx._audit(
            request,
            "observability_heartbeat",
            organization_id=scope.org_id,
            actor_type="connector",
            actor_id=principal_id(scope),
            details={"machine_id": scope.machine_id},
        )
        return {
            "ok": True,
            "connector_id": scope.connector_id,
            "machine_id": scope.machine_id,
            "received_at": connector.get("last_seen_at"),
            "connection_state": now_state,
        }

    @app.post("/api/v1/events/batch")
    async def post_events_batch(request: Request) -> Any:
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
        events = payload.get("events")
        if not isinstance(events, list):
            return guard.error(
                request, ctx, 422, "validation_failed", "events must be an array"
            )
        max_events = int(settings.observability_batch_max_events)
        if len(events) > max_events:
            return guard.error(
                request,
                ctx,
                422,
                "validation_failed",
                f"events exceeds batch limit of {max_events}",
            )

        outcome = ingestion.process_batch(
            store,
            organization_id=scope.org_id,
            machine_id=scope.machine_id,
            connector_id=scope.connector_id,
            events=events,
            max_payload_bytes=int(settings.observability_event_payload_max_bytes),
        )
        resp = {
            "summary": outcome["summary"],
            "results": outcome["results"],
        }
        # batch 자체는 부분 수용 — 항목 오류는 200 + results로 보고한다.
        # 배치 수준 오류(크기·스키마 봉투)만 4xx다.
        ctx._audit(
            request,
            "observability_events_batch",
            organization_id=scope.org_id,
            actor_type="connector",
            actor_id=principal_id(scope),
            details={
                "machine_id": scope.machine_id,
                "total": len(events),
                **outcome["summary"],
            },
        )
        if any(
            result.get("status") == "rejected" and result.get("reason") == "internal_error"
            for result in outcome["results"]
        ):
            # 일시적 저장 실패를 완료 응답으로 캐시하면 동일 키의 재시도가
            # 실패 결과만 재생한다. 정상 항목은 이벤트 ID로 중복 방지한다.
            guard.release()
        else:
            guard.store_response(status=200, payload=resp)
        return resp


def ctx_settings(request: Request) -> Any:
    """request.app.state.settings — 테스트에서 주입된 Settings."""
    return request.app.state.settings
