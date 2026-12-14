"""agentcenter API — FastAPI 앱 조합 루트.

구조 (jobMate api/app.py 패턴 이식):
- create_app: 설정/Store 조립, lifespan, 미들웨어, 예외 핸들러, 라우터 등록만
  담당하는 composition root.
- appctx.build_app_context: 라우터에 주입되는 ctx 헬퍼(인증 게이트,
  세션, 레이트리밋, 감사) 생성.
- routers/*: register(app, ctx)로 엔드포인트 정의. core.py가
  헬스/헬스 상세를, auth.py가 OIDC 로그인·세션을 담당한다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse

from ..config import Settings, configure_logging, database_dsn, get_settings
from ..store.db import Store
from .appctx import build_app_context
from .csrf import csrf_candidate
from .csrf import origin_allowed as csrf_origin_allowed
from .idempotency import release_pending_claims

logger = logging.getLogger("agentcenter.api")

# ---- 요청 본문 크기 상한 (전역) ----
# 인증 예외 경로(/api/v1/auth/* 등)에도 적용되는 전역 상한.
# 06_API §6: 본문·목록·batch·페이지 크기 상한은 필수 설정 — 초기값 1MiB.
_BODY_LIMIT_BYTES = 1024 * 1024


class _BodyTooLarge(Exception):
    """chunked 본문이 상한을 넘는 순간 receive에서 발생시키는 내부 신호."""


class _RequestBodyLimitMiddleware:
    """ASGI 본문 크기 제한 — Content-Length 선검사 + 스트림 계수.

    Content-Length가 상한을 넘으면 라우팅 전에 413. chunked(길이 미상)는
    receive를 감싸 누적 바이트가 상한을 넘는 순간 _BodyTooLarge를 던진다 —
    엔드포인트가 request.body()/stream()을 읽는 시점에 예외가 전파돼
    잘린 본문이 파싱되는 것을 막는다. 응답이 이미 시작된 뒤라면 재던진다
    (413을 보낼 수 없으므로 상위 ServerError가 500으로 마감)."""

    def __init__(self, app: Any, max_bytes: int = _BODY_LIMIT_BYTES) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "")
        # Content-Length는 모든 헤더를 검사한다 — 중복 헤더가 있을 때
        # 첫 번째만 보면 우회(smolging)가 가능하다. 값이 서로 다르면
        # 프록시/서버 간 해석 불일치 공격 신호이므로 함께 거부한다.
        cl_values: list[int] = []
        for k, v in scope.get("headers") or []:
            if k.lower() != b"content-length":
                continue
            try:
                cl_values.append(int(v))
            except ValueError:
                continue  # 잘못된 Content-Length는 서버가 처리 — 여기선 통과
        if cl_values and (len(set(cl_values)) > 1 or max(cl_values) > self.max_bytes):
            await self._reject(scope, send)
            return
        received = 0

        async def limited_receive() -> Any:
            nonlocal received
            message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body") or b"")
                if received > self.max_bytes:
                    raise _BodyTooLarge()
            return message

        response_started = False

        async def tracked_send(message: Any) -> None:
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except _BodyTooLarge:
            if response_started:
                raise
            logger.warning("request body too large path=%s", path)
            await self._reject(scope, send)

    async def _reject(self, scope: Any, send: Any) -> None:
        """413 — err()와 동일한 {error:{code,message,request_id,details}} 봉투."""
        state = scope.get("state")
        if isinstance(state, dict):
            rid = str(state.get("request_id") or "")
        else:
            rid = str(getattr(state, "request_id", "") or "")
        body = json.dumps(
            {
                "error": {
                    "code": "payload_too_large",
                    "message": "request body too large",
                    "request_id": rid,
                    "details": {},
                }
            },
            ensure_ascii=False,
        ).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                # security_middleware를 거치지 않는 응답이므로 동일한
                # 최소 보안 헤더를 여기서 직접 단다.
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


async def _usage_hud_poll_loop(store: Store, settings: Settings) -> None:
    """spec 011 백그라운드 루프 — 서비스 상태피드 300s 폴링 +
    LiteLLM 가격표 지연 갱신(ensure_price_table이 24h 스로틀을 내부 처리) +
    프로바이더 로고 갱신(logos.refresh_logos가 1h 스로틀을 내부 처리).

    첫 사이클은 한 주기 뒤에 시작한다 — 기동 시 외부 fetch가 요청 경로를
    지연시키지 않게 하고, 테스트 lifespan에서도 즉시 네트워크를 타지 않는다.
    """
    from ..services.usage_hud import logos as hud_logos
    from ..services.usage_hud import pricing as hud_pricing
    from ..services.usage_hud import statusfeeds as hud_feeds

    icons_dir = hud_logos.icons_dir(settings)
    while True:
        await asyncio.sleep(hud_feeds.POLL_INTERVAL_SECONDS)
        try:
            await asyncio.to_thread(hud_feeds.poll_all, store)
        except Exception:
            logger.warning("usage hud status feed poll failed", exc_info=True)
        try:
            await asyncio.to_thread(hud_pricing.ensure_price_table, store)
        except Exception:
            logger.warning("usage hud price table refresh failed", exc_info=True)
        try:
            await asyncio.to_thread(hud_logos.refresh_logos, icons_dir)
        except Exception:
            logger.warning("usage hud logo refresh failed", exc_info=True)


def create_app(
    settings: Settings | None = None,
    store: Store | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings)
    from ..security import allowed_emails, api_key

    if not api_key() and not allowed_emails():
        logger.warning(
            "machine api key not configured (local dev mode): only loopback clients "
            "and OIDC web sessions are authorized — "
            "set AGENTCENTER_API_KEY or AGENTCENTER_ALLOWED_EMAILS before exposing "
            "this instance"
        )
    if os.environ.get("VERCEL") and settings.mode != "release":
        logger.warning(
            "VERCEL env is set but AGENTCENTER_MODE is not 'release' — "
            "production hardening (secret enforcement, fail-closed host checks, "
            "docs disabled) requires AGENTCENTER_MODE=release"
        )
    runtime_retention_days = int(settings.conversation_retention_days)
    if store is None:
        try:
            store = Store(
                database_dsn(settings), runtime_message_retention_days=runtime_retention_days
            )
        except Exception:
            logger.exception(
                "database connect failed db=%s",
                "postgres" if settings.database_url else settings.db_path,
            )
            raise
    # 외부 주입 store도 이 앱의 retention 설정으로 실행 메시지를 보관한다.
    store.runtime_message_retention_days = runtime_retention_days
    # 라우터에 주입할 요청 컨텍스트 — 인스턴스별 상태(레이트리밋)는
    # 여기서 생성돼 create_app 호출마다 격리된다.
    ctx = build_app_context(store=store, settings=settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        logger.info(
            "agentcenter api starting mode=%s db=%s",
            settings.mode,
            "postgres"
            if database_dsn(settings).startswith(("postgres://", "postgresql://"))
            else "sqlite",
        )
        app.state.store = store
        app.state.settings = settings
        app.state.started_at = time.time()
        # spec 011 — 상태피드 폴링(300s)·가격표 지연 갱신 백그라운드 루프.
        # 첫 폴링은 한 주기 뒤에 시작해 기동 경로를 막지 않는다.
        hud_poll = asyncio.create_task(_usage_hud_poll_loop(store, settings))
        try:
            yield
        finally:
            hud_poll.cancel()
            store.close()

    # spec: 프로덕션(release)에서는 API 스키마·Swagger UI를 비활성화해
    # 내부 엔드포인트 구조가 외부에 노출되지 않게 한다.
    _prod_docs_off = settings.mode == "release"
    app = FastAPI(
        title="agentcenter API",
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None if _prod_docs_off else "/docs",
        redoc_url=None if _prod_docs_off else "/redoc",
        openapi_url=None if _prod_docs_off else "/openapi.json",
    )

    @app.middleware("http")
    async def security_middleware(request: Request, call_next: Any) -> Any:
        from ..security import authorized

        path = request.url.path
        # API 키/세션/커넥터 인증: /api/* 전체. health 체크와 계정 인증
        # 엔드포인트, 커넥터 등록(자체 토큰 인증)은 제외.
        # /api/v1/health만 공개 — /health/detail 류는 내부 정보가
        # 포함되므로 인증이 필요하다(세션/API 키/커넥터).
        if (
            path.startswith("/api/")
            and path != "/api/v1/health"
            and not path.startswith(
                (
                    "/api/v1/auth/",
                    # 커넥터 등록 — 일회용 등록 토큰이 곧 인증 수단
                    "/api/v1/connectors/enroll",
                    # 디바이스 코드 등록 — 코드 자체가 인증 수단
                    "/api/v1/collector/device/start",
                    "/api/v1/collector/device/token",
                )
            )
        ):
            session_user = ctx._session_user(request)
            connector = ctx._connector_credential(request)
            if session_user is None and connector is None and not authorized(request):
                logger.warning("api auth failed: %s %s", request.method, path)
                return ctx.err(401, "unauthorized", "invalid or missing credentials", request)
            request.state.principal = {
                "kind": "session"
                if session_user is not None
                else ("connector" if connector is not None else "api_key"),
                "user": session_user,
                "connector": connector,
            }
        # CSRF/Origin 검증 — 세션 쿠키 인증 상태변경 요청은 Origin(없으면
        # Referer)이 요청 Host·public_base_url·AGENTCENTER_PUBLIC_HOSTS와
        # 일치해야 한다. 머신 인증(API 키/bearer)·enroll은
        # csrf.csrf_candidate가 면제한다.
        if csrf_candidate(request) and ctx._session_user(request) is not None:
            if not csrf_origin_allowed(request, settings):
                logger.warning("csrf origin rejected: %s %s", request.method, path)
                return ctx.err(
                    403,
                    "origin_not_allowed",
                    "request origin does not match this host",
                    request,
                )
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
        )
        return response

    # 요청 본문 크기 상한 — access_log 바깥·인증/레이트리밋 게이트 안쪽에 둔다:
    # 413 응답도 접근 로그에 남고, 거대 본문은 인증·파싱 전에 차단된다.
    # (user_middleware는 add 순서의 역순으로 중첩 — 이 위치가 두 @app.middleware
    # 'http' 데코레이터 사이에 해당한다.)
    app.add_middleware(_RequestBodyLimitMiddleware)
    # 정적 번들(JS/CSS)이 1MB를 넘어 느린 회선에서 체감 지연이 크다 —
    # 1KB 이상 응답을 gzip으로 압축한다(Starlette 내장, 추가 의존성 없음).
    from starlette.middleware.gzip import GZipMiddleware

    app.add_middleware(GZipMiddleware, minimum_size=1024)

    @app.middleware("http")
    async def access_log_middleware(request: Request, call_next: Any) -> Any:
        """접근 로그 — IP/메서드/경로/상태/크기/소요시간/UA/요청ID.
        쿼리스트링(secret 파라미터 포함 가능)과 요청 본문은 기록하지 않는다."""
        started = time.perf_counter()
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
        # err() 등 하위 계층이 같은 request_id를 재사용하도록 state에 심는다 —
        # 접근 로그의 rid와 에러 응답의 request_id가 항상 일치해야 한다.
        request.state.request_id = request_id
        response = await call_next(request)
        elapsed_ms = (time.perf_counter() - started) * 1000
        response.headers.setdefault("X-Request-ID", request_id)
        path = request.url.path
        client = request.client.host if request.client else "-"
        ua = (request.headers.get("user-agent") or "-")[:80]
        size = response.headers.get("content-length", "-")
        msg = (
            f"access {request.method} {path} -> {response.status_code} "
            f'{size}B {elapsed_ms:.0f}ms ip={client} ua="{ua}" rid={request_id}'
        )
        if path.startswith("/api/") and path != "/api/v1/health":
            logger.info(msg)
        else:
            logger.debug(msg)
        return response

    @app.middleware("http")
    async def idempotency_release_middleware(request: Request, call_next: Any) -> Any:
        """멱등 claim 자동 해제 — 가장 바깥 미들웨어.

        IdempotencyGuard.begin()이 claim에 성공하면 guard를
        request.state.idempotency_guards에 등록한다. 핸들러가
        store_response() 없이 종료(오류 반환·예외)하면 여기서 pending 행을
        해제해, 같은 키 재시도가 stale 기간(600s) 동안 409
        idempotency_in_progress로 막히는 것을 방지한다.
        store_response()로 완료된 행은 release()가 no-op이므로 성공
        경로에는 영향이 없다. 수동 guard.release()/guard.error() 호출은
        그대로 두되 이중 해제는 무해하다."""
        request.state.idempotency_guards = []
        try:
            return await call_next(request)
        finally:
            release_pending_claims(request)

    @app.exception_handler(Exception)
    async def _unhandled_exception(request: Request, exc: Exception) -> JSONResponse:
        """최상위 예외 → 500 JSON. 스택/내부 정보는 응답에 노출하지 않고
        logger.exception에 request_id를 포함해 접근 로그와 상관시킨다."""
        logger.exception(
            "unhandled exception rid=%s method=%s path=%s",
            getattr(request.state, "request_id", ""),
            request.method,
            request.url.path,
        )
        return ctx.err(500, "internal_error", "internal server error", request)

    from .routers import analyses as _r_analyses
    from .routers import approvals as _r_approvals
    from .routers import artifacts as _r_artifacts
    from .routers import assets as _r_assets
    from .routers import audit as _r_audit
    from .routers import auth as _r_auth
    from .routers import capabilities as _r_capabilities
    from .routers import collector_config as _r_collector_config
    from .routers import commands as _r_commands
    from .routers import conflicts as _r_conflicts
    from .routers import connectors as _r_connectors
    from .routers import core as _r_core
    from .routers import device_enroll as _r_device_enroll
    from .routers import enrollments as _r_enrollments
    from .routers import inventory as _r_inventory
    from .routers import jobs as _r_jobs
    from .routers import local_skills as _r_local_skills
    from .routers import machines as _r_machines
    from .routers import operations as _r_operations
    from .routers import projects as _r_projects
    from .routers import radar as _r_radar
    from .routers import scans as _r_scans
    from .routers import skill_actions as _r_skill_actions

    # core(헬스)는 원래 앱 내장 라우트 — 다른 라우터보다 먼저.
    _r_core.register(app, ctx)
    _r_auth.register(app, ctx)
    _r_artifacts.register(app, ctx)
    _r_projects.register(app, ctx)
    _r_radar.register(app, ctx)
    _r_machines.register(app, ctx)
    _r_enrollments.register(app, ctx)
    _r_connectors.register(app, ctx)
    _r_device_enroll.register(app, ctx)
    _r_jobs.register(app, ctx)
    # spec 002 도메인 라우터 — 현재 register()는 라우트를 추가하지 않는
    # 골격이며, 스토리 단계(US1~US5)에서 순차적으로 채운다.
    _r_assets.register(app, ctx)
    _r_capabilities.register(app, ctx)
    _r_inventory.register(app, ctx)
    _r_analyses.register(app, ctx)
    _r_scans.register(app, ctx)
    _r_operations.register(app, ctx)
    _r_conflicts.register(app, ctx)
    # spec 003 US1 — 승인 결정·감사 조회·커넥터 명령 프로토콜.
    _r_approvals.register(app, ctx)
    _r_audit.register(app, ctx)
    _r_commands.register(app, ctx)
    _r_skill_actions.register(app, ctx)
    # spec 010 US1 — 로컬 스킬 인벤토리 sync/ops 큐 + 조직 스킬 목록.
    _r_local_skills.register(app, ctx)
    # spec 009 US2 — 조직 단위 수집기 config 채널(self GET + 운영자 GET/PUT).
    _r_collector_config.register(app, ctx)
    # spec 005 — 관제·이력: 커넥터 수집(heartbeat/events) + 조회·수동 등록·SSE.
    # spec 009 US3 — 수집기 상태 보고(self/status)도 같은 커넥터 전용 채널.
    from .routers import collector_status as _r_collector_status
    from .routers import conversation_ingest as _r_conversation_ingest
    from .routers import conversation_read as _r_conversation_read
    from .routers import observability as _r_observability
    from .routers import observability_ingest as _r_observability_ingest

    _r_observability_ingest.register(app, ctx)
    _r_conversation_ingest.register(app, ctx)
    _r_conversation_read.register(app, ctx)
    _r_collector_status.register(app, ctx)
    _r_observability.register(app, ctx)
    # spec 011 — 토큰 사용량 HUD: 커넥터 ingest + 조회/prefs 엔드포인트.
    from .routers import usage_hud as _r_usage_hud

    _r_usage_hud.register(app, ctx)
    # spec 012 — 에이전트 런타임: agents/tools/sessions/runs/corpus API.
    from .routers import runtime as _r_runtime

    _r_runtime.register(app, ctx)

    # 관제센터 프론트엔드(web/dist, Vite React SPA) — 빌드 산출물이 있을
    # 때만 마운트한다. jobMate의 v2/dist 마운트와 같은 패턴.
    from pathlib import Path

    from fastapi.staticfiles import StaticFiles
    from starlette.responses import Response
    from starlette.types import Scope

    class _WebStaticFiles(StaticFiles):
        # SPA 진입점(index.html)은 항상 재검증, 해시된 assets는 파일명이
        # 내용 해시라 영구 캐시가 안전하다(immutable) — 재방문 시 재검증
        # 왕복을 없앤다. 304 재검증 응답에는 content-type이 없으므로 요청
        # 경로로 판별한다(디렉터리 인덱스는 path="."로 들어온다).
        _IMMUTABLE_PREFIX = "assets/"

        async def get_response(self, path: str, scope: Scope) -> Response:
            response = await super().get_response(path, scope)
            # StaticFiles.get_path가 os.path.normpath를 거치므로 Windows에서는
            # "assets\x.js"로 들어온다 — 구분자를 "/"로 맞춰 판별한다.
            rel = path.replace("\\", "/")
            request_path = str(scope.get("path") or "").replace("\\", "/")
            if rel == "." or rel.endswith(".html"):
                response.headers["Cache-Control"] = "no-cache"
            elif rel.startswith(self._IMMUTABLE_PREFIX) or "/app/assets/" in request_path:
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            return response

    # woff2는 표준 mimetypes에 없어 octet-stream으로 나간다 — 브라우저는
    # 로드하지만 폰트 최적화/캐시 판정이 보수적으로 떨어진다.
    import mimetypes

    mimetypes.add_type("font/woff2", ".woff2")

    _web_dist = Path(__file__).resolve().parents[3] / "web" / "dist"
    if _web_dist.is_dir():
        app.mount("/app", _WebStaticFiles(directory=_web_dist, html=True), name="web_app")

    # v2 정적 대시보드는 web SPA로 흡수됐다 — 기존 링크는 인프라 화면으로 보낸다.
    # Traefik이 /agentcenter 프리픽스를 strip하므로 절대 /app은 프리픽스를 잃는다.
    # 요청 경로 깊이에 맞춘 상대 경로로 prefix 유무 모두에서 /app/#infra에 도달한다.
    @app.get("/v2", include_in_schema=False)
    @app.get("/v2/{path:path}", include_in_schema=False)
    def _v2_redirect(request: Request, path: str = "") -> RedirectResponse:
        # 디코딩된 path를 쓰면 %2F가 세그먼트 구분자로 세어져 깊이가 틀어진다.
        # 브라우저가 해석하는 원시 경로(raw_path)의 '/'만 센다.
        raw = request.scope.get("raw_path")
        if raw:
            raw_path = raw.decode("latin-1") if isinstance(raw, bytes) else str(raw)
            # '/v2' 이후의 '/' 개수 = prefix 루트까지 올라가야 하는 깊이.
            # 빈 세그먼트('//')도 브라우저 URL 해석에서는 한 단계로 센다.
            cut = raw_path.find("/", 1)
            ups = raw_path[cut:].count("/") if cut != -1 else 0
            return RedirectResponse("../" * ups + "app/#infra", status_code=307)
        # ASGI 서버가 raw_path를 생략한 경우 절대 경로로 폴백한다(프리픽스 미보존).
        return RedirectResponse("/app/#infra", status_code=307)

    @app.get("/", include_in_schema=False)
    def _root_to_app() -> RedirectResponse:
        # 상대경로 — Traefik이 /agentcenter 프리픽스를 strip하므로
        # 절대경로 /app/으로 보내면 프리픽스가 유실된다.
        return RedirectResponse("app/", status_code=307)

    return app


app = create_app()
