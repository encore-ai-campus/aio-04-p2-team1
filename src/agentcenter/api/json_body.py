"""JSON 요청 본문 파싱 — 라우터마다 복제하던 검증을 한 곳에 둔다."""

from __future__ import annotations

import json
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse


def parse_json_object(
    request: Request, body: bytes, ctx: Any
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """본문을 dict로 파싱한다. 실패 시 422와 함께 실패 응답을 반환한다."""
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
