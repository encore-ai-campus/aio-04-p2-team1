"""spec 012 US5 — agent_definitions.graph JSON 실행 (LangGraph StateGraph).

agent_def["graph"]가 있으면 engine.run_agent_loop이 이 모듈로 위임한다
(additive 경로 — 선형 tool-calling loop 동작은 불변).

graph JSON 형식:
    {
      "entry": "plan",           # 선택 — 기본값은 첫 노드
      "max_iterations": 10,      # 선택 — 기본값은 agent step_budget
      "nodes": [
        {"id": "plan",  "type": "llm", "prompt": "..."},
        {"id": "write", "type": "tool", "tool": "echo", "arguments": {...}},
        {"id": "check", "type": "condition",
         "check": {"field": "answer", "op": "contains", "value": "FAIL"}},
        {"id": "gate",  "type": "approval", "tool": "echo", "arguments": {...}}
      ],
      "edges": [
        {"from": "plan", "to": "check"},
        {"from": "check", "to": "plan", "when": true},
        {"from": "check", "to": "write", "when": false}
      ]
    }

노드 타입:
- llm:       provider.complete_with_tools 1회 — content를 outputs[node]/answer에 기록
- tool:      ToolRegistry 실행 — 승인 필요 tool은 approval 생성 후 대기
- condition: check 평가 → condition_result(bool) — "when" 조건부 엣지가 라우팅
- approval:  승인 게이트 — approvals 행 생성 후 run 대기(waiting_approval)

pause/resume (FR-011 기존 상태 기계 재사용):
- pause: approvals 행(purpose='runtime_tool', operation_id=run_id) 생성,
  scope_snapshot에 재개 정보(node/iterations/tool/arguments/answer) 보관,
  run → waiting_approval. assistant 체크포인트 메시지로 worker resume 감지
  (_run_has_progress)를 보장한다.
- resume: POST /runtime/runs/{id}/resume → worker → engine → run_graph(resume=True):
  최신 approval 행의 decision을 읽고 — approved면 일시정지 노드부터
  그래프를 재빌드해 이어가고, rejected면 cancelled, expired/invalidated면
  failed, 아직 pending이면 waiting_approval을 유지한다.
- 노드 출력 메시지는 runtime_messages에 run_id로 적재된다 — 재개 시
  이 실행의 이력만으로 state가 복원된다(memory_policy와 무관하게 적재:
  재개 정확성이 그래프 실행 계약이다).

비신뢰 경계: tool 결과는 engine과 동일하게 wrap_untrusted/sanitize_untrusted로
감싸 모델 메시지에 넣는다 — 데이터이지 지시가 아니다.

usage/outputs 한계: resume 호출은 그 호출 범위의 usage만 반환하고,
condition이 참조하는 outputs는 재개 지점 이후 갱신분만 유지된다
(answer는 approval scope_snapshot으로 보존된다).
"""

from __future__ import annotations

import json
import logging
from typing import Any

from . import storeio
from .context import model_config
from .graph_nodes import (
    _TERMINAL_STATUSES,
    _TERMINAL_USAGE,
    STATE_DEPENDENCY_CHANNELS,
    _compile,
    _emit,
    _history_messages,
    _persist_msg,
)
from .tools import ToolRegistry

logger = logging.getLogger("agentcenter.runtime.graph")

_NODE_TYPES = ("llm", "tool", "condition", "approval")


class GraphSpecError(ValueError):
    """graph JSON 스펙 검증 실패 — run을 failed로 종단한다."""


# ---- spec 파싱/검증 ----


