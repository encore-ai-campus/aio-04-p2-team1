"""device_enroll 라우터 — 설치 파일에 키를 박지 않는 디바이스 코드 등록.

흐름 (device authorization grant):

- POST /api/v1/collector/device/start (무인증)
  설치 스크립트가 machine{name,os}·fingerprint를 보고하고 device_code
  (비밀, 폴링용)·user_code(사람 입력용 8자리)를 받는다. TTL 600s.
  device_code 원문은 응답에만 존재하고 DB에는 해시만 남는다.
- GET /api/v1/collector/device/verify?code=XXXX-XXXX (세션)
  운영자가 입력한 코드의 머신 정보·상태를 확인한다. organization_id가
  있으면 그 명시 대상, 없으면 legacy scope에서 operator 권한을 검사한다.
  조직에 결합된 코드는 그 조직만 볼 수 있다(그 외 404).
- POST /api/v1/collector/device/verify (세션)
  승인 — 검증된 대상 조직과 요청 principal에 결합한다. 404/409/410을
  구분하고, 조직에 결합된 코드는 그 조직만 재승인할 수 있다.
- POST /api/v1/collector/device/token (무인증)
  클라이언트 폴링 — pending 202, approved 200, 그 외 400 device_invalid.
  credential(선택)을 클라이언트가 미리 보내면 응답에서 생략하고, 이미
  소비된 코드는 같은 credential로 ids를 멱등 재생한다. 승인 소비는
  단일 tx CAS.

start/token은 세션이 아니라 device_code가 인증 수단이다 — app.py의
security_middleware 면제 목록에 두 경로가 등록돼야 한다(부모 배선).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ...services.connectors import (
    DeviceEnrollmentError,
    EnrollMachineError,
    _machine_meta,
    approve_device_enrollment,
    device_enrollment_cross_org_matches,
    get_device_enrollment,
    is_client_credential,
    live_cross_org_fingerprint_matches,
    poll_device_enrollment,
    start_device_enrollment,
)
from ..deps import principal_id, require_org, resolve_explicit_org_target
from ..json_body import parse_json_object as _parse_json_object


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "-"


def _throttled(
    ctx: Any, request: Request, bucket: str, limit: int, window: float = 60.0
) -> JSONResponse | None:
    """실패한 시도만 IP 기준으로 제한한다 — 성공한 운영자 작업은 통과."""
    if ctx._rate_hit(bucket, f"ip:{_client_ip(request)}", window, limit):
        return ctx.err(429, "too_many_attempts", "rate limit exceeded", request)
    return None


def _verification_uri(request: Request, settings: Any, user_code: str) -> str:
    base = str(getattr(settings, "public_base_url", "") or "") or str(request.base_url)
    # 정식 승인 화면은 인프라 섹션 — #device는 구형 리다이렉트용이라
    # 새로 열리는 수집기가 레거시 해시로 들어가지 않게 한다.
    return f"{base.rstrip('/')}/app/#infra?code={user_code}"


def register(app: FastAPI, ctx: Any) -> None:
    @app.post("/api/v1/collector/device/start")
    async def device_start(request: Request) -> Any:
        """무인증 디바이스 코드 발급 — 설치 스크립트가 호출한다."""
        store = request.app.state.store
        settings = request.app.state.settings
        if ctx._rate_hit("device_start", f"ip:{_client_ip(request)}", 60.0, 30):
            return ctx.err(429, "too_many_attempts", "rate limit exceeded", request)
        body = await request.body()
        payload, err = _parse_json_object(request, body, ctx)
        if err is not None:
            return err
        assert payload is not None
        machine_payload = payload.get("machine")
        # fingerprint는 계약상 최상위 필드 — _machine_meta가 기대하는
        # machine 객체 안으로 접어 검증을 한 곳에 모은다.
        if isinstance(machine_payload, Mapping):
            machine_payload = {
                **machine_payload,
                "fingerprint": payload.get(
                    "fingerprint", machine_payload.get("fingerprint")
                ),
            }
        try:
            name, os_name, fingerprint = _machine_meta(machine_payload)
        except EnrollMachineError as exc:
            return ctx.err(
                422,
                "validation_failed",
                exc.message,
                request,
                details={"field": exc.field},
            )
        issued = start_device_enrollment(store, name, os_name, fingerprint)
        ctx._audit(
            request,
            "device_enroll_started",
            organization_id="",
            actor_type="device",
            actor_id=issued["user_code"],
            details={
                "user_code": issued["user_code"],
                "machine_name": name,
                "expires_at": issued["expires_at"],
            },
        )
        return JSONResponse(
            status_code=201,
            content={
                "device_code": issued["device_code"],
                "user_code": issued["user_code"],
                "verification_uri": _verification_uri(
                    request, settings, issued["user_code"]
                ),
                "expires_at": issued["expires_at"],
                "interval": issued["interval"],
            },
        )

    @app.get("/api/v1/collector/device/verify")
    async def device_verify_lookup(request: Request, code: str = "") -> Any:
        """멤버 코드 확인 — 존재하지 않으면 404."""
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="")
        if denied is not None:
            return denied
        assert scope is not None
        target_org, target_err = resolve_explicit_org_target(
            request,
            ctx,
            store,
            scope,
            request.query_params.get("organization_id"),
            min_role="viewer",
        )
        if target_err is not None:
            return target_err
        assert target_org is not None
        detail = get_device_enrollment(store, code)
        bound_org = str((detail or {}).get("organization_id") or "")
        if detail is None or (bound_org and bound_org != target_org):
            # 실패한 조회만 카운트 — 유효한 운영자 확인은 스로틀하지 않는다.
            limited = _throttled(ctx, request, "device_verify", 30)
            if limited is not None:
                return limited
            return ctx.err(404, "not_found", "device enrollment not found", request)
        return {
            **detail,
            "cross_org_matches": device_enrollment_cross_org_matches(
                store,
                code,
                target_org,
                principal_id(scope),
            ),
        }

    @app.post("/api/v1/collector/device/verify")
    async def device_verify_approve(request: Request) -> Any:
        """멤버 승인 — 요청자 조직·principal에 결합한다.

        팀 신뢰 모델(skill-ops-authz-v2)에서 멤버는 자기 머신 수집기를
        스스로 등록할 수 있다."""
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="")
        if denied is not None:
            return denied
        assert scope is not None
        # 승인 시도 자체를 스로틀 — 성공 승인은 머신·커넥터를 실제로 만들므로
        # 무제한이면 멤버가 인벤토리를 오염시킬 수 있다(리뷰 F-2). 조회 실패와는
        # 별도 버킷 — 유효 승인이 조회 실패 누적으로 막히면 안 된다.
        limited = _throttled(ctx, request, "device_verify_approve", 30)
        if limited is not None:
            return limited
        body = await request.body()
        payload, err = _parse_json_object(request, body, ctx)
        if err is not None:
            return err
        assert payload is not None
        target_org, target_err = resolve_explicit_org_target(
            request,
            ctx,
            store,
            scope,
            payload.get("organization_id"),
            min_role="viewer",
        )
        if target_err is not None:
            return target_err
        assert target_org is not None
        user_code = str(payload.get("user_code") or "").strip()
        if not user_code:
            return ctx.err(
                422,
                "validation_failed",
                "user_code is required",
                request,
                details={"field": "user_code"},
            )
        try:
            row = approve_device_enrollment(
                store,
                user_code,
                target_org,
                principal_id(scope),
            )
        except DeviceEnrollmentError as exc:
            # 실패한 승인만 카운트 — 유효한 운영자 승인은 스로틀하지 않는다.
            limited = _throttled(ctx, request, "device_verify", 30)
            if limited is not None:
                return limited
            return ctx.err(exc.status, exc.code, exc.message, request)
        ctx._audit(
            request,
            "device_enroll_approved",
            organization_id=target_org,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={
                "enrollment_id": row.get("id"),
                "user_code": row.get("user_code"),
                "machine_name": row.get("machine_name"),
            },
        )
        return {
            "status": "approved",
            "machine_name": row.get("machine_name") or "",
            "machine_os": row.get("machine_os") or "",
            "organization_id": str(row.get("organization_id") or target_org),
            "cross_org_matches": device_enrollment_cross_org_matches(
                store,
                user_code,
                target_org,
                principal_id(scope),
            ),
        }

    @app.post("/api/v1/collector/device/token")
    async def device_token(request: Request) -> Any:
        """무인증 폴링 — pending 202, approved 200, 그 외 400.

        클라이언트가 credential(`ac_` + URL-safe 20~64자)을 미리 만들어
        보내면 그 해시로 커넥터를 만들고 응답에서 credential을 생략한다.
        이미 소비된 코드는 같은 credential로만 ids를 멱등 재생한다."""
        store = request.app.state.store
        settings = request.app.state.settings
        body = await request.body()
        payload, err = _parse_json_object(request, body, ctx)
        if err is not None:
            return err
        assert payload is not None
        device_code = str(payload.get("device_code") or "").strip()
        if not device_code:
            return ctx.err(
                422,
                "validation_failed",
                "device_code is required",
                request,
                details={"field": "device_code"},
            )
        raw_credential = payload.get("credential")
        if raw_credential is not None and not is_client_credential(raw_credential):
            return ctx.err(
                422,
                "validation_failed",
                "credential must be ac_ + 20-64 URL-safe chars",
                request,
                details={"field": "credential"},
            )
        credential = raw_credential if isinstance(raw_credential, str) else None
        enrollment_context: dict[str, Any] = {}
        try:
            result = poll_device_enrollment(
                store,
                device_code,
                settings=settings,
                credential=credential,
                enrollment_context_out=enrollment_context,
            )
        except EnrollMachineError as exc:
            return ctx.err(
                422,
                "validation_failed",
                exc.message,
                request,
                details={"field": exc.field},
            )
        except DeviceEnrollmentError as exc:
            # 실패한 폴링만 레이트리밋한다 — 정상 pending 폴링은 카운트하지
            # 않는다(interval 5s로 정상 대기는 잦다).
            limited = _throttled(ctx, request, "device_token", 60)
            if limited is not None:
                return limited
            return ctx.err(exc.status, exc.code, exc.message, request)
        if result.get("status") == "pending":
            return JSONResponse(status_code=202, content={"status": "pending"})
        replayed = bool(result.get("replayed"))
        machine = store.get_machine(str(result.get("machine_id") or ""))
        cross_org_matches = live_cross_org_fingerprint_matches(
            store,
            str(result.get("organization_id") or ""),
            str((machine or {}).get("fingerprint") or ""),
            str(enrollment_context.get("actor_principal") or ""),
        )
        details: dict[str, Any] = {
            "enrollment_id": result.get("enrollment_id"),
            "connector_id": result.get("connector_id"),
            "machine_id": result.get("machine_id"),
        }
        if cross_org_matches:
            details["cross_org_match_count"] = len(cross_org_matches)
        ctx._audit(
            request,
            "device_enroll_replayed" if replayed else "device_enroll_consumed",
            organization_id=str(result.get("organization_id") or ""),
            actor_type="device",
            actor_id=str(result.get("enrollment_id") or ""),
            details=details,
        )
        content: dict[str, Any] = {
            "status": "approved",
            "connector_id": result.get("connector_id"),
            "machine_id": result.get("machine_id"),
            "organization_id": str(result.get("organization_id") or ""),
            "recovery_epoch": result.get("recovery_epoch") or "",
            "cross_org_match_count": len(cross_org_matches),
        }
        if result.get("credential") is not None:
            content["credential"] = result["credential"]
        return content
