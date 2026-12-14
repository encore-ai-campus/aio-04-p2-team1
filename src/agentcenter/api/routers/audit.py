"""audit 라우터 — 감사 로그 조회 (06_API §5, FR-014, spec 003 US1).

- GET /api/v1/audit-logs — operator+ (06 §5 "운영자 또는 허용 감사
  조회자" — 별도 감사 조회 역할이 없어 operator로 제한).
  조직 스코프 고정 + 필터: actor_type, actor_id, action, decision,
  request_id, operation_id, project_id, machine_id.
  project_id/machine_id는 operation_id를 통해 operation_targets와 조인해
  '해당 프로젝트·머신을 대상으로 한 작업의 감사'만 좁힌다.
  cursor는 (recorded_at, id) DESC keyset — 다른 목록 엔드포인트와 같은
  pagination.cursor_encode/decode 규약.

감사 로그는 append-only — 이 라우터는 읽기만 제공한다. redacted_details는
기록 시점에 services.audit.sanitize_details를 거쳤으므로 여기서는 JSON
파싱만 한다(미파싱 원문·비밀이 응답에 새지 않도록 방어적으로 처리).
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI, Request

from ..deps import require_org
from ..pagination import next_cursor
from ..pagination import parse_cursor as _parse_cursor
from ..pagination import parse_limit as _parse_limit

# equality 필터 — 값이 비어 있으면 조건을 추가하지 않는다.
_EQUALITY_FILTERS = ("actor_type", "actor_id", "action", "decision", "request_id", "operation_id")

# 대량 발생하는 커넥터 수집·heartbeat 감사 — 감사 로그의 상당 부분을
# 차지해 관리자 결정·보안 사건이 묻힌다. include_noise=0 요청 시에만
# 제외한다(기본은 전체 조회 — 기존 API 계약 유지).
NOISE_ACTIONS = ("observability_heartbeat", "observability_events_batch")


def _audit_json(row: dict[str, Any]) -> dict[str, Any]:
    raw = row.get("redacted_details")
    details: Any = raw
    if isinstance(raw, str) and raw.strip():
        try:
            details = json.loads(raw)
        except (TypeError, ValueError):
            details = None
    return {
        "id": row.get("id"),
        "organization_id": row.get("organization_id") or "",
        "actor_type": row.get("actor_type") or "",
        "actor_id": row.get("actor_id") or "",
        "operation_id": row.get("operation_id"),
        "action": row.get("action") or "",
        "decision": row.get("decision") or "",
        "reason": row.get("reason") or "",
        "request_id": row.get("request_id") or "",
        "redacted_details": details,
        "recorded_at": row.get("recorded_at"),
    }


def _query_audit_logs(
    store: Any,
    organization_id: str,
    *,
    filters: dict[str, str],
    project_id: str = "",
    machine_id: str = "",
    cursor: tuple[str, str] | None,
    limit: int,
    include_noise: bool = True,
) -> list[dict[str, Any]]:
    """필터된 감사 로그 keyset 조회 — store.list_audit_logs는 조직+cursor만
    지원하므로 도메인 필터는 여기서 SQL을 구성한다. 모든 값은 `?` 바인딩 —
    커서·필터 문자열이 SQL에 인라인되지 않는다."""
    sql = "SELECT * FROM audit_logs WHERE organization_id=?"
    params: list[Any] = [organization_id]
    for col in _EQUALITY_FILTERS:
        val = (filters.get(col) or "").strip()
        if val:
            sql += f" AND {col}=?"
            params.append(val)
    if project_id or machine_id:
        # operation_targets 조인 — 감사 행의 operation_id가 해당 프로젝트/
        # 머신을 대상에 포함하는 작업의 것만 남긴다. operation_id가 NULL인
        # 행(로그인 등)은 프로젝트·머신 필터와 무관하므로 자연히 제외된다.
        sql += (
            " AND operation_id IN (SELECT operation_id FROM operation_targets"
            " WHERE organization_id=?"
        )
        params.append(organization_id)
        conds: list[str] = []
        if project_id:
            conds.append("project_id=?")
            params.append(project_id)
        if machine_id:
            conds.append("machine_id=?")
            params.append(machine_id)
        sql += " AND " + " AND ".join(conds) + ")"
    if not include_noise:
        sql += " AND action NOT IN (" + ",".join("?" for _ in NOISE_ACTIONS) + ")"
        params.extend(NOISE_ACTIONS)
    if cursor is not None:
        ts, rid = cursor
        sql += " AND (recorded_at < ? OR (recorded_at = ? AND id < ?))"
        params += [ts, ts, rid]
    sql += " ORDER BY recorded_at DESC, id DESC LIMIT ?"
    params.append(limit + 1)
    rows = store._conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows[: limit + 1]]


def register(app: FastAPI, ctx: Any) -> None:
    @app.get("/api/v1/audit-logs")
    def list_audit_logs(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="operator")
        if denied is not None:
            return denied
        assert scope is not None
        limit, err = _parse_limit(request, ctx)
        if err is not None:
            return err
        cursor, err = _parse_cursor(request, ctx)
        if err is not None:
            return err
        filters = {col: (request.query_params.get(col) or "") for col in _EQUALITY_FILTERS}
        project_id = (request.query_params.get("project_id") or "").strip()
        machine_id = (request.query_params.get("machine_id") or "").strip()
        # include_noise=0/false/no → 수집·heartbeat 노이즈 제외.
        # 미지정·기타 값은 전체 조회(기본 동작 불변).
        include_noise = (
            request.query_params.get("include_noise") or ""
        ).strip().lower() not in ("0", "false", "no")
        rows = _query_audit_logs(
            store,
            scope.org_id,
            filters=filters,
            project_id=project_id,
            machine_id=machine_id,
            cursor=cursor,
            limit=limit,
            include_noise=include_noise,
        )
        nc = next_cursor(
            rows,
            limit,
            key=lambda r: (str(r.get("recorded_at") or ""), str(r.get("id") or "")),
        )
        return {"items": [_audit_json(r) for r in rows[:limit]], "next_cursor": nc}
