"""collector_status 라우터 — 커넥터 수집기 상태 보고 (spec 009 US3).

- POST /api/v1/connectors/self/status — connector Bearer 전용.
  contracts/collector-status.md: 본문 ≤64KB, sources는 알려진 5종
  (claude/codex/gemini/devin/local_agent)만 저장하고 나머지는 버린다.
  state는 active|disabled|error|unknown 외 값을 unknown으로 정규화하고,
  sessions는 int≥0 또는 null을 유지한다(0으로 변환 금지). 문자열 필드는
  ≤256자로 클램프하고, reported_at은 클라이언트 주장을 버리고 서버 수신
  시각으로 기록한다(heartbeat와 동일 원칙). 레이트리밋은
  _rate_limit_ingest와 동일 정책 — 최신 스냅샷 덮어쓰기라 별도 이력은
  남기지 않는다.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ..deps import OrgScope, principal_id
from .observability_ingest import _rate_limit_ingest

# contracts/collector-status.md — 본문 크기 상한(전역 미들웨어 상한 1MB보다
# 촘촘한 엔드포인트 전용 상한).
_BODY_MAX_BYTES = 64 * 1024

# 알려진 수집 소스 5종 — 이 외의 sources 키는 저장하지 않고 버린다.
_KNOWN_SOURCES = frozenset({"claude", "codex", "gemini", "devin", "local_agent"})
_SOURCE_STATES = frozenset({"active", "disabled", "error", "unknown"})

_FIELD_MAX = 256  # 문자열 필드 상한(agent_version/host_label/last_error)

logger = logging.getLogger("agentcenter.api.collector_status")


def _connector_caller(
    request: Request, ctx: Any, store: Any
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """커넥터 credential 전용 해석 — 조직 멤버 세션은 인정하지 않는다."""
    conn = ctx._connector_credential(request)
    if conn is None:
        return None, ctx.err(401, "unauthorized", "connector credential required", request)
    if conn.get("revoked_at"):
        return None, ctx.err(401, "unauthorized", "connector credential revoked", request)
    if not str(conn.get("organization_id") or "") or not str(conn.get("id") or ""):
        return None, ctx.err(403, "forbidden", "no organization context", request)
    return conn, None


def _clean_str(value: Any, *, max_len: int = _FIELD_MAX) -> str | None:
    """문자열 필드 정규화 — str이면 strip 후 상한으로 자르고, 그 외·빈
    문자열은 None. 클램프(절단)이지 거부가 아니다 — 계약상 문자열 필드는
    길이만 제한한다."""
    if not isinstance(value, str):
        return None
    v = value.strip()
    if not v:
        return None
    return v[:max_len]


def _clean_sessions(value: Any) -> int | None:
    """sessions — int≥0만 유지(bool 제외), 그 외는 None.

    계약상 null은 '미수집' 의미이므로 잘못된 값도 0이 아니라 null로
    정규화한다."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _clean_state(value: Any) -> str:
    """state enum 정규화 — 알려진 값(소문자 비교)만 유지, 나머지는 unknown."""
    if isinstance(value, str):
        v = value.strip().lower()
        if v in _SOURCE_STATES:
            return v
    return "unknown"


def _clean_source(entry: Any) -> dict[str, Any] | None:
    """소스 1종의 상태 엔트리 정규화 — dict가 아니면 None(버림)."""
    if not isinstance(entry, dict):
        return None
    return {
        "state": _clean_state(entry.get("state")),
        "sessions": _clean_sessions(entry.get("sessions")),
        "last_error": _clean_str(entry.get("last_error")),
    }


def _clean_sources(value: Any) -> dict[str, Any]:
    """sources 객체 정규화 — 알려진 5종만 남기고 나머지 키는 버린다."""
    if not isinstance(value, dict):
        return {}
    out: dict[str, Any] = {}
    for key in _KNOWN_SOURCES:
        entry = _clean_source(value.get(key))
        if entry is not None:
            out[key] = entry
    return out


