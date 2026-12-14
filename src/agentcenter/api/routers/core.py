"""core 라우터 — 헬스 체크.

06_API §6: `/health/live`, `/health/ready`는 `/api/v1` 외부의 헬스 경로다.
세부 의존성·키·예외 stack을 공개하지 않는다.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from fastapi import FastAPI, Request

logger = logging.getLogger("agentcenter.api.core")


def register(app: FastAPI, ctx: Any) -> None:
    started_at = time.time()

    @app.get("/health/live")
    def health_live() -> dict[str, str]:
        """프로세스 생존만 확인 — 의존성 상태를 노출하지 않는다."""
        return {"status": "ok"}

    @app.get("/health/ready")
    def health_ready(request: Request) -> Any:
        """DB/schema·필수 저장소 준비 상태 확인 — 실패 시 503.

        16 §7: 최소 성공/실패만 반환 — 내부 host·비밀·stack·예외
        메시지는 노출하지 않는다(로그에는 예외 타입명만)."""
        from ...ops import health as ops_health

        store = getattr(request.app.state, "store", None)
        settings = getattr(request.app.state, "settings", None)
        if store is None or settings is None:
            return {"status": "not_ready"}
        try:
            ok = ops_health.ready(store, settings)
        except Exception as e:
            logger.warning("health ready check failed: %s", type(e).__name__)
            ok = False
        if not ok:
            from fastapi.responses import JSONResponse

            return JSONResponse(status_code=503, content={"status": "not_ready"})
        return {
            "status": "ok",
            "uptime_seconds": int(time.time() - started_at),
        }

    @app.get("/api/v1/health")
    def api_health() -> dict[str, str]:
        """공개 헬스 — /api/v1 접두사 계약 확인용 최소 응답."""
        return {"status": "ok"}
