"""machines 라우터 — 머신 목록·등록·조회·수정 (06_API §2).

- GET /api/v1/machines: viewer+, cursor 페이지네이션(created_at,id ASC).
- POST /api/v1/machines: operator+ + Idempotency-Key. project_ids는 같은
  조직의 active 프로젝트만 허용 — 다른 조직·미존재 id는 존재를 숨기기 위해
  404 not_found로 응답한다(§1 "다른 조직의 자원 조회는 404").
- GET /api/v1/machines/{machine_id}: viewer+, 조직 스코프 밖이면 404.
- PATCH /api/v1/machines/{machine_id}: operator+ + Idempotency-Key,
  expected_version CAS — 충돌 시 409 version_conflict.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ..deps import org_resource, principal_id, require_org
from ..idempotency import IdempotencyGuard
from ..pagination import next_cursor
from ..pagination import parse_cursor as _parse_cursor
from ..pagination import parse_limit as _parse_limit

_NAME_MAX = 200
_FIELD_MAX = 128  # os/os_version/device_type 상한

# spec 009 US3 — collector_status_at 기준 신선도 계약(contracts/
# collector-status.md): <10분 fresh, <1시간 stale, 그 외·미보고 none.
_COLLECTOR_FRESH_SECONDS = 10 * 60
_COLLECTOR_STALE_SECONDS = 60 * 60


def _parse_ts(value: Any) -> datetime | None:
    """ISO8601 문자열 → aware datetime. 파싱 불가·None이면 None."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _collector_staleness(status_at: Any, now: datetime) -> str:
    """collector_status_at → fresh|stale|none (계약 임계값)."""
    dt = _parse_ts(status_at)
    if dt is None:
        return "none"
    age = (now - dt).total_seconds()
    if age < 0:
        # 미래 시각(시계 오차)은 가장 신선한 상태로 본다.
        return "fresh"
    if age < _COLLECTOR_FRESH_SECONDS:
        return "fresh"
    if age < _COLLECTOR_STALE_SECONDS:
        return "stale"
    return "none"


def _collector_status_for(
    store: Any, organization_id: str, machine_id: str, now: datetime
) -> tuple[str | None, str, dict[str, Any] | None]:
    """머신의 최신 수집기 상태 조회 → (collector_status_at, staleness,
    collector_status 상세|None).

    복수 connector가 같은 머신에 있으면 get_latest_connector_status_for_
    machine이 가장 최근 보고분을 고른다. 커넥터가 없거나 아직 보고한 적
    없으면 (None, "none", None) — machines 응답의 collector_status는
    null(수동 등록 머신과 동일 취급)."""
    row = store.get_latest_connector_status_for_machine(organization_id, machine_id)
    if row is None:
        return None, "none", None
    status_at = row.get("collector_status_at")
    staleness = _collector_staleness(status_at, now)
    raw = row.get("collector_status")
    detail: dict[str, Any] | None = None
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            detail = dict(parsed)
            detail["staleness"] = staleness
            # 계약 응답은 agent_version을 최상위에 둔다 — 저장 문서에
            # 없으면 connectors 행의 컬럼 값으로 보강한다.
            if not detail.get("agent_version") and row.get("agent_version"):
                detail["agent_version"] = row.get("agent_version")
            # reported_at은 서버 수신 시각 — 저장 문서 값이 없으면
            # collector_status_at으로 대체한다.
            if not detail.get("reported_at") and status_at:
                detail["reported_at"] = status_at
    return (
        str(status_at) if isinstance(status_at, str) else None,
        staleness,
        detail,
    )


