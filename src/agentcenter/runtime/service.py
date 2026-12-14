"""run 생명주기 + CRUD — create/cancel/get/resume + 정의/도구/세션/코퍼스.

실행 자체는 workers의 runtime_run job이 engine.run_agent_loop를 호출한다.
이 모듈은 API/워커 양쪽이 쓰는 상태 전이·조회 래퍼다 — store 접근은
storeio를 경유하고, 목록의 keyset 커서((created_at,id) 튜플)는
라우터 계약에 맞춰 여기서 적용한다."""

from __future__ import annotations

import bisect
import hashlib
import logging
from typing import Any

from . import storeio

logger = logging.getLogger("agentcenter.runtime.service")

JOB_KIND = storeio.RUNTIME_JOB_KIND

# runs.status 허용 전이 — data-model 상태 전이도.
_CANCELLABLE = {"queued", "running", "waiting_approval"}
_RESUMABLE = {"waiting_approval"}

# code → HTTP status — API 계층(_svc_error)이 이 매핑으로 응답 코드를 정한다. 미등록 코드는 500.
_ERROR_STATUS: dict[str, int] = {
    "not_found": 404,
    "invalid_state": 409,
    "conflict": 409,
    "agent_disabled": 409,
    "validation": 422,
}


class RuntimeServiceError(Exception):
    """runtime 서비스 실패 — code가 API 계층의 오류 분류 코드."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = _ERROR_STATUS.get(code, 500)


def _is_enabled(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes")
    return bool(value)


def _org_of(row: dict[str, Any] | None) -> str:
    return str((row or {}).get("organization_id") or "")


def _key(row: dict[str, Any]) -> tuple[str, str]:
    return (str(row.get("created_at") or ""), str(row.get("id") or ""))


def _page(
    rows: list[dict[str, Any]],
    *,
    limit: int,
    cursor: tuple[str, str] | None,
) -> list[dict[str, Any]]:
    """(created_at,id) ASC 정렬 + keyset 커서 + limit 절단 — 라우터 공통 계약."""
    rows = sorted(rows, key=_key)
    if cursor is not None:
        rows = [r for r in rows if _key(r) > cursor]
    return rows[: max(1, int(limit or 50))]


def _enabled_filter(rows: list[dict[str, Any]], enabled: Any) -> list[dict[str, Any]]:
    if enabled is None or enabled == "":
        return rows
    want = _is_enabled(enabled)
    return [r for r in rows if _is_enabled(r.get("enabled", True)) == want]


# ---- agent definitions ----


def create_agent_definition(
    store: Any,
    *,
    organization_id: str,
    actor: str = "",
    **fields: Any,
) -> dict[str, Any]:
    fn = storeio._require(store, "create_agent_definition")
    row = fn(
        organization_id,
        name=str(fields.get("name") or ""),
        description=str(fields.get("description") or ""),
        system_prompt=str(fields.get("system_prompt") or ""),
        model=str(fields.get("model") or ""),
        tools=fields.get("tools"),
        step_budget=int(fields.get("step_budget") or 10),
        memory_policy=str(fields.get("memory_policy") or "session"),
        graph=fields.get("graph") or "",
        enabled=bool(fields.get("enabled", True)),
    )
    storeio.record_audit(
        store,
        "runtime_agent_definition_created",
        organization_id=organization_id,
        actor_id=actor,
        details={"agent_id": str((row or {}).get("id") or "")},
    )
    return dict(row)


def list_agent_definitions(
    store: Any,
    organization_id: str,
    *,
    enabled: Any = None,
    limit: int = 50,
    cursor: tuple[str, str] | None = None,
) -> list[dict[str, Any]]:
    rows = storeio.list_agent_definitions(store, organization_id)
    return _page(_enabled_filter(rows, enabled), limit=limit, cursor=cursor)


def get_agent_definition(store: Any, organization_id: str, agent_id: str) -> dict[str, Any] | None:
    row = storeio.get_agent_definition(store, agent_id)
    if row is None or _org_of(row) != organization_id:
        return None
    return row


def update_agent_definition(
    store: Any,
    organization_id: str,
    agent_id: str,
    *,
    actor: str = "",
    **fields: Any,
) -> dict[str, Any] | None:
    if get_agent_definition(store, organization_id, agent_id) is None:
        return None
    fn = storeio._require(store, "update_agent_definition")
    # definition 스키마 컬럼만 전달 — id/org/created_at 등은 도메인이 거부.
    allowed = {
        "name",
        "description",
        "system_prompt",
        "model",
        "tools",
        "step_budget",
        "memory_policy",
        "graph",
        "enabled",
    }
    upd = {k: v for k, v in fields.items() if k in allowed}
    row = fn(agent_id, fields=upd)
    storeio.record_audit(
        store,
        "runtime_agent_definition_updated",
        organization_id=organization_id,
        actor_id=actor,
        details={"agent_id": agent_id, "fields": sorted(upd)},
    )
    return dict(row) if row else None


def delete_agent_definition(
    store: Any, organization_id: str, agent_id: str, *, actor: str = ""
) -> bool:
    """soft delete — enabled=0 (도메인 version 증가와 함께 비활성화)."""
    if get_agent_definition(store, organization_id, agent_id) is None:
        return False
    fn = storeio._require(store, "set_agent_definition_enabled")
    row = fn(agent_id, False)
    storeio.record_audit(
        store,
        "runtime_agent_definition_deleted",
        organization_id=organization_id,
        actor_id=actor,
        details={"agent_id": agent_id},
    )
    return row is not None


# ---- runtime tools ----


def create_tool(
    store: Any,
    *,
    organization_id: str,
    actor: str = "",
    **fields: Any,
) -> dict[str, Any]:
    fn = storeio._require(store, "create_runtime_tool")
    row = fn(
        organization_id,
        name=str(fields.get("name") or ""),
        description=str(fields.get("description") or ""),
        input_schema=fields.get("input_schema") or {},
        executor=str(fields.get("executor") or ""),
        executor_config=fields.get("executor_config") or {},
        permission_scope=str(fields.get("permission_scope") or ""),
        requires_approval=bool(fields.get("requires_approval", False)),
        side_effect=str(fields.get("side_effect") or "read"),
        enabled=bool(fields.get("enabled", True)),
    )
    storeio.record_audit(
        store,
        "runtime_tool_created",
        organization_id=organization_id,
        actor_id=actor,
        details={"tool_id": str((row or {}).get("id") or "")},
    )
    return dict(row)


def list_tools(
    store: Any,
    organization_id: str,
    *,
    enabled: Any = None,
    limit: int = 50,
    cursor: tuple[str, str] | None = None,
) -> list[dict[str, Any]]:
    rows = storeio.list_runtime_tools(store, organization_id)
    return _page(_enabled_filter(rows, enabled), limit=limit, cursor=cursor)


def get_tool(store: Any, organization_id: str, tool_id: str) -> dict[str, Any] | None:
    row = storeio.get_runtime_tool(store, tool_id)
    if row is None or _org_of(row) != organization_id:
        return None
    return row


def update_tool(
    store: Any,
    organization_id: str,
    tool_id: str,
    *,
    actor: str = "",
    **fields: Any,
) -> dict[str, Any] | None:
    if get_tool(store, organization_id, tool_id) is None:
        return None
    fn = storeio._require(store, "update_runtime_tool")
    allowed = {
        "name",
        "description",
        "input_schema",
        "executor",
        "executor_config",
        "permission_scope",
        "requires_approval",
        "side_effect",
        "enabled",
    }
    upd = {k: v for k, v in fields.items() if k in allowed}
    row = fn(tool_id, fields=upd)
    storeio.record_audit(
        store,
        "runtime_tool_updated",
        organization_id=organization_id,
        actor_id=actor,
        details={"tool_id": tool_id, "fields": sorted(upd)},
    )
    return dict(row) if row else None


# ---- runtime sessions / messages ----


def create_session(
    store: Any,
    *,
    organization_id: str,
    agent_id: str,
    title: str = "",
    actor: str = "",
) -> dict[str, Any]:
    # agent 소유권 확인 — 다른 조직 agent_id는 세션 생성 거부.
    if get_agent_definition(store, organization_id, agent_id) is None:
        raise RuntimeServiceError("not_found", "agent definition not found")
    row = storeio.create_runtime_session(
        store, organization_id=organization_id, agent_id=agent_id, title=title, created_by=actor
    )
    storeio.record_audit(
        store,
        "runtime_session_created",
        organization_id=organization_id,
        actor_id=actor,
        details={"session_id": str((row or {}).get("id") or "")},
    )
    return dict(row)


def list_sessions(
    store: Any,
    organization_id: str,
    *,
    agent_id: str | None = None,
    created_by: str | None = None,
    limit: int = 50,
    cursor: tuple[str, str] | None = None,
) -> list[dict[str, Any]]:
    fn = storeio._require(store, "list_runtime_sessions")
    rows = fn(
        organization_id,
        agent_id=str(agent_id or ""),
        created_by=created_by,
        limit=1000,
    )
    if agent_id:
        rows = [r for r in rows if str(r.get("agent_id") or "") == str(agent_id)]
    if created_by is not None:
        rows = [r for r in rows if str(r.get("created_by") or "") == created_by]
    return _page([dict(r) for r in rows], limit=limit, cursor=cursor)


def get_session(store: Any, organization_id: str, session_id: str) -> dict[str, Any] | None:
    row = storeio.get_runtime_session(store, session_id)
    if row is None or _org_of(row) != organization_id:
        return None
    return row


def list_session_messages(
    store: Any,
    organization_id: str,
    session_id: str,
    *,
    limit: int = 50,
    cursor: tuple[str, str] | None = None,
) -> list[dict[str, Any]]:
    if get_session(store, organization_id, session_id) is None:
        return []
    rows = storeio.load_runtime_messages(
        store, session_id, organization_id=organization_id, limit=1000
    )
    return _page_by_seq([dict(r) for r in rows], limit=limit, cursor=cursor)


def _page_by_seq(
    rows: list[dict[str, Any]],
    *,
    limit: int,
    cursor: tuple[str, str] | None,
) -> list[dict[str, Any]]:
    """세션 메시지 — 저장 순번(seq) 순. 커서 형식은 공통 계약((created_at, id))을 유지한다.

    (created_at, id) 정렬은 같은 시각에 저장된 메시지(Windows 시계 해상도 약 15ms)를 무작위
    id 순으로 섞어 도구 호출 메시지와 최종 답의 순서를 뒤집었다(2026-12-11 간헐 실패 시험 원인).
    커서는 그 메시지를 찾아 다음부터 돌려주고, 못 찾으면(삭제 등) 예전 키 비교로 대신한다."""
    rows = sorted(rows, key=lambda r: (int(r.get("seq") or 0), _key(r)))
    if cursor is not None:
        at = next((i for i, r in enumerate(rows) if _key(r) == cursor), None)
        rows = rows[at + 1 :] if at is not None else [r for r in rows if _key(r) > cursor]
    return rows[: max(1, int(limit or 50))]


# ---- corpus documents ----

_CHUNK_SIZE = 500
_CHUNK_OVERLAP = 125


def _chunk_text(text: str) -> list[str]:
    """단순 문자 청킹 — 문단 경계 우선, 500자/125 오버랩(22번 D26, US4에서 고도화)."""
    text = str(text or "").strip()
    if not text:
        return []
    n = len(text)
    # 경계 후보(위치+1, 패턴 길이)를 한 번만 스캔해 수집 — 청크마다 rfind를
    # 반복하지 않는다. "\n\n"은 두 번째 "\n"도 후보가 되어 사실상 문단 끝 뒤.
    bounds = [
        (i + 1, 2 if text[i : i + 2] == ". " else 1)
        for i in range(n - 1)
        if text[i] == "\n" or text[i : i + 2] == ". "
    ]
    chunks: list[str] = []
    start = 0
    while start < n:
        end = min(start + _CHUNK_SIZE, n)
        if end < n:
            # start 이후·패턴이 end 안에 들어가는 가장 가까운 경계를 고른다.
            i = bisect.bisect_right(bounds, (end, 2)) - 1
            while i >= 0 and (
                bounds[i][0] + bounds[i][1] > end + 1
                or bounds[i][0] - 1 <= start + _CHUNK_SIZE // 2
            ):
                i -= 1
            if i >= 0:
                end = bounds[i][0]
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= n:
            break
        start = max(end - _CHUNK_OVERLAP, start + 1)
    return chunks


def _embed_texts(texts: list[str]) -> list[dict[str, Any] | None]:
    """임베딩 시도 — 미설정/실패 시 None 리스트(청크는 embedding=''로 저장)."""
    if not texts:
        return []
    try:
        from ..config import get_settings
        from ..llm.embed import embed_texts, embedding_settings

        cfg = embedding_settings(get_settings())
        if cfg is None:
            return [None] * len(texts)
        base_url, api_key, model = cfg
        vecs = embed_texts(base_url=base_url, api_key=api_key, model=model, texts=texts)
        if vecs is None or len(vecs) != len(texts):
            return [None] * len(texts)
        return [{"model": model, "vector": v} for v in vecs]
    except Exception as e:
        logger.warning("corpus embed failed: %s", e)
        return [None] * len(texts)


def create_corpus_document(
    store: Any,
    *,
    organization_id: str,
    actor: str = "",
    title: str,
    source_ref: str = "",
    content: str,
) -> dict[str, Any]:
    """문서 ingest — content_hash 중복 처리 + 청크 분할 + 임베딩."""
    content_hash = hashlib.sha256(str(content or "").encode("utf-8")).hexdigest()
    upsert = storeio._require(store, "upsert_corpus_document")
    doc = upsert(
        organization_id,
        title=str(title or ""),
        content_hash=content_hash,
        source_ref=str(source_ref or ""),
    )
    doc_id = str(doc.get("id") or "")
    pieces = _chunk_text(content)
    embeddings = _embed_texts(pieces)
    chunks = [
        {
            "chunk_index": i,
            "content": piece,
            "embedding": embeddings[i] if i < len(embeddings) else None,
        }
        for i, piece in enumerate(pieces)
    ]
    ins = storeio._require(store, "insert_corpus_chunks")
    ins(doc_id, organization_id, chunks)
    storeio.record_audit(
        store,
        "runtime_corpus_document_created",
        organization_id=organization_id,
        actor_id=actor,
        details={"document_id": doc_id, "chunks": len(chunks), "source_ref": str(source_ref or "")},
    )
    fresh = storeio._first(store, "get_corpus_document")
    return dict(fresh(doc_id) or doc) if fresh else dict(doc)


def list_corpus_documents(
    store: Any,
    organization_id: str,
    *,
    limit: int = 50,
    cursor: tuple[str, str] | None = None,
) -> list[dict[str, Any]]:
    fn = storeio._first(store, "list_corpus_documents")
    if fn is None:
        return []
    rows = fn(organization_id, limit=1000)
    return _page([dict(r) for r in (rows or [])], limit=limit, cursor=cursor)


def delete_corpus_document(
    store: Any, organization_id: str, document_id: str, *, actor: str = ""
) -> bool:
    doc = storeio._first(store, "get_corpus_document")
    if doc is None:
        return False
    row = doc(document_id)
    if row is None or _org_of(dict(row)) != organization_id:
        return False
    fn = storeio._require(store, "delete_corpus_document")
    ok = bool(fn(document_id))
    if ok:
        storeio.record_audit(
            store,
            "runtime_corpus_document_deleted",
            organization_id=organization_id,
            actor_id=actor,
            details={"document_id": document_id},
        )
    return ok


def start_run(
    store: Any,
    settings: Any,
    *,
    org_id: str,
    agent_id: str,
    task: str,
    session_id: str = "",
    actor: str = "",
    actor_type: str = "user",
) -> dict[str, Any]:
    """run 생성 — agent 검증→session 해석→runs+job 원자 적재.

    반환: {run_id, session_id, status, job_id?}."""
    agent = storeio.get_agent_definition(store, agent_id)
    if agent is None or str(agent.get("organization_id") or "") != org_id:
        raise RuntimeServiceError("not_found", "agent definition not found")
    if not _is_enabled(agent.get("enabled", True)):
        raise RuntimeServiceError("agent_disabled", "agent definition is disabled")

    sid = str(session_id or "")
    if sid:
        sess = storeio.get_runtime_session(store, sid)
        if sess is None or str(sess.get("organization_id") or "") != org_id:
            raise RuntimeServiceError("not_found", "runtime session not found")
    else:
        sess = storeio.create_runtime_session(
            store,
            organization_id=org_id,
            agent_id=agent_id,
            title=str(task or "")[:80],
            created_by=actor,
        )
        sid = str(sess.get("id") or "")

    from .context import effective_model

    run = storeio.create_runtime_run(
        store,
        organization_id=org_id,
        agent_id=agent_id,
        session_id=sid,
        task=task,
        actor=actor,
        # 화면·관제에 보이는 요청 모델도 실제 실행 모델(환경변수 우선)과 같게 둔다(1212-LG14).
        requested_model=effective_model(settings, agent) or None,
    )
    run_id = str(run.get("run_id") or run.get("id") or "")
    if not run_id:
        raise RuntimeServiceError("internal", "runtime run creation returned no id")

    storeio.record_audit(
        store,
        "runtime_run_started",
        organization_id=org_id,
        actor_type=actor_type,
        actor_id=actor,
        details={"run_id": run_id, "agent_id": agent_id, "session_id": sid},
        operation_id=run_id,
    )
    logger.info(
        "runtime run enqueued run=%s agent=%s session=%s org=%s",
        run_id,
        agent_id,
        sid,
        org_id,
    )
    return {
        "run_id": run_id,
        "session_id": sid,
        "status": str(run.get("status") or "queued"),
        "job_id": str(run.get("job_id") or ""),
    }


def get_run(store: Any, organization_id: str, run_id: str) -> dict[str, Any] | None:
    row = storeio.get_run(store, run_id)
    if row is None or _org_of(row) != organization_id:
        return None
    return row


def cancel_run(
    store: Any,
    organization_id: str,
    run_id: str,
    *,
    actor: str = "",
    actor_type: str = "user",
) -> dict[str, Any]:
    """queued/running/waiting_approval → cancelled. 이미 terminal이면
    현재 상태를 그대로 반환(멱등)."""
    run = storeio.get_run(store, run_id)
    if run is None or _org_of(run) != organization_id:
        raise RuntimeServiceError("not_found", "run not found")
    status = str(run.get("status") or "")
    if status == "cancelled":
        return {"run_id": run_id, "status": "cancelled", "changed": False}
    if status not in _CANCELLABLE:
        raise RuntimeServiceError(
            "invalid_state", f"run status {status or 'unknown'} cannot be cancelled"
        )
    row = storeio.update_run_status(store, run_id, "cancelled") or {}
    new_status = str(row.get("status") or status)
    if new_status != "cancelled":
        # worker 완료와의 레이스 등 — 전이가 차단됐으므로 거짓 성공을 보고하지 않는다.
        return {"run_id": run_id, "status": new_status, "changed": False}
    storeio.record_audit(
        store,
        "runtime_run_cancelled",
        organization_id=organization_id,
        actor_type=actor_type,
        actor_id=actor,
        details={"run_id": run_id, "previous_status": status},
    )
    return {"run_id": run_id, "status": "cancelled", "changed": True}


def resume_run(
    store: Any,
    organization_id: str,
    run_id: str,
    *,
    actor: str = "",
    actor_type: str = "user",
) -> dict[str, Any]:
    """waiting_approval → queued + runtime_run job 재적재.

    승인 레이스 방지: 상태 재검증 후 CAS 갱신 — 이미 running/terminal이면
    거부한다."""
    run = storeio.get_run(store, run_id)
    if run is None or _org_of(run) != organization_id:
        raise RuntimeServiceError("not_found", "run not found")
    status = str(run.get("status") or "")
    if status not in _RESUMABLE:
        raise RuntimeServiceError(
            "invalid_state", f"run status {status or 'unknown'} is not resumable"
        )
    # 승인 레이스 방지 — waiting_approval→queued 전이를 원자 CAS로 거른다.
    # 전이에 성공한 호출부만 job을 enqueue하고, 진 호출부는 409로 거부한다.
    if not storeio.cas_run_status(
        store, run_id, from_status="waiting_approval", to_status="queued"
    ):
        raise RuntimeServiceError("conflict", "run state changed, resume rejected")
    # run.session_id는 관측 agent_sessions.id — job의 session_id 자리는
    # runtime_sessions.id를 기대하므로 역참조해 넘긴다.
    runtime_sid = storeio.resolve_runtime_session_id(store, str(run.get("session_id") or ""))
    storeio.enqueue_runtime_job(
        store,
        organization_id=organization_id,
        run_id=run_id,
        session_id=runtime_sid,
    )
    storeio.record_audit(
        store,
        "runtime_run_resumed",
        organization_id=organization_id,
        actor_type=actor_type,
        actor_id=actor,
        details={"run_id": run_id},
    )
    return {"run_id": run_id, "status": "queued"}
