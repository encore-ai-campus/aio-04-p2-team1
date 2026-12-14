"""capabilities 라우터 — 클라이언트·OS·버전·유형·행동별 능력 조회
(06_API §3, spec M3 capability 기록).

- GET /api/v1/capabilities — viewer+, 조직 레코드 + 공개 전역 레코드
  (organization_id=''). 같은 자연키(client_family·version_range·os·
  asset_type·action)에서는 조직 레코드가 전역을 덮어쓴다 —
  list_capability_records 계약과 동일 의미로 응답 단계에서 합친다.

필터: client_family, os, asset_type, action, support_level — 모두
선택. `version` 파라미터는 version_range 범위 매칭('>=1.0,<2.0' 해석)이
필요해 이번 범위에서는 받지 않는다 — 레코드의 version_range 원문을
그대로 반환해 호출부가 판정한다.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request

from ..deps import require_org
from ..pagination import LIMIT_MAX as _LIMIT_MAX


def _capability_json(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "organization_id": row.get("organization_id") or "",
        "client_family": row.get("client_family") or "",
        "version_range": row.get("version_range") or "",
        "os": row.get("os") or "",
        "asset_type": row.get("asset_type") or "",
        "action": row.get("action") or "",
        "support_level": row.get("support_level") or "",
        "verified_at": row.get("verified_at"),
        "evidence_ref": row.get("evidence_ref") or "",
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _natural_key(row: dict[str, Any]) -> tuple[str, ...]:
    return (
        str(row.get("client_family") or ""),
        str(row.get("version_range") or ""),
        str(row.get("os") or ""),
        str(row.get("asset_type") or ""),
        str(row.get("action") or ""),
    )


def register(app: FastAPI, ctx: Any) -> None:
    @app.get("/api/v1/capabilities")
    def list_capabilities(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None

        def _param(name: str, max_len: int) -> str:
            return (request.query_params.get(name) or "").strip()[:max_len]

        try:
            limit = int(request.query_params.get("limit") or "200")
        except (TypeError, ValueError):
            return ctx.err(422, "invalid_limit", "limit must be an integer", request)
        limit = max(1, min(limit, _LIMIT_MAX))

        rows = store.list_capability_records(
            organization_id=scope.org_id,
            client_family=_param("client_family", 100),
            action=_param("action", 50),
            support_level=_param("support_level", 50),
            os=_param("os", 50),
            asset_type=_param("asset_type", 50),
            include_global=True,
        )
        # 조직 레코드가 전역 레코드를 덮어쓴다 — 같은 자연키에서 org 행을
        # 우선 채택하고, updated_at DESC 순서는 첫 등장 순으로 유지한다.
        merged: dict[tuple[str, ...], dict[str, Any]] = {}
        for row in rows:
            key = _natural_key(row)
            existing = merged.get(key)
            if existing is None or (
                str(existing.get("organization_id") or "") == ""
                and str(row.get("organization_id") or "") == scope.org_id
            ):
                merged[key] = row
        items = [_capability_json(r) for r in list(merged.values())[:limit]]
        return {"items": items}
