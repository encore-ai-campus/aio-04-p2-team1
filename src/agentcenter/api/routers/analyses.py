"""analyses 라우터 — README 한국어 분석 (06_API §3, spec US3).

- POST /api/v1/readme-analyses {asset_version_id, target_language=ko}
  operator+ + Idempotency-Key → 202 {analysis_id, job_id}
  (202는 분석 완료가 아니다 — job이 비동기로 분석을 수행).
- GET  /api/v1/readme-analyses/{analysis_id} — viewer+,
  요약·번역·원문 링크·커밋·해시·읽은 범위(covered_ranges)·미확인 표시.
  다른 조직의 분석은 404(존재 은닉).

분석 실행은 workers/jobs.py 레지스트리의 JOB_KIND="readme_analysis"
핸들러(services/readme_analysis.py)가 담당한다.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ...services.readme_analysis import AnalysisInputError, enqueue_analysis
from ..deps import principal_id, require_org
from ..idempotency import IdempotencyGuard

_ID_MAX = 128


def _json_field(value: Any) -> Any:
    """스토어의 JSON TEXT 컬럼 → 파싱된 값. 파싱 실패 시 원문 유지."""
    if value is None:
        return None
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(str(value))
    except (TypeError, ValueError):
        return value


def _version_commit(store: Any, analysis: dict[str, Any]) -> str:
    """분석 대상 asset_version의 source_ref(커밋/불변 hash) 조회."""
    version = store.get_asset_version(str(analysis.get("asset_version_id") or ""))
    if version is None:
        return ""
    return str(version.get("source_ref") or "")


def _analysis_json(store: Any, row: dict[str, Any]) -> dict[str, Any]:
    """readme_analyses 행 → API 응답 (06 §3: 요약·번역·원문 링크·해시·
    읽은 범위·미확인). summary는 서비스가 쓴 JSON — 파싱해 구조로 반환."""
    summary_raw = row.get("summary") or ""
    summary: Any = _json_field(summary_raw)
    unverified: list[str] = []
    partial = False
    if isinstance(summary, dict):
        unverified = [str(u) for u in summary.get("unverified") or []]
    covered = _json_field(row.get("covered_ranges"))
    if isinstance(covered, list):
        partial = any(isinstance(r, dict) and r.get("covered") is False for r in covered)
    return {
        "id": str(row.get("id") or ""),
        "analysis_id": str(row.get("id") or ""),
        "organization_id": str(row.get("organization_id") or ""),
        "asset_version_id": str(row.get("asset_version_id") or ""),
        "language": str(row.get("language") or ""),
        "status": str(row.get("status") or ""),
        "source_hash": str(row.get("source_hash") or ""),
        "source_link": str(row.get("source_link") or ""),
        "commit": _version_commit(store, row),
        "summary": summary,
        "translation": str(row.get("translation") or ""),
        "covered_ranges": covered if isinstance(covered, list) else [],
        "model_version": str(row.get("model_version") or ""),
        "job_id": str(row.get("job_id") or ""),
        "unverified": unverified,
        "partial": partial or str(row.get("status") or "") == "partial",
        "created_at": row.get("created_at"),
    }


def _input_error(request: Request, ctx: Any, exc: AnalysisInputError) -> JSONResponse:
    """AnalysisInputError.reason → HTTP 상태 매핑."""
    if exc.reason == "not_found":
        return ctx.err(404, "not_found", "asset_version not found", request)
    if exc.reason == "unsupported_language":
        return ctx.err(422, "validation_failed", str(exc), request)
    if exc.reason == "llm_not_configured":
        return ctx.err(
            503, "llm_not_configured", "external model analysis is not configured", request
        )
    return ctx.err(422, "validation_failed", str(exc), request)


def register(app: FastAPI, ctx: Any) -> None:
    @app.post("/api/v1/readme-analyses")
    async def create_readme_analysis(request: Request) -> Any:
        store = request.app.state.store
        settings = request.app.state.settings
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
            guard.release()
            return ctx.err(422, "validation_failed", "request body must be a JSON object", request)
        if not isinstance(payload, dict):
            guard.release()
            return ctx.err(422, "validation_failed", "request body must be a JSON object", request)
        asset_version_id = payload.get("asset_version_id")
        if not isinstance(asset_version_id, str) or not asset_version_id.strip():
            guard.release()
            return ctx.err(
                422,
                "validation_failed",
                "asset_version_id is required",
                request,
                details={"field": "asset_version_id"},
            )
        target_language = payload.get("target_language", "ko")
        if not isinstance(target_language, str):
            guard.release()
            return ctx.err(
                422,
                "validation_failed",
                "target_language must be a string",
                request,
                details={"field": "target_language"},
            )
        try:
            result = enqueue_analysis(
                store,
                settings,
                organization_id=scope.org_id,
                asset_version_id=asset_version_id.strip()[:_ID_MAX],
                target_language=target_language.strip() or "ko",
            )
        except AnalysisInputError as e:
            guard.release()
            return _input_error(request, ctx, e)
        ctx._audit(
            request,
            "readme_analysis_enqueued",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={
                "analysis_id": result["analysis_id"],
                "job_id": result["job_id"],
                "asset_version_id": asset_version_id,
            },
        )
        resp = {
            "analysis_id": result["analysis_id"],
            # 06 §1 비동기 계약 — 202는 resource_id/resource_type/status_url을
            # 포함해 클라이언트가 결과 위치를 추적할 수 있게 한다.
            "resource_id": result["analysis_id"],
            "resource_type": "readme_analysis",
            "status_url": f"/api/v1/readme-analyses/{result['analysis_id']}",
            "job_id": result["job_id"],
            "status": result["status"],
        }
        guard.store_response(status=202, payload=resp, resource_id=result["analysis_id"])
        return JSONResponse(status_code=202, content=resp)

    @app.get("/api/v1/readme-analyses/{analysis_id}")
    def get_readme_analysis(request: Request, analysis_id: str) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        row = store.get_readme_analysis(analysis_id)
        if row is None or str(row.get("organization_id") or "") != scope.org_id:
            return ctx.err(404, "not_found", "readme analysis not found", request)
        return _analysis_json(store, row)
