"""commands 라우터 — 커넥터 명령 프로토콜 (06_API §4.2, spec 003 US1).

- GET  /api/v1/connectors/{connector_id}/commands — 제한 폴링.
  커넥터 credential은 자기 connector_id의 명령만, 조직 멤버는 조직 내
  임의 connector의 명령을 조회할 수 있다. limit(기본 50·최대 200)+
  cursor(created_at,id ASC keyset). 기본은 queued/running만 반환 —
  종료된 명령은 폴링 대상이 아니다.
- POST /api/v1/commands/{command_id}/claim — 원자 claim.
  store.claim_command의 단일 UPDATE CAS가 유일한 승자를 정하고
  fencing_token이 claim마다 +1 된다. 반환: fencing_token·
  lease_expires_at. Idempotency-Key 미사용 — lease 만료 후 재claim이
  같은 키를 재사용할 때 오래된 fence 응답이 재생되는 것을 막기 위해
  claim은 순수 CAS 멱등이다(응답 재사용보다 fence 정확성이 우선).
- POST /api/v1/commands/{command_id}/authorize-write — 단계별 쓰기 권한.
  services.writegrants.authorize_write가 fence·lease·epoch·승인·
  plan_hash·configuration drift·capability·step 원장을 재검증하고
  {grant_id, write_grant, expires_at}를 반환한다. Idempotency-Key
  미사용 — write_grant 원문이 멱등 캐시(redacted_response)에 저장되면
  안 되고(07 §8), (command_id,step_key) UNIQUE 원장이 도메인 멱등을
  제공한다(enroll의 credential 응답과 같은 예외).
- POST /api/v1/commands/{command_id}/results — fencing_token·단계 결과·
  전후 해시·재조회 증거. services.results.submit_results가 검증·대상
  결과 저장·operation 최종 분류·command 종료를 수행한다.
  Idempotency-Key 사용 — 응답에 비밀이 없고, 동일 본문 재전송은
  result_ref의 payload_sha256 비교로도 replay된다.

인증: 커넥터 Bearer credential(appctx._connector_credential —
credential_hash 조회, revoked_at IS NULL 조건) 또는 조직 멤버
(require_org). 커넥터는 command.connector_id 일치를 요구하고, 조직
멤버는 조직 스코프만 검사한다. command.connector가 철회됐으면 쓰기
경로(claim/authorize-write/results)는 409 connector_revoked.
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ...ops import recovery_epoch as epoch_ctl
from ...services import results as results_svc
from ...services import writegrants as writegrants_svc
from ...services.skill_registration import (
    InstallBlocked,
    install_package,
    verify_install_authorization,
)
from ..deps import principal_id, require_org
from ..idempotency import IdempotencyGuard
from ..pagination import cursor_decode, cursor_encode
from ..pagination import parse_limit as _parse_limit

# list_commands_for_connector의 created_at ASC,id ASC 정렬에 대응하는
# keyset 커서 — (created_at, id) 순으로 cursor 이후 행만 반환한다.
_CURSOR_PARTS = 2
_COMMAND_LIST_STATUSES = frozenset(
    {"queued", "running", "completed", "failed", "cancelled"}
)
# 폴링 기본 제외 — 종료된 명령은 다시 전달할 필요가 없다.
_POLL_ACTIVE_STATUSES = frozenset({"queued", "running"})


class _Caller:
    """인증된 호출자 — 커넥터 credential 또는 조직 멤버."""

    __slots__ = ("kind", "org_id", "connector_id", "principal")

    def __init__(
        self, *, kind: str, org_id: str, connector_id: str = "", principal: str = ""
    ) -> None:
        self.kind = kind
        self.org_id = org_id
        self.connector_id = connector_id
        self.principal = principal


def _caller_connector_id(caller: _Caller) -> str:
    """서비스 계층에 넘길 커넥터 id — 조직 멤버 호출은 "" (소유 검사 생략,
    조직 스코프만 적용)."""
    return caller.connector_id if caller.kind == "connector" else ""


def _resolve_caller(
    request: Request, ctx: Any, store: Any, *, min_role: str
) -> tuple[_Caller | None, JSONResponse | None]:
    """커넥터 credential 우선, 없으면 조직 멤버(require_org).

    커넥터 credential은 appctx._connector_credential이 해시 조회로 검증하고
    revoked_at IS NULL만 반환한다 — 철회된 credential은 여기 도달하기
    전에 미들웨어가 401로 끊는다. command.connector의 사후 철회는
    서비스 계층이 connector_revoked로 별도 판정한다."""
    conn = ctx._connector_credential(request)
    if conn is not None:
        org_id = str(conn.get("organization_id") or "")
        connector_id = str(conn.get("id") or "")
        if not org_id or not connector_id:
            return None, ctx.err(403, "forbidden", "no organization context", request)
        return (
            _Caller(
                kind="connector",
                org_id=org_id,
                connector_id=connector_id,
                principal=f"connector:{connector_id}",
            ),
            None,
        )
    scope, denied = require_org(request, ctx, store, min_role=min_role)
    if denied is not None:
        return None, denied
    assert scope is not None
    return (
        _Caller(
            kind=scope.kind,
            org_id=scope.org_id,
            principal=principal_id(scope),
        ),
        None,
    )


def _command_json(row: dict[str, Any]) -> dict[str, Any]:
    """커넥터 폴링 응답 — 실행에 필요한 필드만. lease_owner·result_ref
    원문 등 내부 필드는 노출하지 않는다(result_ref는 결과 제출 후 내부
    멱등 해시를 담는다)."""
    return {
        "id": row.get("id"),
        "operation_target_id": row.get("operation_target_id") or "",
        "connector_id": row.get("connector_id") or "",
        "action": row.get("action") or "",
        "status": row.get("status") or "",
        "fencing_token": row.get("fencing_token"),
        "lease_until": row.get("lease_until"),
        "recovery_epoch": row.get("recovery_epoch"),
        "payload_hash": row.get("payload_hash") or "",
        "authorization_ref": row.get("authorization_ref") or "",
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


# reason → (http_status, error_code). 명시되지 않은 reason은 409 conflict.
_REASON_TO_ERROR: dict[str, tuple[int, str]] = {
    "not_found": (404, "not_found"),
    "connector_revoked": (409, "connector_revoked"),
    "stale_fence": (409, "stale_fence"),
    "plan_hash_mismatch": (409, "plan_hash_mismatch"),
    "configuration_drift": (409, "configuration_drift"),
    "approval_expired": (409, "approval_expired"),
    "unsupported_capability": (409, "unsupported_capability"),
    "idempotency_conflict": (409, "idempotency_conflict"),
    "shared_dependency": (409, "shared_dependency"),
    "recovery_epoch_mismatch": (409, "recovery_epoch_mismatch"),
    "validation_failed": (422, "validation_failed"),
}


def _domain_error(request: Request, ctx: Any, reason: str, message: str) -> JSONResponse:
    status, code = _REASON_TO_ERROR.get(reason, (409, "conflict"))
    return ctx.err(status, code, message, request)


def _writegrants_error(
    request: Request, ctx: Any, exc: writegrants_svc.WriteGrantError
) -> JSONResponse:
    return _domain_error(request, ctx, exc.reason, str(exc))


def _results_error(
    request: Request, ctx: Any, exc: results_svc.ResultsError
) -> JSONResponse:
    return _domain_error(request, ctx, exc.reason, str(exc))


def _parse_json_body(
    body: bytes, request: Request, ctx: Any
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


def register(app: FastAPI, ctx: Any) -> None:
    @app.get("/api/v1/connectors/{connector_id}/commands")
    def list_connector_commands(connector_id: str, request: Request) -> Any:
        store = request.app.state.store
        caller, denied = _resolve_caller(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert caller is not None
        # "self" — 커넥터 credential이 자기 id를 몰라도 자기 명령만 조회한다.
        if connector_id == "self" and caller.kind == "connector":
            connector_id = caller.connector_id
        # 커넥터 credential은 자기 connector의 명령만 — 타 커넥터 id는
        # 존재 비공개로 404. 조직 멤버는 조직 스코프 내 connector만.
        if caller.kind == "connector" and caller.connector_id != connector_id:
            return ctx.err(404, "not_found", "connector not found", request)
        connector = store.get_connector(connector_id)
        if connector is None or str(connector.get("organization_id") or "") != caller.org_id:
            return ctx.err(404, "not_found", "connector not found", request)
        limit, err = _parse_limit(request, ctx)
        if err is not None:
            return err
        status = (request.query_params.get("status") or "").strip()
        if status and status not in _COMMAND_LIST_STATUSES:
            return ctx.err(
                422,
                "validation_failed",
                f"status must be one of {sorted(_COMMAND_LIST_STATUSES)}",
                request,
                details={"field": "status"},
            )
        cursor: tuple[str, str] | None = None
        raw_cursor = (request.query_params.get("cursor") or "").strip()
        if raw_cursor:
            decoded = cursor_decode(raw_cursor, parts=_CURSOR_PARTS)
            if decoded is None:
                return ctx.err(422, "invalid_cursor", "cursor is malformed", request)
            cursor = (decoded[0], decoded[1])
        # status 필터·keyset 커서를 SQL WHERE로 밀어 넣는다 — 종료 행이
        # 누적돼도 활성 커맨드 폴링이 굶지 않는다(구현은 store가
        # status IN + (created_at,id) > cursor를 직접 평가). status
        # 미지정 시 활성 상태(queued/running)만 반환한다.
        statuses = (status,) if status else tuple(sorted(_POLL_ACTIVE_STATUSES))
        rows = store.list_commands_for_connector(
            caller.org_id,
            connector_id,
            statuses=list(statuses),
            cursor=cursor,
            limit=limit + 1,
        )
        page = rows[:limit]
        nc = (
            cursor_encode(
                str(page[-1].get("created_at") or ""), str(page[-1].get("id") or "")
            )
            if len(rows) > limit and page
            else None
        )
        return {"items": [_command_json(r) for r in page], "next_cursor": nc}

    @app.post("/api/v1/commands/{command_id}/claim")
    async def claim_command_route(command_id: str, request: Request) -> Any:
        store = request.app.state.store
        settings = request.app.state.settings
        caller, denied = _resolve_caller(request, ctx, store, min_role="operator")
        if denied is not None:
            return denied
        assert caller is not None
        body = await request.body()
        payload, err = _parse_json_body(body, request, ctx)
        if err is not None:
            return err
        assert payload is not None
        command = store.get_command(command_id)
        if command is None or str(command.get("organization_id") or "") != caller.org_id:
            return ctx.err(404, "not_found", "command not found", request)
        # 커넥터 credential은 자기 connector의 명령만 claim할 수 있다.
        if (
            caller.kind == "connector"
            and str(command.get("connector_id") or "") != caller.connector_id
        ):
            return ctx.err(404, "not_found", "command not found", request)
        # command.connector 철회·복구 세대 불일치는 쓰기 경로에서 차단.
        command_connector_id = str(command.get("connector_id") or "")
        conn_row = store.get_connector(command_connector_id) if command_connector_id else None
        if conn_row is not None and conn_row.get("revoked_at"):
            return ctx.err(409, "connector_revoked", "connector credential was revoked", request)
        try:
            command_epoch = int(command.get("recovery_epoch") or 0)
        except (TypeError, ValueError):
            command_epoch = -1
        # 체크 시점에 제어 저장소 재조회 — settings 스냅샷은 복원 후 bump를 놓친다.
        if command_epoch != int(epoch_ctl.current_epoch(settings) or 1):
            return ctx.err(
                409,
                "recovery_epoch_mismatch",
                "command recovery_epoch does not match the current server epoch",
                request,
            )
        # New Skill installs are re-verified at claim; installed Skills are never touched.
        try:
            verify_install_authorization(store, caller.org_id, command)
        except InstallBlocked as e:
            return ctx.err(e.status, e.code, str(e), request, details=e.details or None)
        claimed = store.claim_command(
            command_id,
            organization_id=caller.org_id,
            connector_id=command_connector_id,
            owner=caller.principal,
            lease_seconds=int(getattr(settings, "command_lease_seconds", 120) or 120),
        )
        if claimed is None:
            fresh = store.get_command(command_id)
            fresh_status = str((fresh or {}).get("status") or "")
            if fresh_status in ("completed", "failed", "cancelled"):
                return ctx.err(409, "conflict", "command already finished", request)
            return ctx.err(
                409,
                "conflict",
                "command is already claimed by a live lease",
                request,
            )
        # 실행기가 authorize-write 본문을 만들려면 대상 구성 해시가 필요하다 —
        # claim 응답에 포함해 별도 조회 없이 한 번에 받게 한다.
        target_row = (
            store.get_operation_target(str(claimed.get("operation_target_id") or "")) or {}
        )
        resp = {
            "command_id": command_id,
            "status": "running",
            "fencing_token": claimed.get("fencing_token"),
            "lease_expires_at": claimed.get("lease_until"),
            "operation_target_id": claimed.get("operation_target_id") or "",
            "action": claimed.get("action") or "",
            "payload_hash": claimed.get("payload_hash") or "",
            "expected_configuration_hash": str(
                target_row.get("expected_configuration_hash") or ""
            ),
            "recovery_epoch": claimed.get("recovery_epoch"),
        }
        ctx._audit(
            request,
            "command_claimed",
            organization_id=caller.org_id,
            actor_type=caller.kind,
            actor_id=caller.principal,
            details={
                "command_id": command_id,
                "fencing_token": claimed.get("fencing_token"),
                "lease_expires_at": claimed.get("lease_until"),
                "connector_id": command_connector_id,
            },
            operation_id=None,
        )
        return resp

    @app.get("/api/v1/commands/{command_id}/package")
    def command_package_route(command_id: str, request: Request) -> Any:
        """Approved Skill package bytes for the connector that holds the claim.

        Connector credential only; the command must be this connector's running install.
        Approval is re-derived here; authorize-write re-checks the staged hash later."""
        from ...artifacts.local import LocalArtifactStore

        store = request.app.state.store
        settings = request.app.state.settings
        caller, denied = _resolve_caller(request, ctx, store, min_role="operator")
        if denied is not None:
            return denied
        assert caller is not None
        if caller.kind != "connector":
            return ctx.err(403, "forbidden", "connector credential required", request)
        command = store.get_command(command_id)
        if (
            command is None
            or str(command.get("organization_id") or "") != caller.org_id
            or str(command.get("connector_id") or "") != caller.connector_id
        ):
            return ctx.err(404, "not_found", "command not found", request)
        if command.get("action") != "install" or command.get("status") != "running":
            return ctx.err(
                409, "conflict", "package is available only for a claimed install", request
            )
        try:
            package = install_package(store, caller.org_id, command)
        except InstallBlocked as e:
            return ctx.err(e.status, e.code, str(e), request, details=e.details or None)
        ref = package["artifact_ref"]
        root = getattr(settings, "artifact_root", None) or Path("data/artifacts")
        try:
            data = LocalArtifactStore(root).read(caller.org_id, str(ref.get("storage_key") or ""))
        except Exception:  # noqa: BLE001 — any storage failure blocks delivery
            return ctx.err(409, "package_unavailable", "package content unreadable", request)
        if hashlib.sha256(data).hexdigest() != ref.get("sha256"):
            return ctx.err(409, "package_unavailable", "package integrity check failed", request)
        ctx._audit(
            request,
            "command_package_delivered",
            organization_id=caller.org_id,
            actor_type=caller.kind,
            actor_id=caller.principal,
            details={
                "command_id": command_id,
                "package_sha256": package["package_sha256"],
                "artifact_id": ref.get("id"),
            },
            operation_id=None,
        )
        out = {
            "command_id": command_id,
            "name": package["name"],
            "package_sha256": package["package_sha256"],
            "media_type": "application/zip",
            "archive_b64": base64.b64encode(data).decode("ascii"),
        }
        if package.get("skill_source_id"):
            out["skill_source_id"] = package["skill_source_id"]
        return out

    @app.post("/api/v1/commands/{command_id}/authorize-write")
    async def authorize_write_route(command_id: str, request: Request) -> Any:
        store = request.app.state.store
        settings = request.app.state.settings
        caller, denied = _resolve_caller(request, ctx, store, min_role="operator")
        if denied is not None:
            return denied
        assert caller is not None
        body = await request.body()
        payload, err = _parse_json_body(body, request, ctx)
        if err is not None:
            return err
        assert payload is not None
        # Immediately before the local write: approval must still hold and the staged
        # package hash computed by the connector must equal the approved package.
        pending = store.get_command(command_id)
        if pending is not None and str(pending.get("organization_id") or "") == caller.org_id:
            try:
                verify_install_authorization(
                    store,
                    caller.org_id,
                    pending,
                    package_sha256=str(payload.get("package_sha256") or "") or None,
                    require_hash=True,
                )
            except InstallBlocked as e:
                return ctx.err(e.status, e.code, str(e), request, details=e.details or None)
        try:
            result = writegrants_svc.authorize_write(
                store,
                settings,
                command_id=command_id,
                organization_id=caller.org_id,
                caller_connector_id=_caller_connector_id(caller),
                body=payload,
            )
        except writegrants_svc.WriteGrantError as e:
            return _writegrants_error(request, ctx, e)
        # grant 발급 감사 — grant 원문·해시는 기록하지 않는다(07 §8).
        ctx._audit(
            request,
            "command_write_grant_issued",
            organization_id=caller.org_id,
            actor_type=caller.kind,
            actor_id=caller.principal,
            details={
                "grant_id": result.get("grant_id"),
                "command_id": command_id,
                "step_key": result.get("step_key"),
                "fencing_token": result.get("fencing_token"),
                "expires_at": result.get("expires_at"),
                "reissued": result.get("reissued"),
            },
        )
        return {
            "grant_id": result.get("grant_id"),
            "write_grant": result.get("write_grant"),
            "expires_at": result.get("expires_at"),
            "step_key": result.get("step_key"),
            "fencing_token": result.get("fencing_token"),
        }

    @app.post("/api/v1/commands/{command_id}/results")
    async def command_results_route(command_id: str, request: Request) -> Any:
        store = request.app.state.store
        settings = request.app.state.settings
        caller, denied = _resolve_caller(request, ctx, store, min_role="operator")
        if denied is not None:
            return denied
        assert caller is not None
        body = await request.body()
        guard = IdempotencyGuard.begin(
            request,
            store,
            principal_id=caller.principal,
            route=f"{request.method} {request.url.path}",
            body=body,
        )
        if isinstance(guard, JSONResponse):
            return guard
        if guard.replay_response is not None:
            return guard.replay_response
        payload, err = _parse_json_body(body, request, ctx)
        if err is not None:
            guard.release()
            return err
        assert payload is not None
        try:
            result = results_svc.submit_results(
                store,
                settings,
                command_id=command_id,
                organization_id=caller.org_id,
                caller_connector_id=_caller_connector_id(caller),
                body=payload,
            )
        except results_svc.ResultsError as e:
            guard.release()
            return _results_error(request, ctx, e)
        ctx._audit(
            request,
            "command_results_recorded",
            organization_id=caller.org_id,
            actor_type=caller.kind,
            actor_id=caller.principal,
            details={
                "command_id": command_id,
                "operation_id": result.get("operation_id"),
                "operation_target_id": result.get("operation_target_id"),
                "fencing_token": payload.get("fencing_token"),
                "target_status": result.get("target_status"),
                "operation_status": result.get("operation_status"),
                "grant_ids": result.get("grant_ids") or [],
                "performed_at": result.get("performed_at") or "",
                "replayed": result.get("replayed"),
            },
            operation_id=str(result.get("operation_id") or "") or None,
        )
        guard.store_response(status=200, payload=result, resource_id=command_id)
        return result