def parse_graph_spec(agent_def: dict[str, Any]) -> dict[str, Any] | None:
    """agent_def["graph"] → 정규화 dict. 비어 있으면 None, 잘못되면 GraphSpecError."""
    raw = agent_def.get("graph") if isinstance(agent_def, dict) else None
    if raw is None:
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            data = json.loads(text)
        except ValueError as e:
            raise GraphSpecError(f"invalid graph json: {e}") from e
    elif isinstance(raw, dict):
        data = raw
    else:
        raise GraphSpecError(f"graph must be object or json string, got {type(raw).__name__}")
    if not isinstance(data, dict) or not data:
        return None

    nodes = data.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        raise GraphSpecError("graph.nodes must be a non-empty list")
    ids: set[str] = set()
    for n in nodes:
        if not isinstance(n, dict):
            raise GraphSpecError("graph.nodes entries must be objects")
        nid = str(n.get("id") or "")
        ntype = str(n.get("type") or "")
        if not nid:
            raise GraphSpecError("graph node missing id")
        if nid in ids:
            raise GraphSpecError(f"duplicate graph node id: {nid}")
        if ntype not in _NODE_TYPES:
            raise GraphSpecError(f"unknown node type '{ntype}' at node {nid}")
        ids.add(nid)

    edges = data.get("edges") or []
    if not isinstance(edges, list):
        raise GraphSpecError("graph.edges must be a list")
    for e in edges:
        if not isinstance(e, dict):
            raise GraphSpecError("graph.edges entries must be objects")
        src = str(e.get("from") or "")
        dst = str(e.get("to") or "")
        if src not in ids or dst not in ids:
            raise GraphSpecError(f"graph edge references unknown node: {src}->{dst}")
        if "when" in e and not isinstance(e.get("when"), (bool, str)):
            raise GraphSpecError("graph edge 'when' must be bool or string")

    entry = str(data.get("entry") or "") or str(nodes[0].get("id"))
    if entry not in ids:
        raise GraphSpecError(f"graph entry node not found: {entry}")

    raw_max = data.get("max_iterations")
    if raw_max is None:
        try:
            max_iterations = max(1, int(agent_def.get("step_budget") or 10))
        except (TypeError, ValueError):
            max_iterations = 10
    else:
        try:
            max_iterations = int(raw_max)
        except (TypeError, ValueError):
            raise GraphSpecError("graph.max_iterations must be int") from None
        if max_iterations < 1:
            raise GraphSpecError("graph.max_iterations must be >= 1")

    data["nodes"] = nodes
    data["edges"] = edges
    data["entry"] = entry
    data["max_iterations"] = max_iterations
    return data


# ---- 종단 헬퍼 ----


def _fail_run(
    store: Any,
    *,
    org: str,
    run_id: str,
    session_id: str,
    reason: str,
    steps: int = 0,
    usage: dict[str, int] | None = None,
) -> dict[str, Any]:
    seq = storeio.next_event_seq(store, org, run_id)
    _emit(
        store,
        org=org,
        run_id=run_id,
        session_id=session_id,
        seq=seq,
        event_type="runtime.error",
        payload={"message": reason},
    )
    seq += 1
    _emit(
        store,
        org=org,
        run_id=run_id,
        session_id=session_id,
        seq=seq,
        event_type="runtime.state_transition",
        payload={"from": "running", "to": "failed", "reason": reason},
    )
    storeio.update_run_status(store, run_id, "failed")
    return {
        "status": "failed",
        "steps": steps,
        "usage": usage or dict(_TERMINAL_USAGE),
        "error": reason,
    }


def _cancel_run(
    store: Any,
    *,
    org: str,
    run_id: str,
    session_id: str,
    reason: str,
    steps: int = 0,
) -> dict[str, Any]:
    seq = storeio.next_event_seq(store, org, run_id)
    _emit(
        store,
        org=org,
        run_id=run_id,
        session_id=session_id,
        seq=seq,
        event_type="runtime.state_transition",
        payload={"from": "waiting_approval", "to": "cancelled", "reason": reason},
    )
    storeio.update_run_status(store, run_id, "cancelled")
    return {"status": "cancelled", "steps": steps, "usage": dict(_TERMINAL_USAGE), "error": reason}


