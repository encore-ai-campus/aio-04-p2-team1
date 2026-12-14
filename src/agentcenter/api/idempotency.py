"""Idempotency-Key 가드 — 06_API §1.2 멱등성 계약.

상태 변경 POST 라우터가 핸들러 실행 전에 begin()을 호출한다:

- 헤더 누락/공백 → 422 idempotency_key_required
- (principal_id, route, key_hash) 기존 레코드 + body_hash 일치 → 저장된
  응답을 replay_response로 재생(핸들러 재실행 없음)
- body_hash 불일치 → 409 idempotency_conflict
- 레코드 없음 → 핸들러 실행 후 store_response()로 결과를 기록

route 규약: f"{request.method} {request.url.path}" — 라우터가 넘긴다.
body: 라우터가 `await request.body()` 원문 bytes를 넘긴다.

응답 원문 저장 주의: redacted_response에는 호출부가 보장한 비밀 없는
페이로드 JSON만 넣는다. enroll(자격증명 발급) 라우트는 이 가드를 쓰지
않는다(06 §1.2 예외).
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import TYPE_CHECKING, Any

from fastapi import Request
from fastapi.responses import JSONResponse

from ..security import hash_token

if TYPE_CHECKING:
    from ..store.db import Store

logger = logging.getLogger("agentcenter.api")


class IdempotencyGuard:
    """한 요청의 멱등성 검사 결과.

    begin()이 IdempotencyGuard를 반환하면 replay_response가 None —
    핸들러를 실행하고 store_response()로 결과를 기록한다.
    replay_response가 채워져 있으면 그 JSONResponse를 그대로 반환한다
    (핸들러를 실행하지 않는다)."""

    __slots__ = (
        "principal_id",
        "route",
        "key_hash",
        "body_hash",
        "replay_response",
        "_store",
    )

    def __init__(
        self,
        store: Store,
        *,
        principal_id: str,
        route: str,
        key_hash: str,
        body_hash: str,
    ) -> None:
        self._store = store
        self.principal_id = principal_id
        self.route = route
        self.key_hash = key_hash
        self.body_hash = body_hash
        self.replay_response: JSONResponse | None = None

    @classmethod
    def begin(
        cls,
        request: Request,
        store: Store,
        *,
        principal_id: str,
        route: str,
        body: bytes,
    ) -> IdempotencyGuard | JSONResponse:
        """멱등성 검사 — 통과 시 guard, 실패 시 에러 JSONResponse.

        반환값이 JSONResponse면 라우터는 그걸 그대로 반환해야 한다."""
        key = (request.headers.get("idempotency-key") or "").strip()
        if not key:
            return _err(
                request,
                422,
                "idempotency_key_required",
                "Idempotency-Key header is required for this endpoint",
            )
        key_hash = hash_token(key)
        body_hash = store.hash_request_body(body.decode("utf-8", errors="replace"))
        # 원자 선점 — 동시 동일 요청은 여기서 하나만 claimed가 되고 나머지는
        # existing(pending)을 받아 처리 중 응답을 받는다. 만료·stale pending
        # 행은 claim 내부에서 정리돼 키 재사용이 복구된다.
        claim = store.idempotency_claim(principal_id, route, key_hash, body_hash)
        if claim["state"] == "existing":
            existing = claim["row"]
            if str(existing.get("body_hash") or "") != body_hash:
                return _err(
                    request,
                    409,
                    "idempotency_conflict",
                    "Idempotency-Key was already used with a different request body",
                )
            # response_status가 없으면 선점만 된 pending 행 — 첫 요청이 아직
            # 핸들러를 실행 중이다. 재생할 응답이 없으므로 재시도 가능한
            # 충돌로 응답한다(중복 실행 방지).
            if existing.get("response_status") is None:
                return _err(
                    request,
                    409,
                    "idempotency_in_progress",
                    "A request with this Idempotency-Key is still being processed",
                )
            guard = cls(
                store,
                principal_id=principal_id,
                route=route,
                key_hash=key_hash,
                body_hash=body_hash,
            )
            # 저장된 응답 재생 — redacted_response는 핸들러가 기록한
            # JSON 문자열, response_status가 원래 상태 코드.
            try:
                payload = json.loads(existing.get("redacted_response") or "null")
            except (TypeError, ValueError):
                payload = None
            try:
                status = int(existing.get("response_status") or 200)
            except (TypeError, ValueError):
                status = 200
            guard.replay_response = JSONResponse(status_code=status, content=payload)
            return guard
        guard = cls(
            store,
            principal_id=principal_id,
            route=route,
            key_hash=key_hash,
            body_hash=body_hash,
        )
        # 이 guard만이 pending claim을 잡았다 — 요청 단위 레지스트리에
        # 등록해 api/app.py의 멱등 미들웨어가 핸들러 종료 시(오류 반환·
        # 예외 포함) 미완료 claim을 자동 해제하게 한다. replay guard는
        # 등록하지 않는다 — 자기가 claim한 행이 없으므로 해제 대상이 아니다.
        _request_guards(request).append(guard)
        return guard

    def release(self) -> None:
        """선점만 된 pending 행을 해제한다.

        핸들러가 store_response() 없이 오류로 종료할 때 호출 — 고아
        pending 행이 같은 키의 재시도를 stale 기간(600s) 동안 409
        in_progress로 막는 것을 방지한다. 완료된 행은 지우지 않는다."""
        self._store.idempotency_release(
            self.principal_id, self.route, self.key_hash
        )

    def error(
        self,
        request: Request,
        ctx: Any,
        status: int,
        code: str,
        message: str,
    ) -> JSONResponse:
        """claim 이후 오류 응답 — pending 행을 해제하고 ctx.err와 동일한
        오류 봉투를 반환한다(동일 키 재시도가 재실행 가능)."""
        self.release()
        return ctx.err(status, code, message, request)

    def store_response(
        self,
        *,
        status: int,
        payload: Any,
        resource_id: str = "",
        ttl_hours: int = 24,
    ) -> None:
        """핸들러 결과를 멱등 레코드로 기록 — 이후 동일 요청은 재생된다.

        payload는 JSON 직렬화 가능하고 비밀을 포함하지 않아야 한다
        (enroll 등 자격증명 응답 라우트는 이 가드를 사용하지 않는다)."""
        redacted = json.dumps(payload, ensure_ascii=False)
        self._store.idempotency_store(
            self.principal_id,
            self.route,
            self.key_hash,
            self.body_hash,
            resource_id=resource_id,
            response_status=status,
            redacted_response=redacted,
            ttl_hours=ttl_hours,
        )
        # begin()의 원자 선점이 만든 pending 행을 완성한다 — 동시 동일 요청은
        # 선점에서 하나만 통과하므로 여기서는 UPDATE로 응답이 채워진다.
        # store 내부에서 UNIQUE 충돌은 OR IGNORE로 흡수된다.


def _request_guards(request: Request) -> list[IdempotencyGuard]:
    """이 요청에서 claim된 guard 목록 — request.state에 보관한다.

    contextvar 대신 request.state를 쓰는 이유: @app.middleware("http")
    (BaseHTTPMiddleware)는 엔드포인트를 별도 태스크에서 실행해 contextvar
    변경이 미들웨어로 역전파되지 않지만, scope["state"]는 공유된다
    (request_id 주입과 같은 경로). 미들웨어가 없는 bare 앱(단위 테스트)에서는
    목록만 만들어지고 해제되지 않는다 — 기존 수동 release() 경로와 동일."""
    guards = getattr(request.state, "idempotency_guards", None)
    if guards is None:
        guards = []
        request.state.idempotency_guards = guards
    return guards


def release_pending_claims(request: Request) -> None:
    """요청 처리 종료 시 미완료 claim 일괄 해제 — 멱등 가드 미들웨어용.

    store_response()로 완료된 행은 idempotency_release의
    `response_status IS NULL` 조건 때문에 no-op이고, replay guard는
    애초에 등록되지 않으므로 전원 호출해도 안전하다. 해제 실패는
    로그만 남기고 삼킨다 — 응답 반환을 깨지 않기 위함."""
    for guard in getattr(request.state, "idempotency_guards", None) or []:
        try:
            guard.release()
        except Exception:
            logger.warning("idempotency claim release failed", exc_info=True)


def _err(request: Request, status: int, code: str, message: str) -> JSONResponse:
    """appctx.err와 동일한 {error:{code,message,request_id,details}} 봉투.

    begin()은 ctx를 받지 않으므로 봉투를 여기서 만든다 — request_id는
    access_log_middleware가 심은 request.state.request_id를 재사용한다."""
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
                "details": {},
            }
        },
    )
