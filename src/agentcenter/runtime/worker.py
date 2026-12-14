"""runtime_run job 핸들러 — dispatcher가 claim한 job을 engine으로 연결.

jobs 테이블에 payload 컬럼이 없으므로 job.resource_id=run_id만으로
run→agent_session→runtime_session→agent_definition을 역추적하고,
task는 runtime_messages(role='user', run_id=run_id)에서 복원한다.
resume 판정: 해당 run의 메시지에 user task 외 진행분(assistant/tool)이
있으면 재개 모드 — 승인 대기 tool_call 해소 경로로 들어간다.
"""

from __future__ import annotations

import logging
from typing import Any

from ..workers.jobs import register_handler
from . import engine, storeio

logger = logging.getLogger("agentcenter.runtime.worker")

JOB_KIND = storeio.RUNTIME_JOB_KIND

# 단일 챗봇 저장 설정을 맞춘 조직(프로세스당 1회). 저장 설정(프롬프트·도구 목록·도구 행)은 준비
# API나 첫 자동 준비에서만 갱신돼, 재시작해도 코드의 새 프롬프트·새 도구가 반영되지 않았다
# (2026-12-13 확인: 12-12 판 그대로). 실행을 시작할 때 설정을 읽기 전에 한 번 맞춘다.
_ASSISTANT_SYNCED: set[tuple[int, str]] = set()


def _sync_assistant_once(
    store: Any, settings: Any, org: str, agent_def: dict[str, Any]
) -> dict[str, Any]:
    """조직마다 한 번 `ensure_assistant_agent`로 저장 설정을 코드 판에 맞추고 다시 읽는다.

    사용자가 고친 프롬프트는 덮어쓰지 않는다(이전 기본 판 해시와 같을 때만 교체). 맞추지 못해도
    (도구 목록을 직접 바꾼 경우 등) 실행은 저장된 설정 그대로 계속한다. 세션 기록에는 프롬프트가
    저장되지 않으므로 진행 중인 세션은 다음 질문부터 새 설정을 쓴다."""
    key = (id(store), org)
    if key in _ASSISTANT_SYNCED:
        return agent_def
    _ASSISTANT_SYNCED.add(key)
    from .assistant_graph import ensure_assistant_agent

    model = str(getattr(settings, "llm_model", "") or "") or str(agent_def.get("model") or "")
    try:
        ensure_assistant_agent(store, org, model)
    except Exception as e:  # 실행을 막지 않는다 — 다음 프로세스 시작 때 다시 시도
        logger.warning("assistant settings sync skipped org=%s: %s", org, type(e).__name__)
        return agent_def
    return storeio.get_agent_definition(store, str(agent_def.get("id") or "")) or agent_def


def _run_has_progress(
    store: Any, *, organization_id: str, session_id: str, run_id: str
) -> bool:
    """run에 user task 외 메시지(assistant/tool)가 있으면 resume 모드."""
    for m in storeio.load_runtime_messages(
        store, session_id, organization_id=organization_id, limit=1000
    ):
        if str(m.get("run_id") or "") != run_id:
            continue
        if str(m.get("role") or "") in ("assistant", "tool"):
            return True
    return False


def handle_runtime_run(store: Any, settings: Any, job: dict[str, Any]) -> None:
    """(store, settings, claimed job) -> None — jobs.JobHandler 시그니처.

    실패는 예외로 던져 dispatcher의 retry/fencing 계약에 맡긴다 —
    engine 내부의 run 상태 전이(budget/provider error 등)는 engine이
    이미 failed로 기록하므로 여기서 삼키지 않는다."""
    run_id = str(job.get("resource_id") or "")
    if not run_id:
        raise ValueError("runtime_run job missing resource_id(run_id)")

    run = storeio.get_run(store, run_id)
    if run is None:
        logger.warning("runtime_run job for missing run=%s — dropping", run_id)
        return
    org = str(run.get("organization_id") or "")
    status = str(run.get("status") or "")
    if status in {"completed", "failed", "cancelled"}:
        logger.info("runtime_run job skipped — run=%s already %s", run_id, status)
        return

    agent_session_id = str(run.get("session_id") or "")
    runtime_sid = storeio.resolve_runtime_session_id(store, agent_session_id)
    sess = storeio.get_runtime_session(store, runtime_sid) if runtime_sid else None
    if sess is None:
        raise RuntimeError(f"runtime session unresolved for run={run_id}")
    # SV08 — 실행 에이전트는 run이 정한다. 값이 없는 기존 run은 세션의 에이전트로 실행한다.
    agent_def = storeio.get_agent_definition(
        store, str(run.get("runtime_agent_id") or sess.get("agent_id") or "")
    )
    if agent_def is not None and str(agent_def.get("organization_id") or "") != org:
        raise RuntimeError(f"agent definition outside organization for run={run_id}")
    if agent_def is None:
        raise RuntimeError(f"agent definition missing for run={run_id}")

    resume = _run_has_progress(
        store, organization_id=org, session_id=runtime_sid, run_id=run_id
    )
    task = "" if resume else storeio.find_run_task(
        store, organization_id=org, session_id=runtime_sid, run_id=run_id
    )
    if not resume and not task:
        raise RuntimeError(f"runtime run task not found run={run_id}")

    from ..llm.provider import OpenAICompatAgentProvider

    provider = OpenAICompatAgentProvider(settings)
    from .conversation.identity import run_actor

    actor = run_actor(store, org, run_id)
    from .assistant_graph import ASSISTANT_NAME, run_assistant

    if str(agent_def.get("name") or "") == ASSISTANT_NAME:
        # 단일 챗봇 에이전트 — LangGraph 그래프로 실행한다(역할별 도구·검증·교정).
        agent_def = _sync_assistant_once(store, settings, org, agent_def)
        if resume:  # 쓰기 도구가 없어 승인 재개는 없다 — 재시도는 처음부터 다시 실행한다
            task = storeio.find_run_task(
                store, organization_id=org, session_id=runtime_sid, run_id=run_id
            )
        result = run_assistant(
            store=store,
            settings=settings,
            provider=provider,
            run_id=run_id,
            session_id=runtime_sid,
            agent_def=agent_def,
            task=task,
            actor=actor,
            resume=resume,
        )
        logger.info(
            "assistant run finished run=%s status=%s steps=%s",
            run_id, result.get("status"), result.get("steps"),
        )
        return

    result = engine.run_agent_loop(
        store=store,
        settings=settings,
        provider=provider,
        run_id=run_id,
        session_id=runtime_sid,
        agent_def=agent_def,
        task=task,
        resume=resume,
        actor=actor,
    )
    logger.info(
        "runtime_run finished run=%s status=%s steps=%s",
        run_id, result.get("status"), result.get("steps"),
    )


register_handler(JOB_KIND, handle_runtime_run)