# ---- 실행 엔트리 ----


def run_graph(
    *,
    store: Any,
    settings: Any,
    provider: Any,
    run_id: str,
    session_id: str,
    agent_def: dict[str, Any],
    task: str = "",
    resume: bool = False,
    actor: str = "",
    granted_scopes: set[str] | None = None,
) -> dict[str, Any]:
    """graph 실행 — engine.run_agent_loop와 동일 시그니처/반환 계약.

    반환: {status, answer?, steps, usage, error?/pending?} — status는
    completed/failed/cancelled/waiting_approval."""
    org = str(agent_def.get("organization_id") or "")
    try:
        spec = parse_graph_spec(agent_def)
    except GraphSpecError as e:
        return _fail_run(
            store, org=org, run_id=run_id, session_id=session_id, reason=f"invalid_graph: {e}"
        )
    if spec is None:
        return _fail_run(
            store,
            org=org,
            run_id=run_id,
            session_id=session_id,
            reason="invalid_graph: empty graph spec",
        )

    registry = ToolRegistry(
        store,
        organization_id=org,
        agent_def=agent_def,
        granted_scopes=granted_scopes,
    )
    model_cfg = model_config(settings, agent_def)
    run_ctx = {
        "run_id": run_id,
        "session_id": session_id,
        "organization_id": org,
        "agent_id": str(agent_def.get("id") or ""),
        "actor": actor,
    }
    seq0 = storeio.next_event_seq(store, org, run_id)
    max_iterations = int(spec["max_iterations"])

    base: dict[str, Any] = {
        "store": store,
        "settings": settings,
        "provider": provider,
        "organization_id": org,
        "run_id": run_id,
        "session_id": session_id,
        "agent_id": str(agent_def.get("id") or ""),
        "actor": actor,
        "registry": registry,
        "model_cfg": model_cfg,
        "run_ctx": run_ctx,
    }

    if resume:
        prepared = _prepare_resume(
            store,
            org=org,
            run_id=run_id,
            session_id=session_id,
            agent_def=agent_def,
            task=task,
            spec=spec,
            base=base,
            seq0=seq0,
        )
        if prepared is not None and "status" in prepared:
            return prepared  # pending/rejected/expired — 상태 전이 완료
        state0 = prepared
        start_node = str(state0.pop("_start_node"))
    else:
        state0, start_node = _initial_state(
            store=store,
            org=org,
            run_id=run_id,
            session_id=session_id,
            agent_def=agent_def,
            task=task,
            spec=spec,
            base=base,
            seq0=seq0,
        )

    # engine 규약 — invoke 전 run을 running으로; 재개 시 waiting_approval→running 전이
    storeio.update_run_status(store, run_id, "running")
    if resume:
        _emit(
            store,
            org=org,
            run_id=run_id,
            session_id=session_id,
            seq=seq0,
            event_type="runtime.state_transition",
            payload={"from": "waiting_approval", "to": "running", "reason": "resumed"},
        )

    final, failed = _invoke_graph(
        store=store,
        org=org,
        run_id=run_id,
        session_id=session_id,
        spec=spec,
        state0=state0,
        start_node=start_node,
        seq0=seq0,
        max_iterations=max_iterations,
    )
    if failed is not None:
        return failed

    return _finalize_graph(
        store=store, org=org, run_id=run_id, session_id=session_id, final=final, seq0=seq0
    )


