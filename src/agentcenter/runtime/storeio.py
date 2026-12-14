"""runtime 도메인의 store 접근 단일 지점 — 통합 심(seam).

store/runtime_domain.py 믹스인의 정확한 메서드명은 병렬 개발 중이라
여기서만 getattr/별칭으로 흡수한다. engine·service·tools는 이 모듈의
함수만 호출하고 store 메서드를 직접 부르지 않는다 — 이름이 바뀌면
이 파일만 수정하면 된다.
"""

from __future__ import annotations

import contextlib
import json
import logging
from typing import Any

from ..store.util import _iso, _now

logger = logging.getLogger("agentcenter.runtime.storeio")

RUNTIME_CONNECTOR_ID = "runtime"
RUNTIME_JOB_KIND = "runtime_run"

# storeio 함수가 기대하는 store duck-type (runtime_domain 믹스스펙션):
#   get_agent_definition(agent_id) -> dict|None
#   list_agent_definitions(organization_id=..., enabled=True) -> list[dict]
#   get_runtime_tool / list_runtime_tools(organization_id=...) -> dict|list
#   create_runtime_session / get_runtime_session
#   append_runtime_message / load_runtime_messages / mark_runtime_messages_compacted
#   create_runtime_run / get_runtime_run / update_runtime_run_status
#   create_runtime_approval (또는 기존 create_approval 재사용)
# + 기존 mixin: insert_event, get_run, update_run_projection,
#   list_events(run_id=...), create_job, enqueue_outbox, audit


def _first(store: Any, *names: str) -> Any:
    """첫 번째로 존재하는 store 메서드를 반환 — 없으면 None."""
    for name in names:
        fn = getattr(store, name, None)
        if callable(fn):
            return fn
    return None


def _require(store: Any, *names: str) -> Any:
    fn = _first(store, *names)
    if fn is None:
        raise RuntimeError(f"store lacks runtime method: {'/'.join(names)}")
    return fn