def _clean_queue(value: Any) -> dict[str, Any]:
    """skill_actions 큐 요약 정규화 — pending/running은 int≥0 또는 null,
    last_error는 문자열 ≤256 또는 null."""
    if not isinstance(value, dict):
        return {"pending": None, "running": None, "last_error": None}
    return {
        "pending": _clean_sessions(value.get("pending")),
        "running": _clean_sessions(value.get("running")),
        "last_error": _clean_str(value.get("last_error")),
    }


def _load_status_body(
    body: bytes, request: Request, ctx: Any
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """본문 크기 상한 + JSON object 파싱."""
    if len(body) > _BODY_MAX_BYTES:
        return None, ctx.err(413, "payload_too_large", "status report exceeds 64KB", request)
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
    @app.post("/api/v1/connectors/self/status")
    async def post_self_status(request: Request) -> Any:
        store = request.app.state.store
        conn, denied = _connector_caller(request, ctx, store)
        if denied is not None:
            return denied
        assert conn is not None

        # events/batch와 동일한 인제스트 레이트리밋 — scope는 credential이
        # 결정한 connector 바인딩에서만 구성한다.
        scope = OrgScope(
            org_id=str(conn.get("organization_id") or ""),
            kind="connector",
            role="",
            connector_id=str(conn.get("id") or ""),
            machine_id=str(conn.get("machine_id") or ""),
        )
        limited = _rate_limit_ingest(request, ctx, scope)
        if limited is not None:
            return limited

        body = await request.body()
        payload, err = _load_status_body(body, request, ctx)
        if err is not None:
            return err
        assert payload is not None

        # reported_at은 서버 수신 시각 — 클라이언트가 보낸 시각은 신뢰하지
        # 않고 문서에서도 제거한다(heartbeat의 last_seen_at과 동일 원칙).
        now = datetime.now(UTC)
        received_at = now.isoformat()
        status_json: dict[str, Any] = {
            "agent": _clean_str(payload.get("agent"), max_len=64) or "pc-collector",
            "agent_version": _clean_str(payload.get("agent_version"), max_len=128),
            "reported_at": received_at,
            "sources": _clean_sources(payload.get("sources")),
            "skill_actions": _clean_queue(payload.get("skill_actions")),
            "host_label": _clean_str(payload.get("host_label")),
        }
        agent_version = status_json.get("agent_version")
        fp = _clean_str(payload.get("fingerprint"), max_len=128) or ""
        # 감사 로그는 첫 보고시에만 남긴다 — 60초 주기 스냅샷마다 감사 행을
        # 추가하면 append-only 감사 DB가 지속적으로 팽창한다(감사 대상은
        # 상태 전이가 아니라 "수집기가 처음 보고를 시작했다"는 사실).
        first_report = not conn.get("collector_status_at")
        row = store.update_connector_status(
            str(conn["id"]),
            str(agent_version) if isinstance(agent_version, str) else None,
            status_json,
            received_at,
            reported_fingerprint=fp,
        )
        if row is None:
            # credential 조회 이후 철회된 경우 — 최신 스냅샷을 남길 수 없다.
            return ctx.err(401, "unauthorized", "connector credential revoked", request)

        # fingerprint 백필 — credential이 machine_id를 증명하는 경로라
        # 클라이언트 주장값을 그대로 쓸 수 있다. 이미 값이 있는 머신은
        # store가 절대 덮어쓰지 않는다(dedup 매칭 탈취 차단). 같은
        # fingerprint가 다른 머신에 이미 등록된 클론 환경에서는 UNIQUE
        # 위반이 나므로 백필만 포기하고 상태 보고는 성공시킨다.
        if fp and scope.machine_id:
            try:
                store.backfill_machine_fingerprint(scope.org_id, scope.machine_id, fp)
            except store._integrity_errors:
                logger.warning(
                    "fingerprint backfill skipped — %r already bound to another machine",
                    fp,
                )

        if first_report:
            ctx._audit(
                request,
                "collector_status_reported",
                organization_id=scope.org_id,
                actor_type="connector",
                actor_id=principal_id(scope),
                details={
                    "machine_id": scope.machine_id,
                    "connector_id": scope.connector_id,
                    "agent_version": agent_version,
                },
            )
        return {"ok": True, "received_at": received_at}