def _machine_json(
    row: dict[str, Any],
    *,
    collector_status_at: str | None = None,
    staleness: str = "none",
    collector_status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    scope = row.get("project_scope")
    out = {
        "id": row["id"],
        "organization_id": row.get("organization_id") or "",
        "name": row.get("name") or "",
        "os": row.get("os") or "",
        "os_version": row.get("os_version") or "",
        "device_type": row.get("device_type") or "",
        "owner_user_id": row.get("owner_user_id") or "",
        "project_scope": list(scope) if isinstance(scope, list) else [],
        "version": row.get("version"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        # spec 009 US3 — 목록 요약: 보고 시각 + 신선도(상세는 collector_status).
        "collector_status_at": collector_status_at,
        "staleness": staleness,
    }
    if collector_status is not None:
        out["collector_status"] = collector_status
    return out


def _owner_input(store: Any, organization_id: str, value: Any, request: Request, ctx: Any):
    """관리자가 지정한 사용자 ID가 현재 조직의 활성 사용자면 허용한다."""
    if not isinstance(value, str) or len(value) > 128:
        return None, ctx.err(
            422, "validation_failed", "owner_user_id must be a user ID or empty", request
        )
    if not value:
        return "", None
    member = store.get_membership(organization_id, value)
    if not store.get_user_by_id(value) or not member or member.get("status") != "active":
        return None, ctx.err(404, "not_found", "owner user not found in organization", request)
    return value, None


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


def _valid_str(
    value: Any, *, field: str, max_len: int, allow_empty: bool, request: Request, ctx: Any
) -> tuple[str | None, JSONResponse | None]:
    if not isinstance(value, str):
        return None, ctx.err(
            422, "validation_failed", f"{field} must be a string", request, details={"field": field}
        )
    v = value.strip()
    if (not allow_empty and not v) or len(v) > max_len:
        return None, ctx.err(
            422,
            "validation_failed",
            f"{field} must be {'1..' if not allow_empty else '0..'}{max_len} characters",
            request,
            details={"field": field},
        )
    return v, None


def _validate_project_ids(
    store: Any, org_id: str, value: Any, request: Request, ctx: Any
) -> tuple[list[str] | None, JSONResponse | None]:
    """project_ids 검증 — 같은 조직의 active 프로젝트만 허용.

    다른 조직·미존재·비활성 프로젝트 id는 리소스 존재를 숨기기 위해
    404 not_found로 통일한다(§1 교차 조직 404 규칙)."""
    if not isinstance(value, list) or not all(isinstance(p, str) for p in value):
        return None, ctx.err(
            422,
            "validation_failed",
            "project_ids must be a list of strings",
            request,
            details={"field": "project_ids"},
        )
    ids: list[str] = []
    seen: set[str] = set()
    for pid in value:
        pid = pid.strip()
        if not pid or pid in seen:
            continue
        seen.add(pid)
        proj = org_resource(store, org_id, "project", pid)
        if proj is None or str(proj.get("status") or "") != "active":
            return None, ctx.err(404, "not_found", "project not found", request)
        ids.append(pid)
    return ids, None


def _begin_guard(request: Request, store: Any, scope: Any, body: bytes) -> Any:
    return IdempotencyGuard.begin(
        request,
        store,
        principal_id=principal_id(scope),
        route=f"{request.method} {request.url.path}",
        body=body,
    )


def register(app: FastAPI, ctx: Any) -> None:
    @app.get("/api/v1/machines")
    def list_machines(request: Request) -> Any:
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
        rows = store.list_machines(scope.org_id, limit=limit + 1, cursor=cursor)
        page = rows[:limit]
        nc = next_cursor(
            rows,
            limit,
            key=lambda r: (str(r.get("created_at") or ""), str(r.get("id") or "")),
        )
        # spec 009 US3 — 목록 항목마다 최신 수집기 보고 시각·신선도 요약을
        # 붙인다(상세 스냅샷은 GET /machines/{id}의 collector_status).
        now = datetime.now(UTC)
        items = []
        for r in page:
            status_at, staleness, _ = _collector_status_for(
                store, scope.org_id, str(r.get("id") or ""), now
            )
            items.append(_machine_json(r, collector_status_at=status_at, staleness=staleness))
        return {"items": items, "next_cursor": nc}

    @app.post("/api/v1/machines")
    async def create_machine(request: Request) -> Any:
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
        name, err = _valid_str(
            payload.get("name"),
            field="name",
            max_len=_NAME_MAX,
            allow_empty=False,
            request=request,
            ctx=ctx,
        )
        if err is not None:
            guard.release()
            return err
        os_v, err = _valid_str(
            payload.get("os", ""),
            field="os",
            max_len=_FIELD_MAX,
            allow_empty=True,
            request=request,
            ctx=ctx,
        )
        if err is not None:
            guard.release()
            return err
        os_ver, err = _valid_str(
            payload.get("os_version", ""),
            field="os_version",
            max_len=_FIELD_MAX,
            allow_empty=True,
            request=request,
            ctx=ctx,
        )
        if err is not None:
            guard.release()
            return err
        device_type = payload.get("device_type", "desktop")
        device_type, err = _valid_str(
            device_type,
            field="device_type",
            max_len=_FIELD_MAX,
            allow_empty=False,
            request=request,
            ctx=ctx,
        )
        if err is not None:
            guard.release()
            return err
        project_ids: list[str] = []
        if "project_ids" in payload:
            validated, err = _validate_project_ids(
                store, scope.org_id, payload.get("project_ids"), request, ctx
            )
            if err is not None:
                guard.release()
                return err
            assert validated is not None
            project_ids = validated
        owner_user_id = ""
        if "owner_user_id" in payload:
            owner_user_id, err = _owner_input(
                store, scope.org_id, payload["owner_user_id"], request, ctx
            )
            if err is not None:
                guard.release()
                return err
        row = store.create_machine(
            scope.org_id,
            name or "",
            os=os_v or "",
            os_version=os_ver or "",
            device_type=device_type or "desktop",
            project_scope=project_ids,
            owner_user_id=owner_user_id or "",
        )
        resp = _machine_json(row)
        ctx._audit(
            request,
            "machine_created",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={"machine_id": row["id"], "name": name, "project_count": len(project_ids)},
        )
        guard.store_response(status=201, payload=resp, resource_id=str(row["id"]))
        return JSONResponse(status_code=201, content=resp)

    @app.get("/api/v1/machines/{machine_id}")
    def get_machine(request: Request, machine_id: str) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        row = org_resource(store, scope.org_id, "machine", machine_id)
        if row is None:
            return ctx.err(404, "not_found", "machine not found", request)
        # spec 009 US3 — 수집기 상태 스냅샷 + 신선도. 수동 등록 머신(커넥터
        # 없음·미보고)은 collector_status=null, staleness="none".
        now = datetime.now(UTC)
        status_at, staleness, detail = _collector_status_for(store, scope.org_id, machine_id, now)
        resp = _machine_json(row, collector_status_at=status_at, staleness=staleness)
        resp["collector_status"] = detail
        return resp

    @app.patch("/api/v1/machines/{machine_id}")
    async def update_machine(request: Request, machine_id: str) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="operator")
        if denied is not None:
            return denied
        assert scope is not None
        # 조직 스코프 확인을 CAS보다 먼저 — 다른 조직 리소스는 404.
        existing = org_resource(store, scope.org_id, "machine", machine_id)
        if existing is None:
            return ctx.err(404, "not_found", "machine not found", request)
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
        expected = payload.get("expected_version")
        if not isinstance(expected, int) or isinstance(expected, bool) or expected < 1:
            guard.release()
            return ctx.err(
                422,
                "validation_failed",
                "expected_version is required and must be a positive integer",
                request,
                details={"field": "expected_version"},
            )
        kwargs: dict[str, Any] = {}
        changed: list[str] = []
        if "name" in payload:
            v, err = _valid_str(
                payload.get("name"),
                field="name",
                max_len=_NAME_MAX,
                allow_empty=False,
                request=request,
                ctx=ctx,
            )
            if err is not None:
                guard.release()
                return err
            kwargs["name"] = v
            changed.append("name")
        if "os" in payload:
            v, err = _valid_str(
                payload.get("os"),
                field="os",
                max_len=_FIELD_MAX,
                allow_empty=True,
                request=request,
                ctx=ctx,
            )
            if err is not None:
                guard.release()
                return err
            kwargs["os"] = v
            changed.append("os")
        if "os_version" in payload:
            v, err = _valid_str(
                payload.get("os_version"),
                field="os_version",
                max_len=_FIELD_MAX,
                allow_empty=True,
                request=request,
                ctx=ctx,
            )
            if err is not None:
                guard.release()
                return err
            kwargs["os_version"] = v
            changed.append("os_version")
        if "device_type" in payload:
            v, err = _valid_str(
                payload.get("device_type"),
                field="device_type",
                max_len=_FIELD_MAX,
                allow_empty=False,
                request=request,
                ctx=ctx,
            )
            if err is not None:
                guard.release()
                return err
            kwargs["device_type"] = v
            changed.append("device_type")
        if "project_ids" in payload:
            ids, err = _validate_project_ids(
                store, scope.org_id, payload.get("project_ids"), request, ctx
            )
            if err is not None:
                guard.release()
                return err
            assert ids is not None
            kwargs["project_scope"] = ids
            changed.append("project_scope")
        if "owner_user_id" in payload:
            owner_user_id, err = _owner_input(
                store, scope.org_id, payload["owner_user_id"], request, ctx
            )
            if err is not None:
                guard.release()
                return err
            kwargs["owner_user_id"] = owner_user_id
            changed.append("owner_user_id")
        row = store.update_machine(machine_id, expected_version=expected, **kwargs)
        if row is None:
            # 존재는 위에서 확인 — CAS 실패는 version 충돌.
            guard.release()
            return ctx.err(
                409,
                "version_conflict",
                "machine was modified by someone else; reload and retry",
                request,
                details={"machine_id": machine_id, "expected_version": expected},
            )
        resp = _machine_json(row)
        ctx._audit(
            request,
            "machine_updated",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={"machine_id": machine_id, "fields": changed, "version": row.get("version")},
        )
        guard.store_response(status=200, payload=resp, resource_id=machine_id)
        return resp

    @app.delete("/api/v1/machines/{machine_id}")
    def delete_machine(request: Request, machine_id: str) -> Any:
        """머신 삭제 — 머신 스코프 상태·자격증명을 한 트랜잭션으로 정리한다.

        멱등: 이미 없으면 404. 관제·감사 이력의 machine_id 참조는 이력으로
        남긴다 — 행 삭제가 과거 기록을 지우지 않는다."""
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="operator")
        if denied is not None:
            return denied
        assert scope is not None
        existing = org_resource(store, scope.org_id, "machine", machine_id)
        if existing is None:
            return ctx.err(404, "not_found", "machine not found", request)
        result = store.delete_machine(machine_id)
        if result is None:
            return ctx.err(404, "not_found", "machine not found", request)
        revoked = result["revoked_connectors"]
        ctx._audit(
            request,
            "machine_deleted",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={"machine_id": machine_id, "revoked_connectors": revoked},
        )
        return {"deleted": True, "machine_id": machine_id, "revoked_connectors": revoked}
