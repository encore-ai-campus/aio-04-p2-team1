"""observability 공통 헬퍼 — 뷰 직렬화·요청 필드 검증.

리소스별 라우터 모듈이 공유하는 표현 변환과 검증 로직만 둔다.
엔드포인트는 각 리소스 모듈의 register()가 등록한다.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from ....services import agents as agents_svc
from ....services import connection as conn_svc
from ....store.util import _dt, _now
from ...idempotency import IdempotencyGuard

_FIELD_MAX = 256


def _machine_connector(store: Any, org_id: str, machine_id: str) -> dict[str, Any] | None:
    """머신의 유효 connector — revoked가 아닌 최신 행 우선."""
    rows = store.list_connectors_for_machine(org_id, machine_id)
    for r in rows:
        if not r.get("revoked_at"):
            return r
    return rows[0] if rows else None


def _agent_view(
    store: Any,
    settings: Any,
    agent: dict[str, Any],
    conn_cache: dict[str, dict[str, Any] | None],
) -> dict[str, Any]:
    """agent 행 → API 표현. connection_state는 항상 재계산한다."""
    machine_id = str(agent.get("machine_id") or "")
    if machine_id not in conn_cache:
        conn_cache[machine_id] = _machine_connector(
            store, str(agent.get("organization_id") or ""), machine_id
        )
    state = conn_svc.agent_connection_state(
        agent,
        {machine_id: conn_cache[machine_id]},
        stale_after_seconds=float(settings.conn_stale_after_seconds),
        offline_after_seconds=float(settings.conn_offline_after_seconds),
    )
    view = agents_svc.agent_response(agent, state)
    # 수집기 연결과 앱 실행은 별도 근거다. 옛 하트비트는 앱 상태를 증명하지 않는다.
    connector = conn_cache[machine_id] or {}
    try:
        observations = json.loads(connector.get("runtime_observations") or "{}")
        candidate = observations.get(str(agent.get("client_name") or ""))
        if not isinstance(candidate, str) or candidate not in {"running", "stopped", "unknown"}:
            candidate = None
    except (ValueError, TypeError, AttributeError):
        candidate = None
    observed_at = connector.get("runtime_observed_at") if candidate is not None else None
    observed_dt = _dt(observed_at)
    runtime = "unknown"
    if (
        agent.get("registration_mode") == "connector"
        and state == "online"
        and observed_dt is not None
        and 0 <= (_now() - observed_dt).total_seconds() < settings.conn_stale_after_seconds
    ):
        runtime = candidate or "unknown"
    view["runtime_state"] = runtime
    view["runtime_observed_at"] = observed_at
    machine = store.get_machine(machine_id)
    org_id = str(agent.get("organization_id") or "")
    if machine and str(machine.get("organization_id") or "") == org_id:
        view["machine_name"] = machine.get("name")
        view["machine_os"] = machine.get("os")
    model = None
    if agent.get("registration_mode") == "connector":
        model = store.latest_observed_model_for_agent(org_id, str(agent["id"]))
    view["last_observed_model"] = model.get("response_model") if model else None
    view["model_observed_at"] = model.get("last_observed_at") if model else None
    return view


def _event_view(row: dict[str, Any]) -> dict[str, Any]:
    """events 행 → API 표현 — payload는 JSON으로 파싱해 객체로 내린다.

    payload 원문 노출 결정(문서화): events.payload는 커넥터가 보고한
    정규화 관제 데이터로 조직 스코프 viewer 이상에게 원문을 내리는 것이
    디버깅 계약이다(test_audit_masking_canary — 마스킹 대상은 감사
    로그·에러 응답). sensitive_fields의 키-이름 정규식은 token_count
    같은 정상 필드까지 마스킹하므로 여기에는 적용하지 않는다 — payload
    내 민감값 방어가 필요하면 커넥터 계약 측에서 필드 화이트리스트로
    제한하는 방향이 맞다."""
    payload_raw = row.get("payload")
    try:
        payload = json.loads(payload_raw) if payload_raw else {}
    except (TypeError, ValueError):
        payload = {}
    return {
        "id": row.get("id"),
        "event_id": row.get("event_id"),
        "connector_id": row.get("connector_id"),
        "machine_id": row.get("machine_id"),
        "type": row.get("type"),
        "occurred_at": row.get("occurred_at"),
        "received_at": row.get("received_at"),
        "receive_cursor": row.get("receive_cursor"),
        "session_id": row.get("session_id"),
        "run_id": row.get("run_id"),
        "resolved_session_id": row.get("resolved_session_id"),
        "resolved_run_id": row.get("resolved_run_id"),
        "source_epoch": row.get("source_epoch"),
        "source_sequence": row.get("source_sequence"),
        "payload": payload,
        "created_at": row.get("created_at"),
    }


def _run_view(run: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": run.get("id"),
        "session_id": run.get("session_id"),
        "session_external_id": run.get("session_external_id"),
        "external_run_id": run.get("external_run_id"),
        "title": run.get("session_title") or "",
        "snapshot_id": run.get("snapshot_id"),
        "project_id": run.get("session_project_id"),
        "agent_id": run.get("agent_id"),
        "machine_id": run.get("agent_machine_id"),
        "client_name": run.get("agent_client_name"),
        "requested_model": run.get("requested_model"),
        "response_model": run.get("response_model"),
        "reasoning_effort": run.get("reasoning_effort"),
        "model_evidence": run.get("model_evidence"),
        "status": run.get("status"),
        # 세션 수명 종료 시각 — run 상태가 terminal이 아니어도 세션이
        # 끝났으면 UI가 "세션 종료(결과 미보고)"로 파생 표시할 수 있게
        # 조인 필드를 그대로 내린다(runs.status enum은 건드리지 않는다).
        "session_ended_at": run.get("session_ended_at"),
        "last_source_epoch": run.get("last_source_epoch"),
        "last_source_sequence": run.get("last_source_sequence"),
        "last_observed_at": run.get("last_observed_at"),
        "version": run.get("version"),
        "created_at": run.get("created_at"),
        "updated_at": run.get("updated_at"),
        # 자동 리뷰 스레드 여부 — 화면이 목록에서만 숨긴다(집계는 그대로).
        "is_review_thread": bool(run.get("is_review_thread")),
    }


def _session_view(row: dict[str, Any]) -> dict[str, Any]:
    """agent_sessions 행(+agents 조인·run_count) → API 표현.

    status는 저장 컬럼이 아니라 ended_at 유무로 파생한다 —
    ended_at이 있으면 "ended", 없으면 "active"."""
    ended_at = row.get("ended_at")
    return {
        "id": row.get("id"),
        "agent_id": row.get("agent_id"),
        "external_session_id": row.get("external_session_id"),
        "title": row.get("title") or "",
        "project_id": row.get("project_id"),
        "client_name": row.get("agent_client_name"),
        "display_name": row.get("agent_display_name"),
        "machine_id": row.get("agent_machine_id"),
        "status": "ended" if ended_at else "active",
        "run_count": row.get("run_count"),
        "started_at": row.get("started_at"),
        "ended_at": ended_at,
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "is_review_thread": bool(row.get("is_review_thread")),
    }


def _str_field(
    payload: dict[str, Any],
    name: str,
    *,
    required: bool = False,
    max_len: int = _FIELD_MAX,
) -> tuple[str | None, str | None]:
    """요청 본문 문자열 필드 검증 — (값, 오류코드). 오류코드: required/type/length."""
    v = payload.get(name)
    if v is None or (isinstance(v, str) and not v.strip()):
        if required:
            return None, "required"
        return "", None
    if not isinstance(v, str):
        return None, "type"
    s = v.strip()
    if len(s) > max_len:
        return None, "length"
    return s, None


def _field_err(
    request: Request,
    ctx: Any,
    name: str,
    code: str | None,
    guard: IdempotencyGuard | None = None,
) -> JSONResponse | None:
    if code is None:
        return None
    msg = {
        "required": f"{name} is required",
        "type": f"{name} must be a string",
        "length": f"{name} too long",
    }[code]
    if guard is not None:
        # 멱등 claim 이후의 검증 오류 — pending 행을 해제해 재시도를 허용.
        return guard.error(request, ctx, 422, "validation_failed", msg)
    return ctx.err(422, "validation_failed", msg, request)