def loads_json(value: Any, default: Any) -> Any:
    """TEXT 컬럼의 JSON을 파싱 — 이미 파싱됐거나 실패 시 default."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return default
    return value if value is not None else default


# ---- agent definitions ----


def get_agent_definition(store: Any, agent_id: str) -> dict[str, Any] | None:
    row = _require(store, "get_agent_definition", "get_runtime_agent")(agent_id)
    return dict(row) if row else None


def list_agent_definitions(
    store: Any, organization_id: str, *, enabled: bool | None = None
) -> list[dict[str, Any]]:
    fn = _first(store, "list_agent_definitions", "list_runtime_agents")
    if fn is None:
        return []
    kwargs: dict[str, Any] = {"organization_id": organization_id}
    if enabled is not None:
        kwargs["enabled"] = enabled
    return [dict(r) for r in (fn(**kwargs) or [])]


# ---- runtime tools ----


def list_runtime_tools(store: Any, organization_id: str) -> list[dict[str, Any]]:
    """조직의 활성 runtime_tools 전체 — agent allowlist 필터는 호출부."""
    fn = _first(store, "list_runtime_tools", "list_tools")
    if fn is None:
        return []
    rows = fn(organization_id=organization_id)
    if rows is None:
        return []
    if isinstance(rows, dict):
        rows = rows.get("items") or []
    return [dict(r) for r in rows]


def get_runtime_tool(store: Any, tool_id: str) -> dict[str, Any] | None:
    fn = _first(store, "get_runtime_tool", "get_tool")
    if fn is None:
        return None
    row = fn(tool_id)
    return dict(row) if row else None


# ---- sessions / messages ----


def create_runtime_session(
    store: Any, *, organization_id: str, agent_id: str, title: str = "", created_by: str = ""
) -> dict[str, Any]:
    fn = _require(store, "create_runtime_session", "create_agent_session_runtime")
    row = fn(organization_id=organization_id, agent_id=agent_id, title=title, created_by=created_by)
    return dict(row)


def get_runtime_session(store: Any, session_id: str) -> dict[str, Any] | None:
    fn = _first(store, "get_runtime_session")
    if fn is None:
        return None
    row = fn(session_id)
    return dict(row) if row else None


def append_runtime_message(
    store: Any,
    *,
    organization_id: str = "",
    session_id: str,
    run_id: str = "",
    role: str,
    content: str = "",
    tool_calls: list[dict[str, Any]] | None = None,
    tool_call_id: str = "",
) -> dict[str, Any]:
    """runtime_messages 적재 — seq는 store가 부여한다고 가정.
    domain 시그니처는 (organization_id, session_id, ...) — org는 세션
    소유권 검증에 필수라 호출부가 반드시 넘겨야 한다."""
    fn = _require(store, "append_runtime_message", "add_runtime_message")
    kwargs: dict[str, Any] = {
        "organization_id": organization_id,
        "session_id": session_id,
        "run_id": run_id,
        "role": role,
        "content": content,
        "tool_calls": tool_calls or [],
        "tool_call_id": tool_call_id,
    }
    try:
        row = fn(**kwargs)
    except TypeError:
        # 시그니처가 좁은 구현 — org 없는 레거시 형태로 재시도
        row = fn(session_id=session_id, role=role, content=content)
    return dict(row) if row else {}


def load_runtime_messages(
    store: Any,
    session_id: str,
    *,
    organization_id: str = "",
    limit: int = 100,
) -> list[dict[str, Any]]:
    """세션 메시지 — 오래된 순 반환. domain은 (org, session_id) 키."""
    fn = _first(store, "load_runtime_messages", "list_runtime_messages")
    if fn is None:
        return []
    rows: Any = None
    for args, kwargs in (
        ((organization_id, session_id), {"limit": limit}),
        ((session_id,), {"limit": limit}),
        ((session_id,), {}),
    ):
        try:
            rows = fn(*args, **kwargs)
            break
        except TypeError:
            continue
    rows = rows or []
    if isinstance(rows, dict):
        rows = rows.get("items") or []
    return [dict(r) for r in rows]


def mark_messages_compacted(
    store: Any, session_id: str, up_to_seq: int, *, organization_id: str = ""
) -> int:
    fn = _first(store, "mark_runtime_messages_compacted", "mark_messages_compacted")
    if fn is None:
        return 0
    for args, kwargs in (
        ((organization_id, session_id), {"before_seq": up_to_seq}),
        ((session_id, up_to_seq), {}),
        ((session_id,), {}),
    ):
        try:
            return int(fn(*args, **kwargs) or 0)
        except TypeError:
            continue
    return 0


# ---- runs ----


def create_runtime_run(
    store: Any,
    *,
    organization_id: str,
    agent_id: str,
    session_id: str,
    task: str,
    actor: str = "",
    requested_model: str | None = None,
) -> dict[str, Any]:
    """runs(origin='runtime', status='queued') + 관측 미러 + user task 메시지
    + runtime_run job을 한 경로로 적재한다.

    - session_id는 runtime_sessions.id — domain.create_runtime_run이
      관측용 agents/agent_sessions 미러를 지연 생성한다.
    - task는 runtime_messages(role='user', run_id=run_id)로 먼저 적재해
      job 페이로드 없이도 워커가 task를 복원할 수 있게 한다( jobs 테이블에
      payload 컬럼이 없다).
    반환: {run_id, session_id, status, job_id?}.

    run+메시지+job 적재는 store.tx() 하나로 묶는다 — job 생성 실패 시
    run만 남는 고아 상태를 막는다(tx 없는 duck-typed store는대로
    각 호출이 자체 트랜잭션을 연다)."""
    fn = _require(store, "create_runtime_run")
    tx_fn = getattr(store, "tx", None)
    cm = tx_fn() if callable(tx_fn) else contextlib.nullcontext()
    with cm:
        row = fn(
            organization_id,
            runtime_session_id=session_id,
            created_by=actor,
            agent_id=agent_id,
            # 실행에 실제로 쓸 모델(1212-LG14). None이면 저장소가 에이전트 저장 모델을 쓴다.
            **({"requested_model": requested_model} if requested_model else {}),
        )
        out = dict(row or {})
        run_id = str(out.get("run_id") or out.get("id") or "")
        if not run_id:
            raise RuntimeError("create_runtime_run returned no run id")
        # user task를 run의 첫 메시지로 고정 — resume/재시작 시 복원 근거.
        append_runtime_message(
            store,
            organization_id=organization_id,
            session_id=session_id,
            run_id=run_id,
            role="user",
            content=task,
        )
        job = enqueue_runtime_job(
            store,
            organization_id=organization_id,
            run_id=run_id,
            session_id=session_id,
            agent_id=agent_id,
        )
    out["run_id"] = run_id
    out["session_id"] = session_id
    out.setdefault("status", "queued")
    if isinstance(job, dict) and job.get("id"):
        out["job_id"] = str(job["id"])
    return out


def find_run_task(store: Any, *, organization_id: str, session_id: str, run_id: str) -> str:
    """run의 user task 복원 — runtime_messages에서 run_id+role='user' 첫 행."""
    for m in load_runtime_messages(store, session_id, organization_id=organization_id, limit=1000):
        if str(m.get("run_id") or "") == run_id and str(m.get("role") or "") == "user":
            return str(m.get("content") or "")
    return ""


def resolve_runtime_session_id(store: Any, agent_session_id: str) -> str:
    """관측 agent_sessions.id → runtime_sessions.id.

    agent_sessions.external_session_id='runtime:{runtime_session_id}'
    규약(runtime_domain._ensure_runtime_agent_session)으로 역참조한다."""
    fn = _first(store, "get_agent_session_by_id", "get_agent_session")
    if fn is None:
        return ""
    try:
        row = fn(agent_session_id)
    except TypeError:
        row = fn(agent_session_id, organization_id="")
    if not row:
        return ""
    ext = str(row.get("external_session_id") or "")
    if ext.startswith("runtime:"):
        return ext[len("runtime:") :]
    return ""


def list_run_approvals(store: Any, *, organization_id: str, run_id: str) -> list[dict[str, Any]]:
    """run에 연결된 approvals — operation_id=run_id (storeio 승인 규약)."""
    fn = _first(store, "list_approvals")
    if fn is None:
        return []
    try:
        rows = fn(organization_id=organization_id, operation_id=run_id)
    except TypeError:
        rows = fn(organization_id, operation_id=run_id)
    return [dict(r) for r in (rows or [])]


def get_run(store: Any, run_id: str) -> dict[str, Any] | None:
    fn = _first(store, "get_run", "get_runtime_run")
    if fn is None:
        return None
    row = fn(run_id)
    return dict(row) if row else None


def get_run_status(store: Any, run_id: str) -> str:
    row = get_run(store, run_id)
    return str((row or {}).get("status") or "")


def update_run_status(
    store: Any, run_id: str, status: str, *, reason: str = ""
) -> dict[str, Any] | None:
    """runs.status 갱신 — 기존 update_run_projection 재사용(CAS terminal 가드)."""
    fn = _first(store, "update_run_status", "update_runtime_run_status")
    if fn is not None:
        row = fn(run_id, status)
        return dict(row) if row else None
    proj = _first(store, "update_run_projection")
    if proj is None:
        raise RuntimeError("store lacks run status update method")
    row = proj(run_id, status=status, last_observed_at=_iso(_now()))
    return dict(row) if row else None


def cas_run_status(store: Any, run_id: str, *, from_status: str, to_status: str) -> bool:
    """run status expected-status CAS — terminal 가드만으론 queued→queued 못 막음."""
    fn = _first(store, "cas_run_status")
    if fn is None:
        raise RuntimeError("store lacks run status CAS method")
    return bool(fn(run_id, from_status=from_status, to_status=to_status))


def enqueue_runtime_job(
    store: Any,
    *,
    organization_id: str,
    run_id: str,
    session_id: str = "",
    agent_id: str = "",
    task: str = "",
) -> dict[str, Any]:
    """runtime_run job 재적재(resume 경로) — create_runtime_run이 이미
    job을 만들었다면 이 함수는 resume용 재enqueue다."""
    create_job = _first(store, "create_job")
    if create_job is not None:
        row = create_job(RUNTIME_JOB_KIND, organization_id=organization_id, resource_id=run_id)
        return dict(row or {})
    raise RuntimeError("store lacks create_job")


# ---- approvals ----


def create_approval_request(
    store: Any,
    *,
    organization_id: str,
    run_id: str,
    tool_name: str,
    arguments: dict[str, Any],
    actor: str = "",
) -> dict[str, Any]:
    """tool 실행 승인 행 — purpose='runtime_tool', operation_id 자리에
    run_id를 넣어 run과 결합한다(approvals.operation_id는 NOT NULL)."""
    fn = _first(store, "create_runtime_approval", "create_approval")
    if fn is None:
        raise RuntimeError("store lacks approval creation method")
    scope = {
        "run_id": run_id,
        "tool": tool_name,
        "arguments": arguments,
    }
    try:
        row = fn(
            organization_id=organization_id,
            operation_id=run_id,
            purpose="runtime_tool",
            scope_snapshot=scope,
            requested_by=actor,
        )
    except TypeError:
        row = fn(
            organization_id=organization_id,
            run_id=run_id,
            tool_name=tool_name,
            arguments=arguments,
            actor=actor,
        )
    return dict(row or {})


# ---- events ----


def emit_run_event(
    store: Any,
    *,
    organization_id: str,
    run_id: str,
    session_id: str = "",
    seq: int,
    event_type: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """runtime.* 이벤트 1건 — connector_id='runtime', event_id=run_id:seq."""
    now = _iso(_now()) or ""
    insert = _require(store, "insert_event")
    # resolved_session_id는 관측 agent_sessions.id — run 행에서 역참조해
    # 기존 세션/런 조인 쿼리와 정합하게 한다. 조회 실패 시 빈 값 유지.
    resolved_session_id = ""
    try:
        run_row = get_run(store, run_id) or {}
        resolved_session_id = str(run_row.get("session_id") or "")
    except Exception:
        logger.debug("resolved_session_id lookup failed run=%s", run_id)
    row = insert(
        organization_id=organization_id,
        connector_id=RUNTIME_CONNECTOR_ID,
        event_id=f"{run_id}:{seq}",
        session_id=session_id,
        run_id=run_id,
        resolved_session_id=resolved_session_id,
        resolved_run_id=run_id,
        type=event_type,
        occurred_at=now,
        received_at=now,
        payload=json.dumps(payload, ensure_ascii=False, default=str),
    )
    return dict(row or {})


def record_run_usage(
    store: Any,
    *,
    organization_id: str,
    run_id: str,
    event_seq: int,
    tokens_in: int,
    tokens_out: int,
    tokens_cached: int | None = None,
    model: str | None = None,
) -> None:
    """llm_call 1건의 토큰 사용량을 usage_records에 기록 — event_id는
    emit_run_event와 같은 run_id:seq 규약으로 dedupe와 연결된다.

    `tokens_cached`(입력의 일부)·`model`은 주어질 때만 저장한다(1212-LG13). 비용
    추정은 캐시 토큰에 캐시 단가를, 모델 키는 `response_model`을 먼저 쓴다."""
    fn = _first(store, "insert_usage_record")
    if fn is None:
        return
    try:
        fn(
            organization_id=organization_id,
            run_id=run_id,
            event_id=f"{run_id}:{event_seq}",
            input_tokens=int(tokens_in) if tokens_in else None,
            output_tokens=int(tokens_out) if tokens_out else None,
            evidence="provider",
            **({"cached_tokens": int(tokens_cached)} if tokens_cached is not None else {}),
            **({"response_model": model} if model else {}),
        )
    except Exception as e:
        logger.debug("usage record failed run=%s: %s", run_id, e)


def next_event_seq(store: Any, organization_id: str, run_id: str) -> int:
    """resume 시 event_id(run_id:seq) 충돌 방지.

    list_events는 기본 limit이 있어(len+1이 신뢰 불가) 기존 이벤트의
    event_id 접미사 중 최대 seq를 파싱해 +1한다. 파싱 불가 행은 건너뛰고,
    전부 파싱 불가하면 행 수 기반(구 동작)으로 폴백한다."""
    fn = _first(store, "list_events", "list_run_events")
    if fn is None:
        return 1
    try:
        rows = fn(organization_id, run_id=run_id)
    except TypeError:
        rows = fn(organization_id, run_id)
    rows = rows or []
    if not rows:
        return 1
    max_seq = 0
    for row in rows:
        event_id = str((row or {}).get("event_id") or "")
        try:
            max_seq = max(max_seq, int(event_id.rsplit(":", 1)[-1]))
        except ValueError:
            continue
    return max_seq + 1 if max_seq else len(rows) + 1


# ---- audit ----


def record_audit(
    store: Any,
    action: str,
    *,
    organization_id: str,
    actor_type: str = "user",
    actor_id: str = "",
    details: dict[str, Any] | None = None,
    request_id: str = "",
    operation_id: str | None = None,
) -> str:
    """store.audit 직접 호출 — request 컨텍스트가 없는 워커 경로용."""
    fn = _first(store, "audit")
    if fn is None:
        return ""
    row = fn(
        organization_id,
        actor_type,
        actor_id,
        action,
        details or {},
        request_id=request_id,
        operation_id=operation_id,
    )
    if isinstance(row, dict):
        return str(row.get("id") or "")
    return str(row or "")
