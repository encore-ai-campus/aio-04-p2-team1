"""auth 라우터 — OIDC 로그인·세션·/me.

jobMate routers/auth.py의 OIDC 경로를 agentcenter 계약에 맞게 단순화:
- 사용자는 (oidc_issuer, oidc_subject) UNIQUE 키로 JIT 프로비저닝한다
  (별도 oidc_identities 테이블 없음 — 07_DB §3 users 정의).
- 비밀번호·MFA·이메일 인증 토큰 경로는 없다(OIDC 전용 인증 모델).
- 멤버십이 하나도 없는 신규 사용자는 개인 조직을 만들어 operator로 둔다
  (FOUNDATION_NOTES 참조 — 온보딩 정책은 도메인 결정 전 임시 기본값).
"""

from __future__ import annotations

import hmac
import json
import logging
import re
import secrets
from collections.abc import Mapping
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse

from ...security import (
    OAUTH_STATE_COOKIE,
    SESSION_COOKIE,
    allowed_emails,
    email_allowed,
    hash_token,
)
from ...services import oidc as oidc_svc
from ...store.db import Store

logger = logging.getLogger("agentcenter.api.auth")

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# OIDC 콜백 후 돌아갈 곳 — 해시 라우트의 기기 코드만 허용한다(오픈 리다이렉트 방지).
_LOGIN_NEXT_RE = re.compile(r"^#device\?code=[A-Za-z0-9]{4}-[A-Za-z0-9]{4}$")
OAUTH_NEXT_COOKIE = "agentcenter_oidc_next"


def _safe_login_next(raw: Any) -> str:
    value = str(raw or "")
    return value if _LOGIN_NEXT_RE.fullmatch(value) else ""


def _allowlist_denied(check_email: str) -> bool:
    """허용 목록이 설정됐는데 검사할 이메일이 없으면 거부한다.

    이메일 없는 OIDC 주체가 조직·멤버십을 JIT 생성하는 부작용을 막는다."""
    return bool(allowed_emails()) and not check_email


def _login_email(claims: Mapping[str, Any], stored_email: str) -> tuple[str, str]:
    """(허용 목록 검사용 이메일, 저장할 이메일).

    기존 계정이라도 새 이메일 클레임이 미검증이면 신뢰하지 않는다 —
    허용 목록을 미검증 주소로 통과시키거나 저장된 검증 주소를 덮어쓰지 않는다."""
    stored = str(stored_email or "").strip().lower()
    email = str(claims.get("email") or "").strip().lower()
    if email and claims.get("email_verified") is not True:
        return stored, stored_email
    return (email or stored), (email or stored_email)


