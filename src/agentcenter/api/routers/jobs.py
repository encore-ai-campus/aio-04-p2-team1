"""jobs 라우터 — 비동기 작업 상태 조회 (06_API §3).

- GET /api/v1/jobs/{job_id}: viewer+. 조직 스코프 검증 — 다른 조직의 job과
  organization_id가 빈 시스템 job은 조직 사용자에게 404로 응답한다
  (존재 비공개). 상태는 queued/running/completed/failed/cancelled —
  resource_id가 도메인 결과 식별자다.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request

from ..deps import require_org

_VISIBLE_STATES = ("queued", "running", "completed", "failed", "cancelled")


def _job_json(row: dict[str, Any]) -> dict[str, Any]:
    state = str(row.get("state") or "")
    return {
        "id": row.get("id"),
        "kind": row.get("kind") or "",
        "resource_id": row.get("resource_id") or "",
        "state": state if state in _VISIBLE_STATES else "unknown",
        "attempts": row.get("attempts"),
        "error_code": row.get("error_code") or "",
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def register(app: FastAPI, ctx: Any) -> None:
    @app.get("/api/v1/jobs/{job_id}")
    def get_job(request: Request, job_id: str) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        job = store.get_job(job_id)
        if job is None or str(job.get("organization_id") or "") != scope.org_id:
            return ctx.err(404, "not_found", "job not found", request)
        return _job_json(job)
