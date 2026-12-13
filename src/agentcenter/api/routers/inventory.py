"""inventory 라우터 — 인벤토리 스냅샷 수신·조회 (06_API §3, spec US2).

- POST /api/v1/inventory-snapshots — 커넥터(Bearer credential) 전용.
  machine·organization은 credential 바인딩에서 서버가 결정한다 —
  본문의 machine_id/organization_id 주장이 바인딩과 다르면 403으로
  거부한다(US1-002 계약 재사용, spec US2-2). Idempotency-Key 필수
  (06 §1.2 — 상태 생성 POST). 동기 처리 → 201 {snapshot_id}.
  configuration_hash는 UNIQUE가 아니므로(07 §4) 동일 hash 재전송은
  별개 snapshot으로 허용 — 중복 방지는 멱등키가 담당(SC-006).
- GET  /api/v1/inventory — viewer+, machine_id/project_id/cursor/limit.
  머신별 최신 스냅샷의 설치 자산(활성·공유 의존성 포함)을 반환한다.
  커넥터 credential은 웹 조직 엔드포인트에서 403(require_org 계약).
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ...services.inventory import SnapshotError, current_inventory_items, ingest_snapshot
from ..deps import OrgScope, org_resource, principal_id, require_org, resolve_scope
from ..idempotency import IdempotencyGuard
from ..pagination import next_cursor
from ..pagination import parse_cursor as _parse_cursor
from ..pagination import parse_limit as _parse_limit

_STR_FIELD_MAX = {
    "client_id": 128,
    "scope": 50,
    "configuration_hash": 256,
    "machine_id": 128,
    "organization_id": 128,
    "project_id": 128,
}


def _claimed_str(payload: dict[str, Any], field: str, max_len: int) -> tuple[str, str | None]:
    """본문 선택 문자열 필드 — (값, 오류종류). 오류종류: "type"|"length"|None."""
    value = payload.get(field)
    if value is None:
        return "", None
    if not isinstance(value, str):
        return "", "type"
    v = value.strip()
    if len(v) > max_len:
        return "", "length"
    return v, None


def _connector_scope(request: Request, ctx: Any) -> tuple[OrgScope | None, JSONResponse | None]:
    """커넥터 전용 엔드포인트의 scope — kind=="connector"만 허용.

    session/api_key principal은 403 — 스냅샷 수신은 커넥터 credential이
    유일한 진입점이다(06 §3 "connector 전용")."""
    store = request.app.state.store
    scope = resolve_scope(request, ctx, store)
    if scope is None or scope.kind != "connector":
        return None, ctx.err(
            403,
            "forbidden",
            "inventory snapshots require connector credentials",
            request,
        )
    return scope, None


def register(app: FastAPI, ctx: Any) -> None:
    @app.post("/api/v1/inventory-snapshots")
    async def create_inventory_snapshot(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = _connector_scope(request, ctx)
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

        # 서버 측 바인딩 — credential의 organization_id/machine_id가
        # 유일한 진실이다. 본문 주장이 있으면 정확히 일치해야 한다
        # (위조 machine/org 주장 거부 — spec US2-2).
        claimed_machine, bad = _claimed_str(payload, "machine_id", _STR_FIELD_MAX["machine_id"])
        if bad == "type":
            guard.release()
            return ctx.err(422, "validation_failed", "machine_id must be a string", request)
        if bad == "length":
            guard.release()
            return ctx.err(422, "validation_failed", "machine_id too long", request)
        if claimed_machine and claimed_machine != scope.machine_id:
            ctx._audit(
                request,
                "inventory_snapshot_rejected",
                organization_id=scope.org_id,
                actor_type="connector",
                actor_id=principal_id(scope),
                decision="deny",
                reason="machine_binding_mismatch",
            )
            guard.release()
            return ctx.err(
                403,
                "forbidden",
                "claimed machine_id does not match connector binding",
                request,
            )
        claimed_org, bad = _claimed_str(
            payload, "organization_id", _STR_FIELD_MAX["organization_id"]
        )
        if bad == "type":
            guard.release()
            return ctx.err(422, "validation_failed", "organization_id must be a string", request)
        if bad == "length":
            guard.release()
            return ctx.err(422, "validation_failed", "organization_id too long", request)
        if claimed_org and claimed_org != scope.org_id:
            ctx._audit(
                request,
                "inventory_snapshot_rejected",
                organization_id=scope.org_id,
                actor_type="connector",
                actor_id=principal_id(scope),
                decision="deny",
                reason="org_binding_mismatch",
            )
            guard.release()
            return ctx.err(
                403,
                "forbidden",
                "claimed organization_id does not match connector binding",
                request,
            )

        fields: dict[str, str] = {}
        field_err: JSONResponse | None = None
        for f in ("client_id", "scope", "configuration_hash", "project_id"):
            v, bad = _claimed_str(payload, f, _STR_FIELD_MAX[f])
            if bad == "type":
                field_err = ctx.err(422, "validation_failed", f"{f} must be a string", request)
                break
            if bad == "length":
                field_err = ctx.err(422, "validation_failed", f"{f} too long", request)
                break
            fields[f] = v
        if field_err is not None:
            guard.release()
            return field_err

        # project_id는 조직 스코프 검증 — 다른 조직 프로젝트는 404.
        project_id = fields["project_id"]
        if project_id:
            proj = org_resource(store, scope.org_id, "project", project_id)
            if proj is None:
                guard.release()
                return ctx.err(404, "not_found", "project not found", request)

        observed_raw = payload.get("observed_at")
        observed_at: str | None = None
        if observed_raw is not None:
            if not isinstance(observed_raw, str) or len(observed_raw.strip()) > 64:
                guard.release()
                return ctx.err(
                    422,
                    "validation_failed",
                    "observed_at must be a string (<=64 chars)",
                    request,
                )
            observed_at = observed_raw.strip() or None

        try:
            result = ingest_snapshot(
                store,
                organization_id=scope.org_id,
                machine_id=scope.machine_id,
                client_id=fields["client_id"],
                project_id=project_id,
                scope=fields["scope"],
                configuration_hash=fields["configuration_hash"],
                observed_at=observed_at,
                entries=payload.get("entries"),
            )
        except SnapshotError as e:
            guard.release()
            return ctx.err(422, "validation_failed", str(e), request)

        snapshot = result["snapshot"]
        resp = {
            "snapshot_id": str(snapshot.get("id") or ""),
            "machine_id": scope.machine_id,
            "configuration_hash": str(snapshot.get("configuration_hash") or ""),
            "observed_at": snapshot.get("observed_at"),
            "received_at": snapshot.get("received_at"),
            "entry_count": len(result["installed"]),
        }
        ctx._audit(
            request,
            "inventory_snapshot_ingested",
            organization_id=scope.org_id,
            actor_type="connector",
            actor_id=principal_id(scope),
            details={
                "snapshot_id": resp["snapshot_id"],
                "machine_id": scope.machine_id,
                "entry_count": resp["entry_count"],
            },
        )
        guard.store_response(status=201, payload=resp, resource_id=resp["snapshot_id"])
        return JSONResponse(status_code=201, content=resp)

    @app.get("/api/v1/inventory")
    def list_inventory(request: Request) -> Any:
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
        machine_id = (request.query_params.get("machine_id") or "").strip()[:128]
        project_id = (request.query_params.get("project_id") or "").strip()[:128]
        if machine_id:
            # machine_id가 명시된 조회는 마지막 스냅샷이라는 이력 표면이다 —
            # tombstone 머신의 보존 데이터를 조회할 수 있게 하되 조직 경계는
            # 유지한다. machine_id 없는 fleet 현재 목록은 store 쿼리가 숨긴다.
            machine = store.get_machine_including_retired(machine_id)
            if machine is None or str(machine.get("organization_id") or "") != scope.org_id:
                return ctx.err(404, "not_found", "machine not found", request)
        if project_id:
            proj = org_resource(store, scope.org_id, "project", project_id)
            if proj is None:
                return ctx.err(404, "not_found", "project not found", request)

        items = current_inventory_items(
            store,
            scope.org_id,
            machine_id=machine_id,
            project_id=project_id,
            include_retired_machine=bool(machine_id),
        )
        # (received_at, id) DESC 키셋 — 커서는 두 값의 튜플 비교로 필터.
        if cursor is not None:
            c_ts, c_id = cursor
            items = [
                r
                for r in items
                if (str(r.get("received_at") or ""), str(r.get("id") or "")) < (c_ts, c_id)
            ]
        page = items[:limit]
        nc = next_cursor(
            items,
            limit,
            key=lambda r: (str(r.get("received_at") or ""), str(r.get("id") or "")),
        )
        return {"items": page, "next_cursor": nc}
