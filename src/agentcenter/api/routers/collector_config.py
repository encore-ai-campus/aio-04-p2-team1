"""collector_config 라우터 — spec 009 US2 서버 주도 수집기 설정 채널.

contracts/collector-config.md:

- GET /api/v1/connectors/self/config — connector Bearer credential 전용.
  조직 config 문서 {version, config, updated_at}를 반환한다. org 행이
  없으면 version=1 기본 문서(404가 아님). `_rate_limit_ingest`와 동일
  정책의 레이트리밋을 적용한다.
- GET /api/v1/collector-config — session/api_key, viewer+. 조직 스코프의
  {version, config, updated_by, updated_at}.
- PUT /api/v1/collector-config — session/api_key, operator+,
  Idempotency-Key 필수. 본문 {config:{...}}를 services.collector_config가
  스키마 검증·정규화(알 수 없는 키 무시, poll/heartbeat 10~3600 클램프)
  하고 version을 단조 +1한다. 감사 `collector_config_updated`.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ...services import collector_config as cfg_svc
from ..deps import OrgScope, principal_id, require_org
from ..idempotency import IdempotencyGuard
from .observability_ingest import _rate_limit_ingest


def _self_connector(
    request: Request, ctx: Any, store: Any
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """커넥터 credential 전용 해석 — 조직 멤버 세션·API 키는 인정하지 않는다.

    skill_actions._connector_caller와 동일 계약: credential 원문은
    sha256 해시 조회로만 검증되고(revoked 포함), 조직·머신은 서버가
    credential 바인딩에서 도출한다."""
    conn = ctx._connector_credential(request)
    if conn is None:
        return None, ctx.err(401, "unauthorized", "connector credential required", request)
    if conn.get("revoked_at"):
        return None, ctx.err(401, "unauthorized", "connector credential revoked", request)
    if not str(conn.get("organization_id") or "") or not str(conn.get("id") or ""):
        return None, ctx.err(403, "forbidden", "no organization context", request)
    return conn, None


def register(app: FastAPI, ctx: Any) -> None:
    @app.get("/api/v1/connectors/self/config")
    def connector_self_config(request: Request) -> Any:
        store = request.app.state.store
        conn, denied = _self_connector(request, ctx, store)
        if denied is not None:
            return denied
        assert conn is not None
        org_id = str(conn["organization_id"])
        # 수집 주기 조회는 events/batch와 같은 ingest 버킷으로 제한한다 —
        # config 폴링(기본 5분)이 ingest 한도를 잠식하지 않는 수준의 빈도다.
        scope = OrgScope(
            org_id=org_id,
            kind="connector",
            role="",
            connector_id=str(conn["id"]),
            machine_id=str(conn.get("machine_id") or ""),
        )
        limited = _rate_limit_ingest(request, ctx, scope)
        if limited is not None:
            return limited
        return cfg_svc.self_config_document(store, org_id)

    @app.get("/api/v1/collector-config")
    def get_collector_config(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        return cfg_svc.config_document(store, scope.org_id)

    @app.put("/api/v1/collector-config")
    async def put_collector_config(request: Request) -> Any:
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
            return guard.error(
                request, ctx, 422, "validation_failed", "request body must be a JSON object"
            )
        if not isinstance(payload, dict):
            return guard.error(
                request, ctx, 422, "validation_failed", "request body must be a JSON object"
            )
        raw_config = payload.get("config")
        if not isinstance(raw_config, dict):
            return guard.error(
                request,
                ctx,
                422,
                "validation_failed",
                "config must be an object",
            )
        result = cfg_svc.update_config(
            store,
            scope.org_id,
            raw_config,
            updated_by=principal_id(scope),
        )
        ctx._audit(
            request,
            "collector_config_updated",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={
                "version": result["version"],
                "changed_keys": result["changed_keys"],
            },
        )
        resp = {
            "version": result["version"],
            "config": result["config"],
            "updated_at": result["updated_at"],
        }
        guard.store_response(status=200, payload=resp)
        return resp
