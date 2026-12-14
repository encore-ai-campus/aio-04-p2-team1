"""connectors 라우터 — 커넥터 자격증명 관리 (06_API §2).

- POST /api/v1/connectors/{connector_id}/revoke: operator+ + Idempotency-Key.
  자격증명 철회 — 이후 Bearer credential 조회(store.get_connector_by_credential의
  revoked_at IS NULL 조건)가 실패해 커넥터 인증이 차단된다. 이미 철회된
  커넥터에 대한 재호출은 200으로 수렴한다(revoke는 본질적으로 멱등 —
  06 §1의 "금지 행동 403 / 미존재 404"와 무관하게 같은 상태를 반환).
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ..deps import principal_id, require_org
from ..idempotency import IdempotencyGuard


def register(app: FastAPI, ctx: Any) -> None:
    @app.post("/api/v1/connectors/{connector_id}/revoke")
    async def revoke_connector(request: Request, connector_id: str) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="operator")
        if denied is not None:
            return denied
        assert scope is not None
        conn = store.get_connector(connector_id)
        # 다른 조직의 connector_id도 404 — 존재를 공개하지 않는다.
        if conn is None or str(conn.get("organization_id") or "") != scope.org_id:
            return ctx.err(404, "not_found", "connector not found", request)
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
        already_revoked = bool(conn.get("revoked_at"))
        if not already_revoked:
            store.revoke_connector(connector_id)
        fresh = store.get_connector(connector_id) or conn
        resp = {
            "connector_id": connector_id,
            "revoked": True,
            "revoked_at": fresh.get("revoked_at"),
        }
        ctx._audit(
            request,
            "connector_revoked",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={
                "connector_id": connector_id,
                "machine_id": conn.get("machine_id"),
                "already_revoked": already_revoked,
            },
        )
        guard.store_response(status=200, payload=resp, resource_id=connector_id)
        return resp
