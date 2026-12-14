"""conflicts 라우터 — 중복·상충 검사 + 통합 후보 (spec 004, 06_API §4).

- POST /api/v1/conflict-checks          — {snapshot_id, asset_version_id},
    operator+ + Idempotency-Key → 202 {check_id, job_id, resource_id,
    resource_type, status_url}. 분석 대상(snapshot·version·rule_version)이
    생성 시점에 고정된다.
- GET  /api/v1/conflict-checks          — viewer+, status 필터 + cursor
    (created_at,id DESC).
- GET  /api/v1/conflict-checks/{id}     — viewer+, 조직 스코프. 검사 행 +
    conflicts 목록 + limitations(판정 한계) 반환.
- GET  /api/v1/conflicts                — viewer+, check_id·kind 필터.
- POST /api/v1/merge-proposals          — {source_version_ids[],
    snapshot_id?, rationale?}, operator+ + Idempotency-Key → 202 draft
    proposal + job. 원본 asset_versions는 변경하지 않는다.
- GET  /api/v1/merge-proposals          — viewer+, status 필터 + cursor.
- GET  /api/v1/merge-proposals/{id}     — viewer+, 조직 스코프. 후보·
    revision·diff·limitations·sources 요약 반환.
- PATCH /api/v1/merge-proposals/{id}    — operator+, {expected_version
    필수, rationale?, options?, candidate?} → 200. CAS + revision+1,
    새 후보 생성 job 접수, 옛 revision 연결 operation·승인 무효화.

권한: 쓰기 operator+, 조회 viewer+ (api_key는 operator 취급 — deps.py).
다른 조직의 check·proposal·snapshot·version은 404로 존재를 숨긴다.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ...services import conflict_check as check_svc
from ...services import merge_proposals as proposal_svc
from ...services.conflict_check import ConflictCheckError
from ...services.merge_proposals import MergeProposalError
from ..deps import principal_id, require_org
from ..idempotency import IdempotencyGuard
from ..pagination import next_cursor
from ..pagination import parse_cursor as _parse_cursor
from ..pagination import parse_limit as _parse_limit

# GET /conflict-checks/{id}에 포함하는 conflicts 상한 — 초과분은
# conflicts_truncated=true + conflicts_total(DB 집계)로 표시한다.
_DETAIL_CONFLICT_LIMIT = 500
_CHECK_STATUSES = frozenset({"queued", "running", "completed", "failed"})
_PROPOSAL_STATUSES = frozenset({"draft", "ready", "blocked", "applied"})


def _json_field(raw: Any, default: Any) -> Any:
    """store JSON TEXT 컬럼 → 파싱값. 파싱 실패는 default."""
    if raw is None:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return default
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def _check_json(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "organization_id": row.get("organization_id") or "",
        "snapshot_id": row.get("snapshot_id") or "",
        "asset_version_id": row.get("asset_version_id") or "",
        "rule_version": row.get("rule_version") or "",
        "job_id": row.get("job_id") or "",
        "status": row.get("status") or "",
        "limitations": _json_field(row.get("limitations"), []),
        "created_at": row.get("created_at"),
    }


def _conflict_json(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "organization_id": row.get("organization_id") or "",
        "check_id": row.get("check_id") or "",
        "kind": row.get("kind") or "",
        "left_ref": row.get("left_ref") or "",
        "right_ref": row.get("right_ref") or "",
        "evidence": _json_field(row.get("evidence"), {}),
        "severity": row.get("severity") or "",
        "review_status": row.get("review_status") or "",
        "created_at": row.get("created_at"),
    }


def _proposal_json(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "organization_id": row.get("organization_id") or "",
        "source_version_ids": _json_field(row.get("source_version_ids"), []),
        "snapshot_id": row.get("snapshot_id") or "",
        "revision": row.get("revision"),
        "candidate_version_id": row.get("candidate_version_id") or "",
        "diff_ref": row.get("diff_ref") or "",
        "rationale": row.get("rationale") or "",
        "status": row.get("status") or "",
        "version": row.get("version"),
        "job_id": row.get("job_id") or "",
        "created_by": row.get("created_by") or "",
        "limitations": _json_field(row.get("limitations"), []),
        "options": _json_field(row.get("options"), {}),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _proposal_detail(store: Any, organization_id: str, row: dict[str, Any]) -> dict[str, Any]:
    """GET /merge-proposals/{id} — 기본 필드 + sources 요약 + diff."""
    resp = _proposal_json(row)
    sources: list[dict[str, Any]] = []
    for vid in resp["source_version_ids"]:
        try:
            version, asset = check_svc.resolve_version_with_asset(store, organization_id, str(vid))
        except ConflictCheckError:
            sources.append({"asset_version_id": str(vid), "resolvable": False})
            continue
        sources.append(
            {
                "asset_version_id": str(version.get("id") or ""),
                "asset_id": str((asset or {}).get("id") or ""),
                "name": str((asset or {}).get("name") or ""),
                "content_hash": str(version.get("content_hash") or ""),
                "license": str((asset or {}).get("license") or ""),
                "resolvable": True,
            }
        )
    resp["sources"] = sources
    candidate_id = str(row.get("candidate_version_id") or "")
    diff: Any = []
    if candidate_id:
        version = store.get_asset_version(candidate_id)
        manifest = _json_field((version or {}).get("manifest"), {})
        merge = manifest.get("merge") if isinstance(manifest, dict) else None
        if isinstance(merge, dict) and isinstance(merge.get("diff"), list):
            diff = merge["diff"]
    resp["diff"] = diff
    return resp


def _check_error(request: Request, ctx: Any, exc: ConflictCheckError) -> JSONResponse:
    if exc.reason == "not_found":
        return ctx.err(404, "not_found", str(exc), request)
    return ctx.err(422, "validation_failed", str(exc), request)


def _proposal_error(request: Request, ctx: Any, exc: MergeProposalError) -> JSONResponse:
    if exc.reason == "not_found":
        return ctx.err(404, "not_found", str(exc), request)
    if exc.reason in ("invalid_state", "version_conflict"):
        return ctx.err(409, exc.reason, str(exc), request)
    return ctx.err(422, "validation_failed", str(exc), request)


def _parse_body(
    request: Request, body: bytes, ctx: Any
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


def _begin_guard(request: Request, store: Any, scope: Any, body: bytes) -> Any:
    return IdempotencyGuard.begin(
        request,
        store,
        principal_id=principal_id(scope),
        route=f"{request.method} {request.url.path}",
        body=body,
    )


def register(app: FastAPI, ctx: Any) -> None:
    @app.post("/api/v1/conflict-checks")
    async def create_conflict_check_route(request: Request) -> Any:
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
        payload, err = _parse_body(request, body, ctx)
        if err is not None:
            guard.release()
            return err
        assert payload is not None
        try:
            result = check_svc.create_conflict_check(
                store,
                organization_id=scope.org_id,
                snapshot_id=str(payload.get("snapshot_id") or ""),
                asset_version_id=str(payload.get("asset_version_id") or ""),
                created_by=principal_id(scope),
            )
        except ConflictCheckError as e:
            guard.release()
            return _check_error(request, ctx, e)
        check = result["check"]
        job = result["job"]
        resp = {
            "check_id": check.get("id"),
            "job_id": job.get("id"),
            "resource_id": str(check.get("id") or ""),
            "resource_type": "conflict_check",
            "status_url": f"/api/v1/conflict-checks/{check.get('id')}",
            "status": "queued",
        }
        ctx._audit(
            request,
            "conflict_check_queued",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={
                "check_id": check.get("id"),
                "job_id": job.get("id"),
                "snapshot_id": check.get("snapshot_id"),
                "asset_version_id": check.get("asset_version_id"),
            },
        )
        guard.store_response(status=202, payload=resp, resource_id=str(check["id"]))
        return JSONResponse(status_code=202, content=resp)

    @app.get("/api/v1/conflict-checks")
    def list_conflict_checks(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        limit, err = _parse_limit(request, ctx)
        if err is not None:
            return err
        cursor, err = _parse_cursor(request, ctx)
        if err is not None:
            return err
        status = (request.query_params.get("status") or "").strip()
        if status and status not in _CHECK_STATUSES:
            return ctx.err(
                422,
                "validation_failed",
                f"status must be one of {sorted(_CHECK_STATUSES)}",
                request,
                details={"field": "status"},
            )
        # store는 n+1 행을 돌려준다 — 여기서 한 페이지로 자른다.
        rows = store.list_conflict_checks(
            scope.org_id, status=status, limit=limit + 1, cursor=cursor
        )
        page = rows[:limit]
        nc = next_cursor(
            rows,
            limit,
            key=lambda r: (str(r.get("created_at") or ""), str(r.get("id") or "")),
        )
        return {"items": [_check_json(r) for r in page], "next_cursor": nc}

    @app.get("/api/v1/conflict-checks/{check_id}")
    def get_conflict_check(check_id: str, request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        try:
            check = check_svc.get_conflict_check_or_error(store, scope.org_id, check_id)
        except ConflictCheckError as e:
            return _check_error(request, ctx, e)
        resp = _check_json(check)
        conflicts = store.list_conflicts(
            scope.org_id, check_id=check_id, limit=_DETAIL_CONFLICT_LIMIT
        )
        resp["conflicts"] = [_conflict_json(c) for c in conflicts]
        # 건수는 잘린 목록이 아니라 DB 집계에서 온다 — 500건 초과 시
        # 목록은 일부만 보여도 분포는 정확하다.
        resp["conflict_counts"] = store.count_conflicts_by_kind(
            scope.org_id, check_id=check_id
        )
        resp["conflicts_total"] = sum(resp["conflict_counts"].values())
        resp["conflicts_truncated"] = resp["conflicts_total"] > len(conflicts)
        return resp

    @app.get("/api/v1/conflicts")
    def list_conflicts(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        limit, err = _parse_limit(request, ctx)
        if err is not None:
            return err
        cursor, err = _parse_cursor(request, ctx)
        if err is not None:
            return err
        check_id = (request.query_params.get("check_id") or "").strip()
        kind = (request.query_params.get("kind") or "").strip()
        # store는 n+1 행을 돌려준다 — 여기서 한 페이지로 자른다.
        rows = store.list_conflicts(
            scope.org_id,
            check_id=check_id,
            kind=kind,
            limit=limit + 1,
            cursor=cursor,
        )
        page = rows[:limit]
        nc = next_cursor(
            rows,
            limit,
            key=lambda r: (str(r.get("created_at") or ""), str(r.get("id") or "")),
        )
        return {"items": [_conflict_json(r) for r in page], "next_cursor": nc}

    @app.post("/api/v1/merge-proposals")
    async def create_merge_proposal_route(request: Request) -> Any:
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
        payload, err = _parse_body(request, body, ctx)
        if err is not None:
            guard.release()
            return err
        assert payload is not None
        try:
            result = proposal_svc.create_merge_proposal(
                store,
                organization_id=scope.org_id,
                source_version_ids=payload.get("source_version_ids"),
                snapshot_id=str(payload.get("snapshot_id") or ""),
                rationale=str(payload.get("rationale") or ""),
                created_by=principal_id(scope),
            )
        except MergeProposalError as e:
            guard.release()
            return _proposal_error(request, ctx, e)
        proposal = result["proposal"]
        job = result["job"]
        resp = {
            "proposal_id": proposal.get("id"),
            "job_id": job.get("id"),
            "resource_id": str(proposal.get("id") or ""),
            "resource_type": "merge_proposal",
            "status_url": f"/api/v1/merge-proposals/{proposal.get('id')}",
            "status": "draft",
        }
        ctx._audit(
            request,
            "merge_proposal_created",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={
                "proposal_id": proposal.get("id"),
                "job_id": job.get("id"),
                "source_count": len(_json_field(proposal.get("source_version_ids"), [])),
            },
        )
        guard.store_response(status=202, payload=resp, resource_id=str(proposal["id"]))
        return JSONResponse(status_code=202, content=resp)

    @app.get("/api/v1/merge-proposals")
    def list_merge_proposals(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        limit, err = _parse_limit(request, ctx)
        if err is not None:
            return err
        cursor, err = _parse_cursor(request, ctx)
        if err is not None:
            return err
        status = (request.query_params.get("status") or "").strip()
        if status and status not in _PROPOSAL_STATUSES:
            return ctx.err(
                422,
                "validation_failed",
                f"status must be one of {sorted(_PROPOSAL_STATUSES)}",
                request,
                details={"field": "status"},
            )
        rows = store.list_merge_proposals(
            scope.org_id, status=status, limit=limit + 1, cursor=cursor
        )
        page = rows[:limit]
        nc = next_cursor(
            rows,
            limit,
            key=lambda r: (str(r.get("created_at") or ""), str(r.get("id") or "")),
        )
        return {"items": [_proposal_json(r) for r in page], "next_cursor": nc}

    @app.get("/api/v1/merge-proposals/{proposal_id}")
    def get_merge_proposal(proposal_id: str, request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        try:
            proposal = proposal_svc.get_proposal_or_error(store, scope.org_id, proposal_id)
        except MergeProposalError as e:
            return _proposal_error(request, ctx, e)
        return _proposal_detail(store, scope.org_id, proposal)

    @app.patch("/api/v1/merge-proposals/{proposal_id}")
    async def patch_merge_proposal(proposal_id: str, request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="operator")
        if denied is not None:
            return denied
        assert scope is not None
        body = await request.body()
        payload, err = _parse_body(request, body, ctx)
        if err is not None:
            return err
        assert payload is not None
        expected = payload.get("expected_version")
        if not isinstance(expected, int) or isinstance(expected, bool):
            return ctx.err(
                422,
                "validation_failed",
                "expected_version is required and must be an integer",
                request,
                details={"field": "expected_version"},
            )
        try:
            result = proposal_svc.patch_merge_proposal(
                store,
                organization_id=scope.org_id,
                proposal_id=proposal_id,
                expected_version=expected,
                rationale=(str(payload["rationale"]) if "rationale" in payload else None),
                options=payload.get("options"),
                candidate=payload.get("candidate"),
                actor_id=principal_id(scope),
                request_id=str(request.headers.get("x-request-id") or ""),
            )
        except MergeProposalError as e:
            return _proposal_error(request, ctx, e)
        proposal = result["proposal"]
        job = result["job"]
        resp = _proposal_json(proposal)
        resp["job_id"] = job.get("id")
        resp["revision"] = proposal.get("revision")
        ctx._audit(
            request,
            "merge_proposal_patched",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={
                "proposal_id": proposal.get("id"),
                "revision": proposal.get("revision"),
                "job_id": job.get("id"),
            },
        )
        return JSONResponse(status_code=200, content=resp)
