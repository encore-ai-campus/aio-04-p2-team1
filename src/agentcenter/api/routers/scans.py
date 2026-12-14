"""scans 라우터 — 정적 위험 검사 (06_API §3, spec US4).

- POST /api/v1/scans        — {asset_version_id}, Idempotency-Key,
                              operator+, 202 + scan_id + job_id.
                              kind='asset_scan' job을 큐에 넣고
                              scan_reports(status=queued, content_hash·
                              rule_version 결합 키 기록)를 생성한다.
- GET  /api/v1/scans/{id}   — viewer+, 조직 스코프. 상태·위험·완전성·
                              근거(findings)·미검사(uninspected)·규칙
                              버전 반환. 다른 조직·부재는 404.
- POST /api/v1/operations/{id}/scan — US5(operations)에서 구현 —
                              본 라우터 범위 밖.

계약 메모:
- scan 상태 queued/running/completed/failed/timed_out, 위험
  low/medium/high/critical/unknown, 완전성 complete/partial/unknown —
  어휘는 06_API §3·07_DB §5 정본.
- 매 POST는 새 scan_reports 행+새 job을 만든다 — content_hash·
  rule_version이 다르면 기존 결과 재사용 금지(UT-014)이므로 요청마다
  재검사하는 것이 항상 안전하다(동일 입력 재사용은 후속 최적화).
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ...services.rules import RULE_SET_VERSION
from ...services.scanner import JOB_KIND
from ..deps import principal_id, require_org
from ..idempotency import IdempotencyGuard

_SCAN_STATUSES = frozenset({"queued", "running", "completed", "failed", "timed_out"})
_RISKS = frozenset({"low", "medium", "high", "critical", "unknown"})
_COMPLETENESS = frozenset({"complete", "partial", "unknown"})


def _json_list_field(raw: Any) -> list[Any]:
    """store JSON TEXT 컬럼 → list. 파싱 실패는 빈 목록(데이터 결함을
    API 표면으로 새지 않게 한다 — 원본은 DB에 남는다)."""
    if isinstance(raw, list):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return []
    return value if isinstance(value, list) else []


def _scan_json(row: dict[str, Any]) -> dict[str, Any]:
    status = str(row.get("status") or "")
    risk = str(row.get("risk") or "")
    completeness = str(row.get("completeness") or "")
    findings_list = _json_list_field(row.get("findings"))
    return {
        "id": row.get("id"),
        "asset_version_id": row.get("asset_version_id") or "",
        "content_hash": row.get("content_hash") or "",
        "rule_version": row.get("rule_version") or "",
        "status": status if status in _SCAN_STATUSES else "failed",
        "risk": risk if risk in _RISKS else "unknown",
        "completeness": completeness if completeness in _COMPLETENESS else "unknown",
        "findings": findings_list,
        "uninspected": _json_list_field(row.get("uninspected")),
        "job_id": row.get("job_id") or "",
        # 구버전 행(0)은 잘린 목록 길이로 폴백 — 레이더 카드와 같은 규칙.
        "finding_count": int(row.get("finding_count") or 0) or len(findings_list),
        "findings_truncated": bool(row.get("findings_truncated") or 0),
        "created_at": row.get("created_at"),
    }


def _parse_body(request: Request, body: bytes, ctx: Any) -> tuple[dict[str, Any] | None, Any]:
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
    @app.post("/api/v1/scans")
    async def create_scan(request: Request) -> Any:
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
        payload, err = _parse_body(request, body, ctx)
        if err is not None:
            guard.release()
            return err
        assert payload is not None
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
        asset_version_id = asset_version_id.strip()

        # 자산 버전 존재 + 조직 스코프 — asset_versions는 조직 컬럼이
        # 없으므로 소속 asset.organization_id로 판정한다. 공개 카탈로그
        # 자산(org='')은 어느 조직이든 검사할 수 있다(GET /assets와 같은
        # 규칙) — 그 외 조직 자산은 교차 조직 404로 존재를 숨긴다.
        version = store.get_asset_version(asset_version_id)
        if version is None:
            guard.release()
            return ctx.err(404, "not_found", "asset version not found", request)
        asset = store.get_asset(str(version.get("asset_id") or ""))
        asset_org = str((asset or {}).get("organization_id") or "")
        if asset is None or asset_org not in ("", scope.org_id):
            guard.release()
            return ctx.err(404, "not_found", "asset version not found", request)

        # 스캔 job 큐 등록 — resource_id=asset_version_id(스캔 대상),
        # report.job_id가 report→job 링크. job 선행 생성 후 report가
        # job_id를 참조한다(jobs 테이블에 payload 컬럼 없음). 둘은 원자적으로
        # 만들어 job/report가 한쪽만 남는 상태를 방지한다.
        # DEFER: 조직별 동시 스캔 job 수 제한(레이트 리밋)은 스펙 결정이
        # 필요해 보류 — job 생성 지점에 주석만 남긴다(리뷰 지적).
        with store.tx():
            job = store.create_job(
                JOB_KIND,
                organization_id=scope.org_id,
                resource_id=asset_version_id,
            )
            report = store.create_scan_report(
                organization_id=scope.org_id,
                asset_version_id=asset_version_id,
                content_hash=str(version.get("content_hash") or ""),
                rule_version=RULE_SET_VERSION,
                status="queued",
                job_id=str(job["id"]),
            )
        resp = {
            "scan_id": report["id"],
            # 06 §1 비동기 계약 — 202는 resource_id/resource_type/status_url을
            # 포함해 클라이언트가 결과 위치를 추적할 수 있게 한다.
            "resource_id": str(report["id"]),
            "resource_type": "scan_report",
            "status_url": f"/api/v1/scans/{report['id']}",
            "job_id": job["id"],
            "asset_version_id": asset_version_id,
            "status": "queued",
        }
        ctx._audit(
            request,
            "scan_queued",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={
                "scan_id": report["id"],
                "job_id": job["id"],
                "asset_version_id": asset_version_id,
                "rule_version": RULE_SET_VERSION,
            },
        )
        guard.store_response(status=202, payload=resp, resource_id=str(report["id"]))
        return JSONResponse(status_code=202, content=resp)

    @app.get("/api/v1/scans/{scan_id}")
    def get_scan(request: Request, scan_id: str) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        report = store.get_scan_report(scan_id)
        if report is None or str(report.get("organization_id") or "") != scope.org_id:
            return ctx.err(404, "not_found", "scan not found", request)
        return _scan_json(report)