def _initial_state(
    *,
    store: Any,
    org: str,
    run_id: str,
    session_id: str,
    agent_def: dict[str, Any],
    task: str,
    spec: dict[str, Any],
    base: dict[str, Any],
    seq0: int,
) -> tuple[dict[str, Any], str]:
    """비재개 실행의 초기 state와 시작 노드를 만든다."""
    system = str(agent_def.get("system_prompt") or "")
    messages: list[dict[str, Any]] = []
    if system:
        messages.append({"role": "system", "content": system})
    if task:
        messages.append({"role": "user", "content": task})
        # 그래프 재개 계약 — memory_policy와 무관하게 이력을 적재한다.
        # persist 실패 시 seq0를 error 이벤트가 소비하므로 반환값을 state.seq에 반영
        seq = _persist_msg(
            store,
            org=org,
            session_id=session_id,
            run_id=run_id,
            role="user",
            content=task,
            seq=seq0 - 1,
        )
    else:
        seq = seq0 - 1
    state0 = {
        **base,
        "messages": messages,
        "outputs": {},
        "usage": dict(_TERMINAL_USAGE),
        "iterations": 0,
        # seq0는 첫 이벤트 슬롯 — 노드는 state.seq+1부터 emit하므로 0에서 시작해야
        # 이벤트가 seq0부터 조밀해져 next_event_seq(len+1)와 충돌하지 않는다
        "seq": seq,
        "answer": "",
        "condition_result": None,
        "approval_decision": "",
        "approved_tools": [],
    }
    return state0, str(spec["entry"])


