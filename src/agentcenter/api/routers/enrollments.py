"""enrollments 라우터 — 커넥터 등록 토큰 발급·소비 (06_API §1.2·§2).

- POST /api/v1/connector-enrollments: operator+(session/api_key).
  대상 머신을 조직 스코프에서 확인한 뒤 10분 일회용 등록 토큰을 발급한다.
  machine_id를 생략하면 미바인딩 토큰 — enroll 시 머신이 자동 생성된다
  (spec 009, contracts/self-enroll.md). 토큰 원문은 이 응답 1회에만
  포함 — DB에는 SHA-256 해시만 저장된다.
- POST /api/v1/connectors/enroll: 등록 토큰 자체가 인증 수단 —
  security_middleware와 csrf가 이 경로를 면제한다(app.py·csrf.py).
  토큰은 원자적으로 1회만 소비되고 커넥터 credential 원문도 1회만 반환.
  미바인딩 토큰은 {token, machine:{name,os}}를 요구한다 — machine.name/os는
  표시용 메타데이터이며 조직은 토큰의 organization_id만 사용한다.

멱등성 예외(06_API §1.2): 두 엔드포인트 모두 비밀(등록 토큰·자격증명)
원문을 발급한다. "비밀 발급은 일반 멱등 응답 재생의 예외"이므로
Idempotency-Key를 요구하지 않고, 응답 원문을 idempotency_records에
저장하지 않는다 — 재시도는 새 등록+이전 credential 철회로 복구한다.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from ...services.connectors import (
    EnrollMachineError,
    enroll_with_token,
    issue_enrollment,
    issue_install_key,
    list_install_keys,
    live_cross_org_fingerprint_matches,
    revoke_install_key_with_cascade,
)
from ...services.installer import build_installer, validate_base_url
from ..deps import org_resource, principal_id, require_org, resolve_explicit_org_target
from ..json_body import parse_json_object as _parse_json_object


def _optional_int(raw: Any, field: str) -> tuple[int | None, str | None]:
    """JSON 선택 정수 필드 — bool/float/문자열은 거부(int() 암묵 변환 금지:
    true→1, 1.9→1 같은 조용한 변형 방지). (값, 실패 필드명) 반환."""
    if raw is None:
        return None, None
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None, field
    return raw, None


def register(app: FastAPI, ctx: Any) -> None:
    @app.post("/api/v1/connector-enrollments")
    async def create_connector_enrollment(request: Request) -> Any:
        """운영자가 일회용 등록 토큰 발급 (10분 만료).

        machine_id 제공 시 바인딩 토큰, 생략/null이면 미바인딩 토큰 —
        enroll 시 클라이언트 보고 machine{name,os}로 머신이 자동 생성된다
        (contracts/self-enroll.md)."""
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="")
        if denied is not None:
            return denied
        assert scope is not None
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
        )
        if target_err is not None:
            return target_err
        assert target_org is not None
        machine_id = str(payload.get("machine_id") or "").strip()
        if machine_id:
            # 대상 머신은 발급 대상 조직 스코프 — 다른 조직 머신은 404.
            machine = org_resource(store, target_org, "machine", machine_id)
            if machine is None:
                return ctx.err(404, "not_found", "machine not found", request)
        token, row = issue_enrollment(
            store,
            target_org,
            machine_id or None,
            created_by=principal_id(scope),
        )
        # 감사 로그에 토큰 원문을 남기지 않는다 — enrollment_id만 기록.
        ctx._audit(
            request,
            "connector_enrollment_created",
            organization_id=target_org,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={
                "enrollment_id": row.get("id"),
                "machine_id": row.get("machine_id"),
                "expires_at": row.get("expires_at"),
            },
        )
        return JSONResponse(
            status_code=201,
            content={
                "enrollment_id": row.get("id"),
                "machine_id": row.get("machine_id"),
                "token": token,
                "expires_at": row.get("expires_at"),
            },
        )

    @app.post("/api/v1/install-keys")
    async def create_install_key(request: Request) -> Any:
        """조직 설치 키 발급 — 상용 무인 배포용 재사용 enroll 키 (operator+).

        body: {label?, ttl_days?} — ttl_days 생략/null이면 무기한.
        평문 키는 이 응답 1회에만 포함되고 DB에는 해시만 저장된다.
        enroll 시 일회용 토큰과 동일하게 machine{name,os}로 머신이
        자동 생성되지만 키는 소비되지 않고 반복 사용 가능하다."""
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="")
        if denied is not None:
            return denied
        assert scope is not None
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
        )
        if target_err is not None:
            return target_err
        assert target_org is not None
        label = str(payload.get("label") or "").strip()[:200]
        ttl_days, bad_field = _optional_int(payload.get("ttl_days"), "ttl_days")
        if bad_field is not None:
            return ctx.err(
                422,
                "validation_failed",
                f"{bad_field} must be an integer or null",
                request,
                details={"field": bad_field},
            )
        max_uses, bad_field = _optional_int(payload.get("max_uses"), "max_uses")
        if bad_field is not None:
            return ctx.err(
                422,
                "validation_failed",
                f"{bad_field} must be an integer or null",
                request,
                details={"field": bad_field},
            )
        try:
            key, row = issue_install_key(
                store,
                target_org,
                label=label,
                created_by=principal_id(scope),
                ttl_days=ttl_days,
                max_uses=max_uses,
            )
        except ValueError as exc:
            field = "ttl_days" if "ttl_days" in str(exc) else "max_uses"
            return ctx.err(
                422,
                "validation_failed",
                str(exc),
                request,
                details={"field": field},
            )
        ctx._audit(
            request,
            "install_key_created",
            organization_id=target_org,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={
                "install_key_id": row.get("id"),
                "label": row.get("label"),
                "expires_at": row.get("expires_at"),
            },
        )
        return JSONResponse(
            status_code=201,
            content={
                "install_key_id": row.get("id"),
                "label": row.get("label"),
                "key": key,
                "expires_at": row.get("expires_at"),
                "max_uses": row.get("max_uses"),
                "created_at": row.get("created_at"),
            },
        )

    @app.get("/api/v1/install-keys")
    async def get_install_keys(request: Request) -> Any:
        """조직 설치 키 목록 — key_hash는 포함하지 않는다 (operator+)."""
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="operator")
        if denied is not None:
            return denied
        assert scope is not None
        rows = list_install_keys(store, scope.org_id)
        return {"items": rows}

    @app.post("/api/v1/install-keys/{key_id}/revoke")
    async def revoke_install_key_endpoint(request: Request, key_id: str) -> Any:
        """설치 키 폐기 — 이후 enroll 시도는 401 (operator+)."""
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="operator")
        if denied is not None:
            return denied
        assert scope is not None
        row, cascaded = revoke_install_key_with_cascade(store, scope.org_id, key_id)
        if row is None:
            return ctx.err(404, "not_found", "install key not found", request)
        ctx._audit(
            request,
            "install_key_revoked",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={"install_key_id": key_id, "cascaded_connectors": cascaded},
        )
        return {"install_key": row}

    @app.post("/api/v1/collector/installer")
    async def collector_installer(request: Request) -> Any:
        """원클릭 설치 스크립트 — device-code enrollment용으로 발급.

        멤버(viewer+) 세션 전용 — 스크립트에는 어떤 credential도 넣지
        않는다. 실행한 머신이 user code를 출력하고 조직 멤버가 UI에서
        승인해야 등록이 완료되므로 다운로드 자체는 무해하며, device verify
        승인과 같은 멤버십 기준을 적용한다(skill-ops-authz-v2 정합).
        body: {os: "macos"|"windows"|"linux", arch?: "x64"|"arm"}."""
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        # 플랫폼별 스크립트 생성은 조직 단위로 발급 빈도를 제한한다.
        if ctx._rate_hit("collector_installer", f"org:{scope.org_id}", 3600.0, 30):
            return ctx.err(
                429, "too_many_attempts", "installer download rate limit exceeded", request
            )
        body = await request.body()
        payload, err = _parse_json_object(request, body, ctx)
        if err is not None:
            return err
        assert payload is not None
        os_name = str(payload.get("os") or "").strip().lower()
        arch = str(payload.get("arch") or "").strip().lower()
        if os_name not in {"macos", "windows", "linux"}:
            return ctx.err(
                422,
                "validation_failed",
                "os must be macos, windows, or linux",
                request,
                details={"field": "os"},
            )
        if arch not in {"", "x64", "arm"}:
            return ctx.err(
                422,
                "validation_failed",
                "arch must be x64 or arm",
                request,
                details={"field": "arch"},
            )
        settings = request.app.state.settings
        base_url = str(getattr(settings, "public_base_url", "") or "") or str(
            request.base_url
        ).rstrip("/")
        try:
            base_url = validate_base_url(base_url)
        except ValueError as exc:
            return ctx.err(422, "validation_failed", str(exc), request)
        try:
            filename, media_type, script = build_installer(os_name, base_url, arch)
        except ValueError as exc:
            return ctx.err(422, "validation_failed", str(exc), request)
        ctx._audit(
            request,
            "collector_installer_downloaded",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            details={"os": os_name, "arch": arch or "any"},
        )
        return Response(
            content=script,
            media_type=media_type,
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "X-AgentCenter-Filename": filename,
                "Cache-Control": "no-store",
            },
        )

    @app.post("/api/v1/connectors/enroll")
    async def enroll_connector(request: Request) -> Any:
        """등록 토큰/설치 키 소비 → 머신 결합 connector 자격증명 발급."""
        store = request.app.state.store
        body = await request.body()
        payload, err = _parse_json_object(request, body, ctx)
        if err is not None:
            return err
        assert payload is not None
        token = str(payload.get("token") or "").strip()
        if not token:
            return ctx.err(
                422,
                "validation_failed",
                "token is required",
                request,
                details={"field": "token"},
            )
        # machine 페이로드는 미바인딩 토큰에서만 의미가 있다 — 바인딩
        # 토큰이면 서비스가 무시한다(계약). 검증 실패는 422 + field.
        enrollment_context: dict[str, Any] = {}
        try:
            result = enroll_with_token(
                store,
                token,
                settings=request.app.state.settings,
                machine=payload.get("machine"),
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
        if result is None:
            # 미존재·만료·이미 소비를 구분하지 않는다 — 토큰 오라클 방지.
            # rate limit은 실패한 시도에만 적용한다 — 유효 토큰/설치 키의
            # 정상 등록(NAT 뒤 대량 설치)은 카운트되지 않아야 한다.
            ip = request.client.host if request.client else "-"
            if ctx._rate_hit("connector_enroll", f"ip:{ip}", 60.0, 30):
                return ctx.err(429, "too_many_attempts", "rate limit exceeded", request)
            return ctx.err(
                401,
                "invalid_enrollment",
                "enrollment token is invalid, expired, or already used",
                request,
            )
        connector, credential = result
        cross_org_matches: list[dict[str, str]] = []
        if enrollment_context.get("unbound"):
            machine = store.get_machine(str(connector.get("machine_id") or ""))
            cross_org_matches = live_cross_org_fingerprint_matches(
                store,
                str(connector.get("organization_id") or ""),
                str((machine or {}).get("fingerprint") or ""),
                str(enrollment_context.get("actor_principal") or ""),
            )
        details: dict[str, Any] = {
            "connector_id": connector.get("id"),
            "machine_id": connector.get("machine_id"),
        }
        if cross_org_matches:
            # 감사는 건수만 남긴다 — 조직명/id/fingerprint는 조직 경계를 넘는다.
            details["cross_org_match_count"] = len(cross_org_matches)
        ctx._audit(
            request,
            "connector_enrolled",
            organization_id=str(connector.get("organization_id") or ""),
            actor_type="connector",
            actor_id=str(connector.get("id") or ""),
            details=details,
        )
        return JSONResponse(
            status_code=201,
            content={
                "connector_id": connector.get("id"),
                "machine_id": connector.get("machine_id"),
                "organization_id": connector.get("organization_id"),
                "credential": credential,
                "recovery_epoch": connector.get("recovery_epoch") or "",
                "cross_org_match_count": len(cross_org_matches),
            },
        )