def register(app: FastAPI, ctx: Any) -> None:
    def _store(request: Request) -> Store:
        return request.app.state.store

    def _settings(request: Request) -> Any:
        return request.app.state.settings

    def _oidc_redirect(request: Request, cfg: Any) -> str:
        """login/callback 공용 redirect_uri — public_base_url(설정값)을
        Host 헤더보다 우선해 Host 인젝션으로 IdP 등록 도메인과 다른
        redirect_uri가 만들어지는 것을 막는다. 양쪽이 반드시 이 함수를
        통해 동일 값을 만들어야 redirect_uri가 일치한다."""
        return oidc_svc.redirect_uri(
            cfg,
            str(request.base_url),
            public_base_url=getattr(_settings(request), "public_base_url", "") or "",
        )

    def _back(request: Request, reason: str) -> RedirectResponse:
        """로그인 실패 — 웹 앱으로 돌아가며 에러 코드를 query로 전달한다.
        세부 사유·내부 정보는 URL에 넣지 않는다(사용자에게는 일반 코드만)."""
        web_url = str(getattr(_settings(request), "web_url", "") or "/app/")
        sep = "&" if "?" in web_url else "?"
        next_path = _safe_login_next(request.cookies.get(OAUTH_NEXT_COOKIE, ""))
        # 쿠키를 여기서 지우지 않는다 — 겹친 다른 로그인 시도가 방금 설정한
        # next를 지워 성공 콜백이 기기 화면으로 돌아가지 못할 수 있다.
        return RedirectResponse(
            f"{web_url}{sep}auth_error={reason}{next_path}", status_code=302
        )

    @app.get("/api/v1/auth/oidc/login")
    def auth_oidc_login(request: Request) -> Any:
        cfg = oidc_svc.oidc_config()
        if cfg is None:
            return ctx.err(501, "not_configured", "OIDC 로그인이 설정되지 않았습니다", request)
        try:
            disco = oidc_svc.discover(cfg)
        except Exception as e:
            logger.warning("oidc discovery failed: %s", str(e)[:200])
            return ctx.err(
                502, "oidc_discovery_failed", "OIDC 제공자 설정을 불러오지 못했습니다", request
            )
        state = secrets.token_urlsafe(16)
        verifier, challenge = oidc_svc.new_pkce()
        redirect = _oidc_redirect(request, cfg)
        url = oidc_svc.build_authorization_url(cfg, disco, redirect, state, challenge)
        resp = RedirectResponse(url, status_code=302)
        secure = ctx._cookie_secure(request)
        resp.set_cookie(
            OAUTH_STATE_COOKIE,
            state,
            max_age=600,
            httponly=True,
            samesite="lax",
            secure=secure,
            path="/",
        )
        resp.set_cookie(
            oidc_svc.PKCE_COOKIE,
            verifier,
            max_age=600,
            httponly=True,
            samesite="lax",
            secure=secure,
            path="/",
        )
        next_path = _safe_login_next(request.query_params.get("next", ""))
        if next_path:
            resp.set_cookie(
                OAUTH_NEXT_COOKIE,
                next_path,
                max_age=600,
                httponly=True,
                samesite="lax",
                secure=secure,
                path="/",
            )
        else:
            # 이전 로그인 시도가 남긴 복귀 경로가 엉뚱한 화면으로 보내지 않게 지운다.
            resp.delete_cookie(OAUTH_NEXT_COOKIE, path="/")
        return resp

    @app.get("/api/v1/auth/oidc/callback")
    def auth_oidc_callback(
        request: Request,
        code: str = "",
        state: str = "",
        error: str = "",
    ) -> Any:
        # 콜백 레이트리밋 — IdP 왕복·code 교환·JIT 생성을 무제한 유도할
        # 수 없도록 IP당 분당 10회로 제한한다.
        ip = request.client.host if request.client else "-"
        if ctx._rate_hit("oidc_callback", f"ip:{ip}", 60.0, 10):
            return ctx.err(429, "too_many_attempts", "요청이 너무 많습니다", request)
        if error:
            return _back(request, "oidc_denied")
        expected = request.cookies.get(OAUTH_STATE_COOKIE, "")
        if not state or not expected or not hmac.compare_digest(state, expected):
            logger.warning("oidc oauth state mismatch")
            return _back(request, "bad_state")
        cfg = oidc_svc.oidc_config()
        if cfg is None:
            return ctx.err(501, "not_configured", "OIDC 로그인이 설정되지 않았습니다", request)
        verifier = request.cookies.get(oidc_svc.PKCE_COOKIE, "")
        if not verifier:
            logger.warning("oidc oauth missing pkce verifier")
            return ctx.err(400, "bad_state", "PKCE 검증 값이 없습니다", request)
        redirect = _oidc_redirect(request, cfg)
        try:
            disco = oidc_svc.discover(cfg)
            key_set = oidc_svc.jwks(cfg, disco)
            id_token = oidc_svc.exchange_code(cfg, disco, redirect, code, verifier)
            claims = oidc_svc.validate_id_token(cfg, id_token, key_set)
        except Exception as e:
            logger.warning("oidc oauth exchange/validation failed: %s", str(e)[:200])
            ctx._audit(request, "auth_oidc_failed", actor_type="system", actor_id="-")
            return _back(request, "oidc_exchange_failed")

        sub = str(claims.get("sub") or "").strip()
        email = str(claims.get("email") or "").strip().lower()
        name = str(
            claims.get("name")
            or claims.get("preferred_username")
            or " ".join(
                p
                for p in (
                    str(claims.get("given_name") or "").strip(),
                    str(claims.get("family_name") or "").strip(),
                )
                if p
            )
            or email
            or ""
        ).strip()[:80]

        store = _store(request)
        issuer = cfg.issuer
        user = store.get_user_by_oidc(issuer, sub)
        if user is None:
            # 신원 미등록 — JIT 프로비저닝.
            # email_verified가 True로 명시되지 않으면 거부한다 — 미인증
            # 이메일로 계정이 생성되는 것을 막는다(IdP가 email을 안 주는
            # 경우는 email=''로 생성하고 이후 조직 배정을 관리자가 한다).
            if email:
                if not _EMAIL_RE.match(email):
                    return _back(request, "oidc_no_email")
                if claims.get("email_verified") is not True:
                    logger.warning("oidc login rejected: unverified email")
                    return _back(request, "oidc_unverified_email")
                if not email_allowed(email):
                    logger.warning("oidc login denied (not allowed): %s", email)
                    return _back(request, "email_not_allowed")
            elif _allowlist_denied(""):
                logger.warning("oidc login denied: allowlist configured but no email")
                return _back(request, "email_not_allowed")
            user = store.upsert_oidc_user(issuer, sub, display_name=name, email=email)
            # 멤버십이 하나도 없으면 개인 조직을 만들어 operator로 둔다 —
            # 07_DB §3 memberships가 유일한 조직 진입 경로다.
            if not store.list_user_memberships(str(user["id"])):
                org_name = name or email or "Personal"
                org = store.create_personal_org_if_absent(
                    str(user["id"]), org_name, role="operator"
                )
                if org is not None:
                    ctx._audit(
                        request,
                        "org_personal_created",
                        organization_id=str(org["id"]),
                        actor_type="user",
                        actor_id=str(user["id"]),
                        details={"via": "oidc_jit"},
                    )
            ctx._audit(
                request,
                "auth_signup_oidc",
                actor_type="user",
                actor_id=str(user["id"]),
                details={"method": "oidc"},
            )
            logger.info("auth signup via oidc: user=%s", user["id"])
        else:
            # 기존 신원의 재로그인도 허용 목록은 적용한다 — 목록 변경 뒤에도
            # 차단된 도메인의 기존 연결 계정이 로그인되는 것을 막는다.
            # 미검증 이메일 클레임은 신뢰하지 않는다(신규 가입과 동일 기준).
            check_email, store_email = _login_email(claims, str(user.get("email") or ""))
            if _allowlist_denied(check_email):
                logger.warning("oidc login denied: allowlist configured but no email")
                return _back(request, "email_not_allowed")
            if check_email and not email_allowed(check_email):
                logger.warning("oidc login denied (not allowed): %s", check_email)
                return _back(request, "email_not_allowed")
            # IdP 측 표시 정보 갱신(이름/이메일) — 신원은 그대로.
            if name != user.get("display_name") or store_email != user.get("email"):
                store.upsert_oidc_user(issuer, sub, display_name=name, email=store_email)

        uid = str(user["id"])
        ctx._audit(
            request,
            "auth_login_oidc",
            actor_type="user",
            actor_id=uid,
            details={"method": "oidc"},
        )
        logger.info("auth login via oidc: user=%s", uid)
        web_url = str(getattr(_settings(request), "web_url", "") or "/app/")
        next_path = _safe_login_next(request.cookies.get(OAUTH_NEXT_COOKIE, ""))
        target = web_url.rstrip("/") + "/" + next_path if next_path else web_url
        resp = RedirectResponse(target)
        ctx._set_session(resp, request, uid)
        resp.delete_cookie(OAUTH_STATE_COOKIE, path="/")
        resp.delete_cookie(oidc_svc.PKCE_COOKIE, path="/")
        resp.delete_cookie(OAUTH_NEXT_COOKIE, path="/")
        return resp

    @app.post("/api/v1/auth/logout")
    def auth_logout(request: Request) -> Any:
        """로그아웃 — 세션 폐기 + 쿠키 삭제."""
        token = request.cookies.get(SESSION_COOKIE, "")
        if token:
            store = _store(request)
            # 감사 actor는 폐기 전에 해석해야 한다 — revoke 후에는 세션이
            # 무효라 _session_user가 None을 반환한다.
            user = ctx._session_user(request)
            store.revoke_session(hash_token(token))
            ctx._audit(
                request,
                "auth_logout",
                actor_type="user",
                actor_id=str((user or {}).get("id") or ""),
            )
        resp = RedirectResponse("/", status_code=302)
        ctx._clear_session_cookie(resp, request)
        return resp

    @app.get("/api/v1/me")
    def me(request: Request) -> Any:
        """현재 웹 사용자·조직·역할·허용 범위 — 06_API §2.

        세션 사용자만 허용한다 — 커넥터 Bearer·env API 키는 /me의
        대상이 아니다(사용자 컨텍스트가 없다)."""
        user = ctx._session_user(request)
        if user is None:
            return ctx.err(401, "unauthorized", "session required", request)
        store = _store(request)
        uid = str(user["id"])
        memberships = store.list_user_memberships(uid)
        orgs = []
        current_org = ""
        for m in memberships:
            org = store.get_organization(str(m["organization_id"]))
            if org is None or org.get("status") != "active":
                continue
            oid = str(org["id"])
            if oid == str(user.get("current_org_id") or ""):
                current_org = oid
            orgs.append(
                {
                    "id": oid,
                    "name": org["name"],
                    "role": m["role"],
                    "status": org["status"],
                }
            )
        if not current_org and orgs:
            current_org = str(orgs[0]["id"])
        return {
            "user": {
                "id": uid,
                "display_name": user.get("display_name") or "",
                "email": user.get("email") or "",
                "role": (user.get("role") or "member"),
            },
            "current_org_id": current_org,
            "organizations": orgs,
        }

    @app.post("/api/v1/me/current-org")
    async def me_set_current_org(request: Request) -> Any:
        """세션의 현재 조직 전환 — 본인의 active 멤버십 조직으로만.

        조직 컨텍스트는 auth_sessions.current_org_id에 귀속된다 — 복수 조직
        멤버가 데이터를 볼 조직을 바꾸는 유일한 경로. 멤버가 아니거나 조직이
        비활성이면 403(존재 여부를 구분해 노출하지 않는다)."""
        user = ctx._session_user(request)
        if user is None:
            return ctx.err(401, "unauthorized", "session required", request)
        body = await request.body()
        try:
            payload = json.loads(body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = None
        if not isinstance(payload, dict):
            return ctx.err(
                422, "validation_failed", "request body must be a JSON object", request
            )
        org_id = str(payload.get("org_id") or "")
        if not org_id:
            return ctx.err(422, "validation_failed", "org_id is required", request)
        store = _store(request)
        uid = str(user["id"])
        membership = store.get_membership(org_id, uid)
        org = store.get_organization(org_id)
        if (
            membership is None
            or membership.get("status") != "active"
            or org is None
            or org.get("status") != "active"
        ):
            # 유효 세션의 조직 탐색 시도가 흔적 없이 남지 않게 한다 —
            # org_id 자체는 비밀이 아니라 감사에 남겨도 된다.
            ctx._audit(
                request,
                "org_switch_denied",
                organization_id=org_id,
                actor_type="user",
                actor_id=uid,
            )
            return ctx.err(
                403, "forbidden", "not an active member of this organization", request
            )
        token = request.cookies.get(SESSION_COOKIE, "")
        if not store.set_session_org(hash_token(token), org_id):
            # 방금 검증한 세션이 사라진 경합 — 다음 요청은 어차피 401이 된다.
            return ctx.err(401, "unauthorized", "session required", request)
        ctx._audit(
            request,
            "org_switch",
            organization_id=org_id,
            actor_type="user",
            actor_id=uid,
        )
        return {"current_org_id": org_id}

    @app.get("/api/v1/org/members")
    def org_members(request: Request) -> Any:
        """현재 조직의 active 멤버 목록 — 관제센터 사용자 필터의 동적 옵션.

        viewer도 조회 가능 — 필터 UI는 데이터 접근이 아니라 표시 선택이다.
        반환은 표시에 필요한 최소 필드만."""
        from ..deps import require_org

        store = _store(request)
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        return {"items": store.list_org_members(scope.org_id)}