def _invoke_graph(
    *,
    store: Any,
    org: str,
    run_id: str,
    session_id: str,
    spec: dict[str, Any],
    state0: dict[str, Any],
    start_node: str,
    seq0: int,
    max_iterations: int,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """그래프 컴파일·invoke — 실패 시 (None, 종단 결과), 성공 시 (final, None)."""
    try:
        from langgraph.errors import GraphRecursionError

        from .checkpoint import StoreCheckpointSaver

        graph = _compile(
            spec,
            start_node,
            checkpointer=StoreCheckpointSaver(store, exclude=STATE_DEPENDENCY_CHANNELS),
        )
        final = graph.invoke(
            state0,
            config={
                "recursion_limit": max_iterations + 5,
                "configurable": {
                    # 재개 시도마다 thread를 분리 — 재개는 START→정지노드로
                    # 재컴파일되므로 같은 thread면 messages(add)가 중복된다.
                    "thread_id": f"{run_id}:{seq0}",
                    "organization_id": org,
                    "run_id": run_id,
                },
            },
        )
    except GraphRecursionError:
        return None, _fail_run(
            store,
            org=org,
            run_id=run_id,
            session_id=session_id,
            reason="max_iterations_exceeded",
            steps=max_iterations,
        )
    except Exception as e:
        logger.warning("graph invoke failed run=%s: %s", run_id, e)
        return None, _fail_run(
            store,
            org=org,
            run_id=run_id,
            session_id=session_id,
            reason=f"graph_error:{type(e).__name__}: {e}",
        )
    return final, None


def _finalize_graph(
    *,
    store: Any,
    org: str,
    run_id: str,
    session_id: str,
    final: Any,
    seq0: int,
) -> dict[str, Any]:
    """invoke 결과를 run 결과 계약으로 변환하고 종단 상태 전이를 기록한다."""
    final = final if isinstance(final, dict) else {}
    steps = int(final.get("iterations") or 0)
    usage = final.get("usage") if isinstance(final.get("usage"), dict) else dict(_TERMINAL_USAGE)

    if final.get("stop"):
        stop = str(final["stop"])
        if stop == "cancelled":
            return _cancel_run(
                store,
                org=org,
                run_id=run_id,
                session_id=session_id,
                reason="cancelled_during_run",
                steps=steps,
            )
        return {
            "status": stop if stop in _TERMINAL_STATUSES else "failed",
            "steps": steps,
            "usage": usage,
        }

    if final.get("pause_node"):
        node = str(final["pause_node"])
        storeio.update_run_status(store, run_id, "waiting_approval")
        seq = int(final.get("seq") or seq0) + 1
        _emit(
            store,
            org=org,
            run_id=run_id,
            session_id=session_id,
            seq=seq,
            event_type="runtime.state_transition",
            payload={"from": "running", "to": "waiting_approval", "node": node},
        )
        return {
            "status": "waiting_approval",
            "steps": steps,
            "usage": usage,
            "pending": f"approval:{node}",
        }

    if final.get("fail_reason"):
        return _fail_run(
            store,
            org=org,
            run_id=run_id,
            session_id=session_id,
            reason=str(final["fail_reason"]),
            steps=steps,
            usage=usage,
        )

    answer = str(final.get("answer") or "")
    storeio.update_run_status(store, run_id, "completed")
    seq = int(final.get("seq") or seq0) + 1
    _emit(
        store,
        org=org,
        run_id=run_id,
        session_id=session_id,
        seq=seq,
        event_type="runtime.state_transition",
        payload={"from": "running", "to": "completed", "answer": answer[:500]},
    )
    return {"status": "completed", "answer": answer, "steps": steps, "usage": usage}


def _prepare_resume(
    store: Any,
    *,
    org: str,
    run_id: str,
    session_id: str,
    agent_def: dict[str, Any],
    task: str,
    spec: dict[str, Any],
    base: dict[str, Any],
    seq0: int,
) -> dict[str, Any] | None:
    """재개 상태 복원 — approval 결정에 따라 이어가기/종단.

    반환: 재개 state(_start_node 포함) 또는 종단 결과 dict(status 보유)."""
    approvals = storeio.list_run_approvals(store, organization_id=org, run_id=run_id)
    latest = approvals[0] if approvals else None
    scope = storeio.loads_json((latest or {}).get("scope_snapshot"), {})
    if not isinstance(scope, dict):
        scope = {}
    decision = str((latest or {}).get("decision") or "")
    node_id = str(scope.get("node") or "")
    tool = str(scope.get("tool") or "")
    iterations = int(scope.get("iterations") or 0)

    # scope에 node가 없는 레거시 행 — tool 이름으로 정지 노드 매칭
    if not node_id and tool:
        for n in spec["nodes"]:
            if str(n.get("tool") or "") == tool and str(n.get("type")) in ("tool", "approval"):
                node_id = str(n["id"])
                break

    if decision in ("", "pending"):
        storeio.update_run_status(store, run_id, "waiting_approval")
        return {
            "status": "waiting_approval",
            "steps": iterations,
            "usage": dict(_TERMINAL_USAGE),
            "pending": f"approval:{node_id or tool}",
        }
    if decision == "rejected":
        return _cancel_run(
            store,
            org=org,
            run_id=run_id,
            session_id=session_id,
            reason="approval_rejected",
            steps=iterations,
        )
    if decision in ("expired", "invalidated"):
        return _fail_run(
            store,
            org=org,
            run_id=run_id,
            session_id=session_id,
            reason=f"approval_{decision}",
            steps=iterations,
        )
    if decision != "approved":
        return _fail_run(
            store,
            org=org,
            run_id=run_id,
            session_id=session_id,
            reason=f"approval_{decision}",
            steps=iterations,
        )

    # approved — 일시정지 노드부터 재개
    rows = storeio.load_runtime_messages(store, session_id, organization_id=org, limit=1000)
    history = [m for m in rows if str(m.get("run_id") or "") == run_id and not m.get("compacted")]
    messages = _history_messages(history)
    if not messages:
        system = str(agent_def.get("system_prompt") or "")
        if system:
            messages.append({"role": "system", "content": system})
        if task:
            messages.append({"role": "user", "content": task})

    state = {
        **base,
        "messages": messages,
        "outputs": {},
        "usage": dict(_TERMINAL_USAGE),
        # 재개 시 정지 노드가 재실행된다 — 카운터는 재실행분만 남도록 보정
        "iterations": max(0, iterations - 1),
        "seq": seq0,
        "answer": str(scope.get("answer") or ""),
        "condition_result": None,
        "approval_decision": "approved",
        "approved_tools": [tool] if tool else [],
        "_start_node": node_id or str(spec["entry"]),
    }
    return state
