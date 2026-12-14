"""runtime 공통 헬퍼 — service 지연 임포트·idempotency guard·에러 매핑·페이지네이션.

리소스별 라우터 모듈이 공유하는 헬퍼만 둔다. 엔드포인트는 각 모듈의
register()가 등록한다. 원본 routers/runtime.py의 모듈 독스트링(service
계약·예외 규약)은 이 패키지 __init__.py에 보존되어 있다.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from ...deps import principal_id
from ...idempotency import IdempotencyGuard
from ...pagination import LIMIT_MAX as _LIMIT_MAX
from ...pagination import cursor_decode, next_cursor
from ...pagination import parse_limit as _parse_limit
from ...pagination import query_param as _q


def _runtime_service() -> Any:
    """agentcenter.runtime.service 지연 임포트 — 모듈 독스트링 참조."""
    from ....runtime import service as svc

    return svc


def _begin_guard(request: Request, store: Any, scope: Any, body: bytes) -> Any:
    return IdempotencyGuard.begin(
        request,
        store,
        principal_id=principal_id(scope),
        route=f"{request.method} {request.url.path}",
        body=body,
    )


async def _json_body(
    request: Request, ctx: Any, guard: Any
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """본문 JSON object 파싱 — 실패 시 guard 해제 후 422."""
    body = await request.body()
    try:
        payload = json.loads(body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        guard.release()
        return None, ctx.err(
            422, "validation_failed", "request body must be a JSON object", request
        )
    if not isinstance(payload, dict):
        guard.release()
        return None, ctx.err(
            422, "validation_failed", "request body must be a JSON object", request
        )
    return payload, None


def _model_error(request: Request, ctx: Any, exc: ValidationError, guard: Any) -> JSONResponse:
    """Pydantic 검증 실패 → 422. guard가 있으면 pending claim 해제."""
    first = exc.errors()[0] if exc.errors() else {}
    field = ".".join(str(p) for p in first.get("loc") or ()) or "body"
    msg = str(first.get("msg") or "invalid request body")
    if guard is not None:
        return guard.error(request, ctx, 422, "validation_failed", f"{field}: {msg}")
    return ctx.err(422, "validation_failed", f"{field}: {msg}", request, details={"field": field})


def _svc_error(request: Request, ctx: Any, exc: Exception, guard: Any) -> JSONResponse:
    """service 예외 → HTTP 매핑. 모듈 독스트링의 예외 규약 참조."""
    status = getattr(exc, "status", None)
    code = getattr(exc, "code", None)
    if not isinstance(status, int):
        status = getattr(exc, "http_status", None)
    if not isinstance(code, str) or not code:
        code = type(exc).__name__
    if not isinstance(status, int):
        name = type(exc).__name__.lower()
        if "notfound" in name or "not_found" in name:
            status, code = 404, "not_found"
        elif "conflict" in name or "invalidstate" in name or "invalid_state" in name:
            status, code = 409, "conflict"
        elif "validation" in name:
            status, code = 422, "validation_failed"
        else:
            # 판별 불가 — claim만 해제하고 상위 500 핸들러로 재발생.
            if guard is not None:
                guard.release()
            raise exc
    message = str(exc) or code
    if guard is not None:
        return guard.error(request, ctx, status, code, message)
    return ctx.err(status, code, message, request)


def _page_cursor(rows: list[dict[str, Any]], limit: int) -> str | None:
    return next_cursor(
        rows,
        limit,
        key=lambda r: (str(r.get("created_at") or ""), str(r.get("id") or "")),
    )


def _list_params(
    request: Request, ctx: Any
) -> tuple[int, tuple[str, str] | None, JSONResponse | None]:
    """limit + (정렬키,id) 2파트 커서 파싱 — list 엔드포인트 공통."""
    limit, err = _parse_limit(request, ctx, max_limit=_LIMIT_MAX)
    if err is not None:
        return 0, None, err
    raw = _q(request, "cursor", 4096)
    cursor: tuple[str, str] | None = None
    if raw:
        dec = cursor_decode(raw, parts=2)
        if dec is None:
            return 0, None, ctx.err(422, "invalid_cursor", "cursor is malformed", request)
        cursor = (dec[0], dec[1])
    return limit, cursor, None


def _audit(
    request: Request,
    ctx: Any,
    action: str,
    scope: Any,
    details: dict[str, Any],
) -> None:
    ctx._audit(
        request,
        action,
        organization_id=scope.org_id,
        actor_type=scope.kind,
        actor_id=principal_id(scope),
        details=details,
    )


# ---- eval 입력 수집 (best-effort) ----

# run 이벤트 payload에서 retrieval context로 인정하는 키 — 런타임이
# 어떤 이름으로 기록하든 커버하기 위한 후보 목록(contracts/runtime-api.md
# "Event payload 규약"에는 retrieval 전용 type이 없으므로 tool_result/
# state_transition payload의 부분 문자열도 수집한다).
_CONTEXT_KEYS = (
    "retrieval_context",
    "retrieved_chunks",
    "retrieval_results",
    "context",
    "chunks",
)
_ANSWER_KEYS = ("answer", "final_answer", "text", "output")
_ANSWER_TYPES = ("runtime.final_answer", "runtime.answer", "runtime.completed")


def _payload_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)


def _gather_eval_inputs(
    store: Any, org_id: str, run_id: str, run: dict[str, Any]
) -> tuple[str, str, str]:
    """(final answer, retrieval context, user task) best-effort 수집.

    1) runs/events(최신 200건) — payload의 context 키와 answer 키 스캔.
    2) runtime session의 assistant/tool 메시지 — run_id가 일치하는 행만.
       service.list_session_messages는 선택적 — 없으면 건너뛴다."""
    answer = ""
    task = ""
    context_parts: list[str] = []
    try:
        events = store.list_run_events(org_id, run_id, limit=200)
    except Exception:
        events = []
    for ev in reversed(events):
        payload_raw = ev.get("payload")
        try:
            if isinstance(payload_raw, str):
                payload = json.loads(payload_raw)
            else:
                payload = payload_raw or {}
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            continue
        etype = str(ev.get("type") or "")
        # context 수집 — 키 이름 후보 + type 이름에 retrieval이 들어간 행.
        for key in _CONTEXT_KEYS:
            v = payload.get(key)
            if v:
                context_parts.append(_payload_text(v))
        if "retriev" in etype.lower() or "rag" in etype.lower():
            for k, v in payload.items():
                if k not in _CONTEXT_KEYS and isinstance(v, (str, list, dict)) and v:
                    context_parts.append(_payload_text(v))
        # answer 수집 — 아직 못 찾았을 때만, 최신 이벤트부터.
        if not answer:
            if etype in _ANSWER_TYPES:
                for key in _ANSWER_KEYS:
                    v = payload.get(key)
                    if isinstance(v, str) and v.strip():
                        answer = v.strip()
                        break
            if not answer:
                for key in _ANSWER_KEYS:
                    v = payload.get(key)
                    if isinstance(v, str) and v.strip() and key in ("answer", "final_answer"):
                        answer = v.strip()
                        break
    # runtime session 메시지 — service가 있으면 run의 세션에서 보강.
    session_id = str(run.get("session_id") or "")
    if session_id:
        try:
            svc = _runtime_service()
            msgs = svc.list_session_messages(store, org_id, session_id, limit=500, cursor=None)
        except Exception:
            msgs = []
        run_msgs = [
            m for m in msgs if isinstance(m, dict) and str(m.get("run_id") or "") in ("", run_id)
        ]
        for m in reversed(run_msgs):
            role = str(m.get("role") or "")
            content = str(m.get("content") or "").strip()
            if not content:
                continue
            if role == "assistant" and not answer:
                answer = content
            elif role == "tool":
                context_parts.append(content)
            elif role == "user" and not task:
                task = content
            if answer and context_parts and task:
                break
    # 중복 제거 보존 순서.
    seen: set[str] = set()
    uniq: list[str] = []
    for part in context_parts:
        if part not in seen:
            seen.add(part)
            uniq.append(part)
    return answer, "\n\n".join(uniq)[:32000], task[:4000]
