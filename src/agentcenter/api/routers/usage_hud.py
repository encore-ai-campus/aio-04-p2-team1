"""usage_hud 라우터 — spec 011 토큰 사용량 HUD 서버 API.

contracts/usage-hud-api.md:

- POST /api/v1/connectors/self/usage/report — connector Bearer 전용.
  본문 ≤256KB. 섹션(snapshots/token_daily/accounts/billing_screens/
  devstats)은 독립 검증 — 하나라도 오류가 있으면 422 + 섹션별 오류를
  반환하고 아무것도 저장하지 않는다(부분 적용 없음).
- GET /api/v1/usage/hud/{providers,tokens,accounts,alerts,devstats,
  status,events-export} — session/api_key, viewer+.
- GET/PUT /api/v1/usage/hud/prefs — GET은 viewer+, PUT은 operator+.
  prefs는 (org, user) 스코프 — api_key principal은 user_id="" 공유 행.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse

from ...services.usage_hud import events_export as events_mod
from ...services.usage_hud import logos as hud_logos
from ...services.usage_hud import service as hud
from ..deps import OrgScope, principal_id, require_org
from .collector_status import _connector_caller
from .observability_ingest import _rate_limit_ingest

# contracts/usage-hud-api.md — 보고 본문 상한(전역 1MB보다 촘촘한 전용 상한).
_BODY_MAX_BYTES = 256 * 1024


def _load_report_body(
    body: bytes, request: Request, ctx: Any
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """본문 크기 상한 + JSON object 파싱."""
    if len(body) > _BODY_MAX_BYTES:
        return None, ctx.err(413, "payload_too_large", "usage report exceeds 256KB", request)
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


def register(app: FastAPI, ctx: Any) -> None:
    @app.post("/api/v1/connectors/self/usage/report")
    async def post_usage_report(request: Request) -> Any:
        store = request.app.state.store
        conn, denied = _connector_caller(request, ctx, store)
        if denied is not None:
            return denied
        assert conn is not None

        org_id = str(conn.get("organization_id") or "")
        connector_id = str(conn.get("id") or "")
        machine_id = str(conn.get("machine_id") or "")
        scope = OrgScope(
            org_id=org_id,
            kind="connector",
            role="",
            connector_id=connector_id,
            machine_id=machine_id,
        )
        limited = _rate_limit_ingest(request, ctx, scope)
        if limited is not None:
            return limited

        body = await request.body()
        payload, err = _load_report_body(body, request, ctx)
        if err is not None:
            return err
        assert payload is not None

        cleaned, errors = hud.validate_report(payload)
        if errors:
            return ctx.err(
                422,
                "validation_failed",
                "usage report validation failed",
                request,
                details={"sections": errors},
            )

        # 첫 보고 여부 — 감사 로그는 상태 전이가 아니라 "보고 시작" 사실만
        # 남긴다(collector_status와 동일 정책, 주기 보고마다 감사 행 금지).
        first_report = not store.list_usage_snapshots(org_id, connector_id=connector_id)

        result = hud.ingest_report(
            store,
            organization_id=org_id,
            connector_id=connector_id,
            machine_id=machine_id,
            payload=cleaned,
        )

        if first_report and any(result["sections"].values()):
            ctx._audit(
                request,
                "usage_report_received",
                organization_id=org_id,
                actor_type="connector",
                actor_id=principal_id(scope),
                details={
                    "machine_id": machine_id,
                    "connector_id": connector_id,
                    "sections": result["sections"],
                },
            )
        return {"accepted": True, "sections": result["sections"]}

    # ---- Server → Web 조회 엔드포인트 (viewer+) ----

    @app.get("/api/v1/usage/hud/providers")
    def get_hud_providers(request: Request, machine_id: str | None = Query(default=None)) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        view = hud.build_providers_view(
            store,
            organization_id=scope.org_id,
            user_id=scope.user_id,
            machine_id=machine_id,
        )
        # 서빙 가능한 로고 id 목록 — 웹은 이 목록에 있는 base id만 <img>로 표시.
        view["icons"] = hud_logos.available_icons(
            hud_logos.icons_dir(request.app.state.settings)
        )
        return view

    @app.get("/api/v1/usage/hud/icons/{provider_id}")
    def get_hud_icon(request: Request, provider_id: str) -> Any:
        """프로바이더 로고 이미지 — manifest에 등록된 id만 서빙(경로 탐색 불가)."""
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        path = hud_logos.icon_file(
            hud_logos.icons_dir(request.app.state.settings), provider_id
        )
        if path is None:
            return ctx.err(404, "not_found", "icon not found", request)
        media_type = hud_logos.media_type_for(path)
        headers = {"X-Content-Type-Options": "nosniff"}
        if media_type == "image/svg+xml":
            # 외부 SVG는 스크립트를 담을 수 있다 — 직접 탐색 시 실행되지 않게
            # attachment로 내려받게 하고, <img> 서브리소스는 그대로 렌더된다.
            headers["Content-Disposition"] = "attachment"
        return FileResponse(path, media_type=media_type, headers=headers)

    @app.get("/api/v1/usage/hud/tokens")
    def get_hud_tokens(request: Request, days: int = Query(default=14)) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        return hud.build_tokens_view(store, organization_id=scope.org_id, days=days)

    @app.get("/api/v1/usage/hud/accounts")
    def get_hud_accounts(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        return hud.build_accounts_view(store, organization_id=scope.org_id)

    @app.get("/api/v1/usage/hud/alerts")
    def get_hud_alerts(request: Request, limit: int = Query(default=50)) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        return hud.build_alerts_view(store, organization_id=scope.org_id, limit=limit)

    @app.get("/api/v1/usage/hud/devstats")
    def get_hud_devstats(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        return hud.build_devstats_view(store, organization_id=scope.org_id)

    @app.get("/api/v1/usage/hud/status")
    def get_hud_status(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        return hud.build_status_view(store, organization_id=scope.org_id)

    @app.get("/api/v1/usage/hud/events-export")
    def get_hud_events_export(request: Request) -> Any:
        """events-export.json 다운로드 — EventsExport 포팅 문서."""
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        export = hud.build_events_export(store, organization_id=scope.org_id)
        return JSONResponse(
            content=export,
            headers={"content-disposition": (f'attachment; filename="{events_mod.FILE_NAME}"')},
        )

    # ---- prefs (GET viewer+, PUT operator+) ----

    @app.get("/api/v1/usage/hud/prefs")
    def get_hud_prefs(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        return hud.get_prefs(store, scope.org_id, scope.user_id)

    @app.put("/api/v1/usage/hud/prefs")
    async def put_hud_prefs(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="operator")
        if denied is not None:
            return denied
        assert scope is not None
        body = await request.body()
        if len(body) > _BODY_MAX_BYTES:
            return ctx.err(413, "payload_too_large", "prefs body exceeds 256KB", request)
        try:
            payload = json.loads(body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return ctx.err(422, "validation_failed", "request body must be a JSON object", request)
        if not isinstance(payload, dict):
            return ctx.err(422, "validation_failed", "request body must be a JSON object", request)
        try:
            prefs = hud.put_prefs(
                store,
                organization_id=scope.org_id,
                user_id=scope.user_id,
                body=payload,
            )
        except ValueError as e:
            return ctx.err(422, "validation_failed", str(e), request)
        ctx._audit(
            request,
            "usage_prefs_updated",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={"fields": sorted(payload.keys())},
        )
        return prefs
