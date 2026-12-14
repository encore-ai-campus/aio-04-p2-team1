"""create_app의 요청 컨텍스트(ctx) 빌더 — app.py에서 분리.

build_app_context()가 반환하는 SimpleNamespace가 routers/*의
register(app, ctx)가 바인딩하는 ctx.* 속성의 원천이다. 모든 헬퍼는
(store, settings)에 클로저로 묶이며 create_app 호출마다 새로 만들어진다 —
인메모리 레이트리밋 상태가 인스턴스별로 격리된다.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from types import SimpleNamespace
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from ..config import Settings
from ..security import SESSION_TTL_DAYS, hash_token
from ..store.db import Store

logger = logging.getLogger("agentcenter.api")


def build_app_context(store: Store, settings: Settings) -> SimpleNamespace:
    def err(
        status: int,
        code: str,
        message: str,
        request: Request,
        details: dict[str, Any] | None = None,
    ) -> JSONResponse:
        """오류 응답 — 06_API §1.1 계약 {error:{code,message,request_id,details}}.

        request_id는 access_log_middleware가 심은 값을 재사용 — 별도 uuid를
        만들면 접근 로그의 rid와 응답의 request_id가 어긋난다."""
        rid = (
            getattr(request.state, "request_id", "")
            or request.headers.get("x-request-id", "")
            or uuid.uuid4().hex[:12]
        )
        return JSONResponse(
            status_code=status,
            content={
                "error": {
                    "code": code,
                    "message": message,
                    "request_id": rid,
                    "details": details or {},
                }
            },
        )

    def _session_user(request: Request) -> dict[str, Any] | None:
        """세션 쿠키 → 유효 사용자. 만료/무효 시 None."""
        from ..security import SESSION_COOKIE, email_allowed

        token = request.cookies.get(SESSION_COOKIE, "")
        if not token:
            return None
        user = store.get_session_user(hash_token(token), idle_days=_session_idle_days())
        return user if user and email_allowed(user.get("email") or "") else None

    def _connector_credential(request: Request) -> dict[str, Any] | None:
        """커넥터 Bearer 자격증명 → 유효 connector 행.

        06_API §1: 커넥터는 개별 connector에 결합한 Bearer 자격증명을 쓰고
        machine·organization은 서버가 결정한다(본문 주장을 신뢰하지 않음).
        자격증명 원문은 저장하지 않고 SHA-256 해시로 조회한다 —
        connectors.credential_hash UNIQUE 인덱스 사용.
        request.state.connector_auth에 캐시해 요청당 1회 조회."""
        cached = getattr(request.state, "connector_auth", "__unset__")
        if cached != "__unset__":
            return cached  # type: ignore[return-value]
        result = None
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
            if token:
                result = store.get_connector_by_credential(hash_token(token))
        request.state.connector_auth = result
        return result

    def _machine_or_scoped(request: Request, required_scope: str) -> bool:
        """머신 자격 증명 판정 — env API 키/로컬 오픈(authorized) 또는
        유효 커넥터 Bearer credential.

        세션 쿠키만으로는 거부된다 — 커넥터 전용 엔드포인트(/connectors/
        enroll, /heartbeats, /events 등)의 진입 게이트로 사용한다."""
        from ..security import authorized

        if authorized(request):
            return True
        return _connector_credential(request) is not None

    def _request_org_id(request: Request) -> str:
        """요청의 조직 컨텍스트 — 세션 사용자의 current_org_id를 멤버십으로
        재검증하고, stale이면 첫 번째 멤버십 조직으로 복귀한다.
        멤버십이 하나도 없으면 '' — 어떤 조직 데이터도 보이지 않는다."""
        user = _session_user(request)
        if user is not None:
            uid = str(user["id"])
            oid = str(user.get("current_org_id") or "")
            if oid:
                m = store.get_membership(oid, uid)
                if m is not None and m.get("status") == "active":
                    return oid
            memberships = store.list_user_memberships(uid)
            return str(memberships[0]["organization_id"]) if memberships else ""
        conn = _connector_credential(request)
        if conn is not None:
            # 커넥터의 조직은 credential에 결합된 서버 측 값 — 본문 주장 불신
            return str(conn.get("organization_id") or "")
        # env API 키 — 소유자가 없으므로 첫 활성 조직에 귀속(단일 테넌트 호환).
        # '' 컨텍스트는 비인증 경로 전용으로 남긴다.
        from ..security import api_key, authorized

        if api_key() and authorized(request):
            for o in store.list_organizations():
                if str(o.get("status") or "active") == "active":
                    return str(o["id"])
            return "__no_org__"
        return ""

    def _cookie_secure(request: Request) -> bool:
        """세션 쿠키 Secure 판정.

        request.url.scheme만 보면 리버스 프록시 뒤에서 http로 보여
        Secure가 꺼진다. x-forwarded-proto/직접 scheme이 https일 때만
        Secure를 켠다 — plain http에 Secure를 붙이면 브라우저가
        쿠키를 저장하지 않아 로그인이 깨진다."""
        if request.url.scheme == "https":
            return True
        proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
        return proto == "https"

    def _session_idle_days() -> int:
        try:
            return max(0, int(getattr(settings, "session_idle_days", 7)))
        except (TypeError, ValueError):
            return 7

    def _session_ttl_days() -> int:
        try:
            return max(1, int(getattr(settings, "session_ttl_days", SESSION_TTL_DAYS)))
        except (TypeError, ValueError):
            return SESSION_TTL_DAYS

    def _max_sessions() -> int:
        try:
            return int(getattr(settings, "max_sessions", 10))
        except (TypeError, ValueError):
            return 10

    # ---- 인메모리 레이트리밋 (OIDC 콜백 등 인증 경로 brute-force 방지) ----
    _rl_lock = threading.Lock()
    _rl_hits: dict[tuple[str, str], list[float]] = {}

    _RL_MAX_KEYS = 1000
    # 관측한 최대 윈도우 — 키마다 window_s가 다르므로 만료 판정은
    # 가장 긴 윈도우 기준으로만 한다(짧은 윈도우 요청이 유효 기록을 지우지 못하게).
    _rl_max_window = 0.0

    def _rate_hit(scope: str, key: str, window_s: float, max_hits: int) -> bool:
        """슬라이딩 윈도우 레이트리밋 — True면 한도 초과.

        _rl_hits는 LRU 순서(dict 삽입 순서=최근 사용)를 유지한다 — 매 hit마다
        pop 후 재삽입해 최신으로 보내고, 상한 초과 시 가장 오래된 키부터
        제거한다. 고유 key를 계속 찍는 공격자도 메모리가 상한을 넘지 못한다
        (이전 정리 조건은 1시간 idle 엔트리만 지워 fresh-key 공격에 무력했다)."""
        nonlocal _rl_max_window
        now = time.monotonic()
        k = (scope, key)
        with _rl_lock:
            _rl_max_window = max(_rl_max_window, window_s)
            hits = [t for t in _rl_hits.pop(k, []) if now - t < window_s]
            if len(hits) >= max_hits:
                _rl_hits[k] = hits
                return True
            hits.append(now)
            _rl_hits[k] = hits
            if len(_rl_hits) > _RL_MAX_KEYS:
                # 1) 관측 최대 윈도우 기준으로 만료된 키부터 제거 — 유효 기록은 지킨다.
                for kk in [
                    kk
                    for kk, v in _rl_hits.items()
                    if not v or now - v[-1] >= _rl_max_window
                ]:
                    _rl_hits.pop(kk, None)
                # 2) 그래도 넘치면 LRU(삽입 순서 앞쪽) 제거.
                # shortcut: 유효 키가 1000개를 넘어 공격받으면 가장 오래된 유효 키도
                # eviction될 수 있다 — 완전한 공정성은 per-key 상태가 필요해 보류.
                while len(_rl_hits) > _RL_MAX_KEYS:
                    _rl_hits.pop(next(iter(_rl_hits)), None)
            return False

    def _set_session(response: Any, request: Request, user_id: str) -> None:
        """세션 쿠키 발급 — HttpOnly·SameSite=Lax·(https 시)Secure."""
        from ..security import SESSION_COOKIE, new_session_token

        token = new_session_token()
        # 세션 조직 컨텍스트 — 기본값은 첫 번째 멤버십 조직
        org_id = ""
        memberships = store.list_user_memberships(user_id)
        if memberships:
            org_id = str(memberships[0]["organization_id"])
        store.create_session(user_id, hash_token(token), _session_ttl_days(), org_id=org_id)
        evicted = store.enforce_session_limit(user_id, _max_sessions())
        if evicted:
            logger.info("session limit evicted=%d user=%s", evicted, user_id)
        response.set_cookie(
            SESSION_COOKIE,
            token,
            max_age=_session_ttl_days() * 86400,
            httponly=True,
            samesite="lax",
            secure=_cookie_secure(request),
            path="/",
        )

    def _clear_session_cookie(response: Any, request: Request) -> None:
        from ..security import SESSION_COOKIE

        response.delete_cookie(SESSION_COOKIE, path="/")

    def _audit(
        request: Request,
        action: str,
        *,
        organization_id: str = "",
        actor_type: str = "",
        actor_id: str = "",
        decision: str = "",
        reason: str = "",
        details: dict[str, Any] | None = None,
        operation_id: str | None = None,
    ) -> None:
        """감사 로그 기록 — 실패해도 요청 처리를 막지 않는다.
        details는 services.audit.sanitize_details를 거쳐 비밀 키 값을
        마스킹한다 — 호출부가 실수로 토큰을 넘겨도 원문이 남지 않는다."""
        try:
            from ..services.audit import sanitize_details

            store.audit(
                organization_id,
                actor_type,
                actor_id,
                action,
                sanitize_details(details),
                decision=decision,
                reason=reason,
                operation_id=operation_id,
                request_id=str(getattr(request.state, "request_id", "") or ""),
            )
        except Exception:
            logger.debug("audit log write failed action=%s", action, exc_info=True)

    return SimpleNamespace(
        err=err,
        _session_user=_session_user,
        _connector_credential=_connector_credential,
        _machine_or_scoped=_machine_or_scoped,
        _request_org_id=_request_org_id,
        _cookie_secure=_cookie_secure,
        _session_idle_days=_session_idle_days,
        _session_ttl_days=_session_ttl_days,
        _max_sessions=_max_sessions,
        _rate_hit=_rate_hit,
        _set_session=_set_session,
        _clear_session_cookie=_clear_session_cookie,
        _audit=_audit,
    )
