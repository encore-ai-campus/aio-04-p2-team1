"""assets 라우터 — 자산 카탈로그·import (06_API §3, spec US1).

- GET  /api/v1/assets            — query/type/provider/cursor/limit
                                   (기본 50·최대 200). 조직 자산 + 공개
                                   카탈로그. cursor는 (created_at,id) 키셋.
- GET  /api/v1/assets/{asset_id} — 출처·버전·권한·호환성·README 참조.
                                   다른 조직 자산은 404(존재 비공개).
- POST /api/v1/asset-imports     — {source_url, ref}, operator+,
                                   Idempotency-Key 필수(§1.2). 202 +
                                   job_id + resource_id(완료 시
                                   asset_version_id로 확정).
- GET/POST /api/v1/asset-sources — 허용 출처 조회(operator 읽기 가능,
                                   등록은 operator+). 계약 §3에 경로가
                                   명시되지 않아 설계 결정으로 추가 —
                                   sources 테이블 관리 진입점(T019).

권한: 조회 viewer+, import·출처 등록 operator+ (04 §4 "출처 import는
허용 사용자만", api_key는 operator 취급 — deps.py).
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ...services import korean_content, skill_candidates, skill_governance, skill_review
from ...services.catalog import (
    AssetImportError,
    asset_extras,
    enqueue_import,
)
from ...services.korean_contract import Violation, decode
from ...services.skill_registration import evaluate_version, registration_status
from ..deps import principal_id, require_org
from ..idempotency import IdempotencyGuard
from ..pagination import next_cursor
from ..pagination import parse_cursor as _parse_cursor
from ..pagination import parse_limit as _parse_limit

_DETAIL_VERSION_LIMIT = 200

# AssetImportError.reason → HTTP 매핑. allowlist/스킴/자격증명 정책 위반은
# 클라이언트가 고칠 수 있는 요청 문제라 403/422로 구분한다 — fetch·추출
# 실패는 job 안에서 발생하므로 여기 오지 않는다.
_IMPORT_ERROR_STATUS = {
    "validation_failed": (422, "validation_failed"),
    "invalid_url": (422, "validation_failed"),
    "not_allowed_scheme": (422, "validation_failed"),
    "credentials_in_url": (422, "validation_failed"),
    "host_not_allowed": (403, "asset_source_not_allowed"),
}


def _import_err(request: Request, ctx: Any, exc: AssetImportError) -> JSONResponse:
    status, code = _IMPORT_ERROR_STATUS.get(exc.reason, (422, "validation_failed"))
    return ctx.err(status, code, str(exc), request)


def _json_field(row: dict[str, Any], key: str) -> Any:
    """JSON TEXT 컬럼을 응답용 파싱 — 깨진 값은 원문 대신 빈 컨테이너."""
    raw = row.get(key)
    if not raw:
        return {} if key == "manifest" else []
    try:
        return json.loads(str(raw))
    except (TypeError, ValueError):
        return {} if key == "manifest" else []


def _source_json(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "id": row.get("id"),
        "organization_id": row.get("organization_id") or "",
        "source_url": row.get("source_url") or "",
        "allowed": bool(row.get("allowed")),
        "source_type": row.get("source_type") or "",
        "policy_version": row.get("policy_version") or "",
    }


def _version_json(row: dict[str, Any], *, is_skill: bool = False) -> dict[str, Any]:
    return {
        **(registration_status(row) if is_skill else {}),
        "id": row.get("id"),
        "asset_id": row.get("asset_id"),
        "source_ref": row.get("source_ref") or "",
        "content_hash": row.get("content_hash") or "",
        "manifest": _json_field(row, "manifest"),
        "permissions": _json_field(row, "permissions"),
        "dependencies": _json_field(row, "dependencies"),
        "artifact_ref_id": row.get("artifact_ref_id") or "",
        "created_at": row.get("created_at"),
    }


def _asset_json(
    row: dict[str, Any],
    *,
    source: dict[str, Any] | None,
    latest_version: dict[str, Any] | None,
    extras: dict[str, Any] | None = None,
) -> dict[str, Any]:
    license_ = str(row.get("license") or "")
    return {
        **(registration_status(latest_version) if row.get("asset_type") == "skill" else {}),
        "id": row.get("id"),
        "organization_id": row.get("organization_id") or "",
        "source_id": row.get("source_id") or "",
        "asset_type": row.get("asset_type") or "",
        "upstream_id": row.get("upstream_id") or "",
        "name": row.get("name") or "",
        "provider": row.get("provider") or "",
        "license": license_,
        # 미확인 라이선스는 명시 표시 — 빈 문자열을 미확인으로 해석한다
        # (추측 금지, constitution III / T020).
        "license_status": "declared" if license_ else "unverified",
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "source": _source_json(source),
        "latest_version": (
            {
                "id": latest_version.get("id"),
                "source_ref": latest_version.get("source_ref") or "",
                "content_hash": latest_version.get("content_hash") or "",
                "artifact_ref_id": latest_version.get("artifact_ref_id") or "",
                "created_at": latest_version.get("created_at"),
            }
            if latest_version is not None
            else None
        ),
        # US2 — 한국어 설명(완료된 readme 분석)과 추천 근거 블록.
        # 분석이 없거나 미완료면 description_ko는 None, recommendation은
        # 관측 근거만 담는다(안전·설치 가능 단정 없음, support_status=unknown).
        "description_ko": (extras or {}).get("description_ko"),
        "recommendation": (extras or {}).get("recommendation"),
    }


def _source_map(store: Any, scope_org: str) -> dict[str, dict[str, Any]]:
    """페이지 내 source_id → source 행 — 조직+공개 출처 일괄 조회."""
    out: dict[str, dict[str, Any]] = {}
    for row in store.list_sources(scope_org, include_public=True, limit=1000):
        out[str(row.get("id") or "")] = row
    return out


def register(app: FastAPI, ctx: Any) -> None:
    @app.post("/api/v1/assets/{asset_id}/review-evidence")
    async def post_review_evidence(asset_id: str, request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="approver")
        if denied is not None:
            return denied
        assert scope is not None
        body = await request.body()
        if len(body) > 16 * 1024:
            return ctx.err(413, "payload_too_large", "review evidence exceeds 16KB", request)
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
            payload = decode(body.decode("utf-8"))
        except (Violation, UnicodeError):
            guard.release()
            return ctx.err(422, "validation_failed", "invalid evidence JSON", request)
        try:
            with store.tx():
                record = skill_governance.record_evidence(
                    store, scope.org_id, asset_id, payload, actor=principal_id(scope)
                )
                ctx._audit(
                    request,
                    "skill_review_evidence_recorded",
                    organization_id=scope.org_id,
                    actor_type=scope.kind,
                    actor_id=principal_id(scope),
                    details={
                        "record_id": record["id"],
                        "kind": record["kind"],
                        "decision": record["decision"],
                        "version_id": record["asset_version_id"],
                    },
                )
                status = evaluate_version(
                    store, scope.org_id, store.get_asset_version(record["asset_version_id"]) or {}
                )
                response = {
                    "record": record,
                    "service_catalog_eligible": status["service_catalog_eligible"],
                    "registration_state": status["registration_state"],
                }
                guard.store_response(status=201, payload=response, resource_id=record["id"])
        except skill_review.ReviewError as e:
            guard.release()
            return ctx.err(e.status, e.code, str(e), request)
        return JSONResponse(status_code=201, content=response)

    @app.get("/api/v1/assets/{asset_id}/review-evidence")
    def get_review_evidence(asset_id: str, request: Request, version_id: str = "") -> Any:
        from ...services.skill_evidence import POLICY, evidence_states, latest_records

        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        try:
            _asset, version = skill_review.subject(store, scope.org_id, asset_id, version_id)
        except skill_review.ReviewError as e:
            return ctx.err(e.status, e.code, str(e), request)
        return {
            "asset_version_id": version["id"],
            "policy_version": POLICY,
            "states": evidence_states(version, latest_records(store, scope.org_id, version["id"])),
            "history": store.list_skill_evidence(scope.org_id, version["id"]),
            **{
                k: v
                for k, v in evaluate_version(store, scope.org_id, version).items()
                if k in ("service_catalog_eligible", "registration_state")
            },
        }

    @app.get("/api/v1/assets/{asset_id}/content")
    def get_canonical_content(asset_id: str, request: Request, version_id: str = "") -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        try:
            _asset, version = skill_review.subject(store, scope.org_id, asset_id, version_id)
        except skill_review.ReviewError as e:
            return ctx.err(e.status, e.code, str(e), request)
        content = store.skill_content_for_version(scope.org_id, version["id"])
        origins = []
        if content:
            origins = store.list_skill_content_origins(scope.org_id, content["id"])
        return {
            "asset_version_id": version["id"],
            "status": "materialized" if content else "not_materialized",
            "content": {
                k: content[k] for k in ("id", "package_sha256", "policy", "artifact_ref_id")
            }
            if content
            else None,
            "origins": [dict(row) for row in origins[:100]],
            "truncated": len(origins) > 100,
            "original_archives_preserved": True,
            "service_catalog_eligible": False,
        }

    @app.get("/api/v1/assets/{asset_id}/review")
    def get_skill_review(asset_id: str, request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        try:
            raw_limit = request.query_params.get("limit", "6")
            if not raw_limit.isdecimal() or len(raw_limit) > 2:
                raise skill_review.ReviewError("validation_failed", "invalid limit")
            return skill_review.version_review(
                store,
                scope.org_id,
                asset_id,
                version_id=request.query_params.get("version_id", ""),
                method=request.query_params.get("method", "keyword"),
                limit=int(raw_limit),
            )
        except (skill_review.ReviewError, skill_candidates.CandidateError) as e:
            return ctx.err(e.status, e.code, str(e), request)

    @app.post("/api/v1/assets/{asset_id}/review-links")
    async def post_skill_review_link(asset_id: str, request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="operator")
        if denied is not None:
            return denied
        assert scope is not None
        body = await request.body()
        if len(body) > 8192:
            return ctx.err(413, "payload_too_large", "link request exceeds 8KB", request)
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
            payload = json.loads(body)
        except (UnicodeDecodeError, ValueError):
            guard.release()
            return ctx.err(422, "validation_failed", "expected JSON object", request)
        try:
            with store.tx():
                result = skill_review.link_radar_version(
                    store,
                    scope.org_id,
                    asset_id,
                    payload,
                    created_by=principal_id(scope),
                )
                ctx._audit(
                    request,
                    "skill_review_linked",
                    organization_id=scope.org_id,
                    actor_type=scope.kind,
                    actor_id=principal_id(scope),
                    details={"link_id": result["link"]["id"], "asset_id": asset_id},
                )
                guard.store_response(status=201, payload=result, resource_id=result["link"]["id"])
        except skill_review.ReviewError as e:
            guard.release()
            return ctx.err(e.status, e.code, str(e), request)
        return JSONResponse(status_code=201, content=result)

    @app.get("/api/v1/radar/review-assets")
    def get_radar_review_assets(request: Request, repo: str = "") -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        if not repo or len(repo) > 201:
            return ctx.err(422, "validation_failed", "repo is required", request)
        radar = store.radar_repo_latest(repo)
        if radar is None:
            return ctx.err(404, "not_found", "repo not found", request)
        rows = store.list_skill_review_links(scope.org_id, radar_repo=repo, limit=101)
        items = []
        for row in rows[:100]:
            version = store.get_asset_version(row["asset_version_id"])
            asset = store.get_asset(str((version or {}).get("asset_id") or ""))
            if not asset or asset.get("organization_id") != scope.org_id:
                continue
            items.append(
                {
                    **skill_review.public_link(row, version),
                    "asset_id": asset["id"],
                    "radar_snapshot_changed": row["radar_cache_sha256"]
                    != radar.get("content_hash"),
                    "review_url": f"/api/v1/assets/{asset['id']}/review?version_id={version['id']}",
                }
            )
        return {"repo": repo, "items": items, "truncated": len(rows) > 100, **registration_status()}

    @app.get("/api/v1/assets/{asset_id}/korean-content")
    def get_asset_korean_content(asset_id: str, request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        version_id = request.query_params.get("version_id", "")
        if len(asset_id) > 128 or len(version_id) > 128:
            return ctx.err(422, "validation_failed", "invalid asset/version identifier", request)
        try:
            return korean_content.get_asset_content(store, scope.org_id, asset_id, version_id)
        except korean_content.ContentError as e:
            return ctx.err(e.status, "not_found", str(e), request)

    @app.get("/api/v1/skill-candidates")
    def get_skill_candidates(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        params = request.query_params
        try:
            raw_limit = params.get("limit", "6")
            if not raw_limit.isdecimal() or len(raw_limit) > 2:
                raise skill_candidates.CandidateError("validation_failed", "invalid limit")
            result = skill_candidates.search_candidates(
                store,
                scope.org_id,
                query=params.get("query", ""),
                source_version_id=params.get("source_version_id", ""),
                method=params.get("method", "keyword"),
                limit=int(raw_limit),
            )
        except skill_candidates.CandidateError as e:
            return ctx.err(e.status, e.code, str(e), request)
        if result["status"] == "unavailable":
            return ctx.err(
                503,
                "search_method_unavailable",
                result["unavailable_reason"],
                request,
                details=result,
            )
        return result

    @app.post("/api/v1/skill-candidates/representative")
    async def get_review_representative(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        body = await request.body()
        if len(body) > 16 * 1024:
            return ctx.err(413, "payload_too_large", "review request exceeds 16KB", request)
        try:
            payload = json.loads(body)
        except (UnicodeDecodeError, ValueError):
            return ctx.err(422, "validation_failed", "expected a JSON object", request)
        if not isinstance(payload, dict) or set(payload) - {"version_ids", "group_kind"}:
            return ctx.err(422, "validation_failed", "invalid review request fields", request)
        try:
            return skill_candidates.recommend_representative(
                store,
                scope.org_id,
                payload.get("version_ids"),
                group_kind=payload.get("group_kind", "review"),
            )
        except skill_candidates.CandidateError as e:
            return ctx.err(e.status, e.code, str(e), request)

    @app.get("/api/v1/assets")
    def list_assets(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        service_catalog = request.query_params.get("service_catalog", "false")
        if service_catalog not in ("true", "false"):
            return ctx.err(
                422, "validation_failed", "service_catalog must be true or false", request
            )
        if service_catalog == "true":
            # Published only when every approval is re-derived as valid for the exact version.
            items = []
            sources = _source_map(store, scope.org_id)
            for version_id in store.list_skill_approval_versions(scope.org_id):
                version = store.get_asset_version(version_id)
                asset = store.get_asset(str((version or {}).get("asset_id") or ""))
                if (
                    not version
                    or not asset
                    or asset.get("organization_id") != scope.org_id
                    or str(asset.get("asset_type") or "").lower() != "skill"
                ):
                    continue
                status = evaluate_version(store, scope.org_id, version)
                if not status["service_catalog_eligible"]:
                    continue
                items.append(
                    {
                        **_asset_json(
                            asset,
                            source=sources.get(str(asset.get("source_id") or "")),
                            latest_version=version,
                            extras=None,
                        ),
                        **status,
                        "asset_version_id": version["id"],
                    }
                )
            return {
                "items": items,
                "next_cursor": None,
                "collection_scope": "service_catalog",
                # v1 envelope key kept: the collection itself is never an approval;
                # per-item service_catalog_eligible carries each version's derived state.
                "service_catalog_eligible": False,
            }
        limit, err = _parse_limit(request, ctx)
        if err is not None:
            return err
        cursor, err = _parse_cursor(request, ctx)
        if err is not None:
            return err
        query = (request.query_params.get("query") or "").strip()[:200]
        asset_type = (request.query_params.get("type") or "").strip()[:50]
        provider = (request.query_params.get("provider") or "").strip()[:200]
        # store는 n을 받아 n+1까지 읽어 자른다 — has_more 판정을 위해
        # limit+1을 요청한다(최대 200 클램프라 limit=200이면 +1 피크는
        # store 상한 1000 안에서 가능).
        rows = store.search_assets(
            scope.org_id,
            query=query,
            asset_type=asset_type,
            provider=provider,
            limit=limit + 1,
            cursor=cursor,
        )
        page = rows[:limit]
        nc = next_cursor(
            rows,
            limit,
            key=lambda r: (str(r.get("created_at") or ""), str(r.get("id") or "")),
        )
        versions = store.latest_asset_versions([str(r.get("id") or "") for r in page])
        sources = _source_map(store, scope.org_id)
        extras = asset_extras(store, scope.org_id, page, versions)
        items = [
            _asset_json(
                r,
                source=sources.get(str(r.get("source_id") or "")),
                latest_version=versions.get(str(r.get("id") or "")),
                extras=extras.get(str(r.get("id") or "")),
            )
            for r in page
        ]
        return {"items": items, "next_cursor": nc}

    @app.get("/api/v1/assets/{asset_id}")
    def get_asset(asset_id: str, request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        asset = store.get_asset(asset_id)
        asset_org = str((asset or {}).get("organization_id") or "")
        # 조직 자산 또는 공개 카탈로그만 — 다른 조직 자산은 404로 존재를 숨긴다.
        if asset is None or (asset_org not in ("", scope.org_id)):
            return ctx.err(404, "not_found", "asset not found", request)
        source = None
        source_id = str(asset.get("source_id") or "")
        if source_id:
            candidate = store.get_source(source_id)
            # 출처 메타데이터도 조직 범위 안에서만 노출 — 공개 카탈로그와
            # 자산 소유 조직의 출처만 허용한다.
            if candidate is not None and str(candidate.get("organization_id") or "") in (
                "",
                asset_org,
                scope.org_id,
            ):
                source = candidate
        versions = store.list_asset_versions(asset_id, limit=_DETAIL_VERSION_LIMIT)
        version_items: list[dict[str, Any]] = []
        # store는 created_at ASC — 응답은 최신 버전 우선(DESC)으로 내려
        # latest_version(versions[-1])과 versions[0]이 같은 행을 가리키게 한다.
        for v in reversed(versions):
            vj = _version_json(v, is_skill=asset.get("asset_type") == "skill")
            manifest = vj["manifest"]
            package = manifest.get("skill_package") if isinstance(manifest, dict) else None
            if asset.get("asset_type") == "skill" and isinstance(package, dict):
                vj["exact_duplicates"] = store.find_same_skill_package(
                    scope.org_id, package, exclude_version_id=str(v["id"])
                )
            if asset.get("asset_type") == "skill":
                reports = store.list_scan_reports(
                    scope.org_id, asset_version_id=str(v["id"]), limit=50
                )
                vj["scan_history"] = [
                    {
                        **{
                            key: report.get(key)
                            for key in (
                                "id",
                                "status",
                                "risk",
                                "completeness",
                                "rule_version",
                                "content_hash",
                                "created_at",
                            )
                        },
                        "matches_content_hash": bool(v.get("content_hash"))
                        and report.get("content_hash") == v.get("content_hash"),
                    }
                    for report in reports
                ]
            ref_id = str(v.get("artifact_ref_id") or "")
            artifact = None
            if ref_id:
                ref = store.get_artifact_ref(ref_id)
                # 다른 조직 artifact 메타데이터는 노출하지 않는다.
                ref_org = str((ref or {}).get("organization_id") or "")
                if ref is not None and ref_org in ("", asset_org, scope.org_id):
                    artifact = {
                        "id": ref.get("id"),
                        "sha256": ref.get("sha256"),
                        "size_bytes": ref.get("size_bytes"),
                        "media_type": ref.get("media_type") or "",
                    }
            vj["artifact"] = artifact
            # README 분석 참조 — 요청 조직의 최신 분석 1건을 연결한다.
            analyses = store.list_readme_analyses(
                scope.org_id,
                asset_version_id=str(v.get("id") or ""),
                limit=1,
            )
            latest = analyses[0] if analyses else None
            vj["readme_analysis"] = (
                {
                    "id": latest.get("id"),
                    "status": latest.get("status"),
                    "language": latest.get("language") or "",
                    "source_hash": latest.get("source_hash") or "",
                    "created_at": latest.get("created_at"),
                }
                if latest is not None
                else None
            )
            version_items.append(vj)
        latest_version = versions[-1] if versions else None
        extras = asset_extras(
            store,
            scope.org_id,
            [asset],
            {str(asset.get("id") or ""): latest_version} if latest_version is not None else {},
        )
        body = _asset_json(
            asset,
            source=source if isinstance(source, dict) else None,
            latest_version=latest_version,
            extras=extras.get(str(asset.get("id") or "")),
        )
        body["versions"] = version_items
        # 호환성 판정(capability 조합 평가는 M3 범위) — 미확인을 명시한다.
        body["compatibility"] = {"status": "unknown"}
        return body

    @app.post("/api/v1/asset-imports")
    async def create_asset_import(request: Request) -> Any:
        store = request.app.state.store
        settings = getattr(request.app.state, "settings", None)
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
        try:
            result = enqueue_import(
                store,
                settings,
                organization_id=scope.org_id,
                source_url=str(payload.get("source_url") or ""),
                ref=str(payload.get("ref") or ""),
                requested_by=principal_id(scope),
                **{
                    k: payload[k]
                    for k in ("skill_path", "radar_repo", "expected_package_sha256")
                    if k in payload
                },
            )
        except AssetImportError as e:
            guard.release()
            return _import_err(request, ctx, e)
        job = result["job"]
        resp = {
            "job_id": str(job.get("id") or ""),
            # resource_id는 enqueue 시점엔 요청 기술자 — job 완료 시
            # GET /jobs/{id}의 resource_id가 asset_version_id로 확정된다.
            "resource_id": str(job.get("resource_id") or ""),
            "resource_type": "asset_version",
            "status": "queued",
            "status_url": f"/api/v1/jobs/{job.get('id')}",
        }
        ctx._audit(
            request,
            "asset_import_enqueued",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={
                "job_id": resp["job_id"],
                "deduplicated": bool(result.get("deduplicated")),
            },
        )
        guard.store_response(status=202, payload=resp, resource_id=resp["job_id"])
        return JSONResponse(status_code=202, content=resp)

    # ---- 허용 출처(sources) 관리 — 계약 §3에 경로 미명시, T019 진입점 ----

    @app.get("/api/v1/asset-sources")
    def list_asset_sources(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        rows = store.list_sources(scope.org_id, include_public=True, limit=500)
        return {"items": [_source_json(r) for r in rows]}

    @app.post("/api/v1/asset-sources")
    async def create_asset_source(request: Request) -> Any:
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
            guard.release()
            return ctx.err(422, "validation_failed", "request body must be a JSON object", request)
        if not isinstance(payload, dict):
            guard.release()
            return ctx.err(422, "validation_failed", "request body must be a JSON object", request)
        source_url = str(payload.get("source_url") or "").strip()
        if not source_url or len(source_url) > 2048:
            guard.release()
            return ctx.err(
                422,
                "validation_failed",
                "source_url is required (<= 2048 chars)",
                request,
                details={"field": "source_url"},
            )
        try:
            from urllib.parse import urlsplit

            parts = urlsplit(source_url)
            if parts.scheme not in ("https", "http") or not parts.hostname:
                raise ValueError("bad url")
        except ValueError:
            guard.release()
            return ctx.err(
                422,
                "validation_failed",
                "source_url must be a valid http(s) URL",
                request,
                details={"field": "source_url"},
            )
        existing = store.find_source_by_url(scope.org_id, source_url)
        if existing is not None and str(existing.get("organization_id") or "") == scope.org_id:
            guard.release()
            return ctx.err(
                409,
                "source_exists",
                "a source with this URL already exists for the organization",
                request,
            )
        row = store.create_source(
            organization_id=scope.org_id,
            source_url=source_url,
            allowed=bool(payload.get("allowed", True)),
            source_type=str(payload.get("source_type") or "")[:50],
            policy_version=str(payload.get("policy_version") or "")[:50],
        )
        resp = _source_json(row) or {}
        ctx._audit(
            request,
            "asset_source_created",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={"source_id": row.get("id"), "allowed": bool(row.get("allowed"))},
        )
        guard.store_response(status=201, payload=resp, resource_id=str(row.get("id") or ""))
        return JSONResponse(status_code=201, content=resp)
