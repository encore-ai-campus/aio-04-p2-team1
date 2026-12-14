"""graph 노드 실행기 — 노드 팩토리·승인 게이트·condition 평가·컴파일.

graph.py가 spec 파싱/실행 진입(run_graph/resume/종단)을 소유하고, 노드 단위
로직과 상태 채널은 이 모듈로 분리했다(동작·이벤트 순서 동일 — 순수 이동).
그래프 스펙 형식과 pause/resume 계약은 graph.py docstring을 참조.
"""

from __future__ import annotations

import json
import logging
import operator
from collections.abc import Hashable
from typing import Annotated, Any, TypedDict

from ..radar.guards import sanitize_untrusted, wrap_untrusted
from . import storeio
from .tools import ToolOutcome, ToolRegistry, tool_needs_approval, validate_arguments

# 로그 출처는 분리 전과 동일하게 유지한다(운영 필터/집계 호환).
logger = logging.getLogger("agentcenter.runtime.graph")

_PAUSE_MARKER_PREFIX = "[approval]"
_TERMINAL_USAGE = {"tokens_in": 0, "tokens_out": 0}
_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})

# 상태에 실려 다니지만 직렬화 대상이 아닌 런타임 의존 객체(채널 키).
# 체크포인터가 스냅샷에서 제외해야 할 목록의 정본이다.
STATE_DEPENDENCY_CHANNELS: tuple[str, ...] = (
    "store",
    "settings",
    "provider",
    "registry",
    "model_cfg",
    "run_ctx",
)


# ---- state 스키마 ----


def _graph_state_schema() -> Any:
    """LangGraph 채널 스키마 — 노드가 읽고 쓰는 키를 모두 선언한다
    (스키마 밖 키는 채널에 잡히지 않는다 — workers/graph.py와 동일 규약)."""

    class GraphState(TypedDict, total=False):
        store: Any
        settings: Any
        provider: Any
        organization_id: Any
        run_id: Any
        session_id: Any
        agent_id: Any
        actor: Any
        registry: Any
        model_cfg: Any
        run_ctx: Any
        messages: Annotated[list, operator.add]
        outputs: Any
        usage: Any
        iterations: Any
        seq: Any
        answer: Any
        condition_result: Any
        pause_node: Any
        fail_reason: Any
        approval_decision: Any
        approved_tools: Any
        stop: Any

    return GraphState


# ---- node 실행 공통 ----


def _emit(
    store: Any,
    *,
    org: str,
    run_id: str,
    session_id: str,
    seq: int,
    event_type: str,
    payload: dict[str, Any],
) -> None:
    storeio.emit_run_event(
        store,
        organization_id=org,
        run_id=run_id,
        session_id=session_id,
        seq=seq,
        event_type=event_type,
        payload=payload,
    )


def _persist_msg(
    store: Any,
    *,
    org: str,
    session_id: str,
    run_id: str,
    role: str,
    content: str,
    seq: int,
) -> int:
    """그래프 상태 체크포인트 — 실패해도 run을 죽이지 않는다(engine._persist와 동일shape).

    `seq`는 마지막으로 소비된 seq. 적재 실패는 seq+1에 runtime.error
    (persist_failed) 이벤트를 남기고 다음 seq를 반환한다."""
    try:
        storeio.append_runtime_message(
            store,
            organization_id=org,
            session_id=session_id,
            run_id=run_id,
            role=role,
            content=content,
        )
        return seq
    except Exception as e:  # pragma: no cover - store 오류는 best-effort
        logger.warning("graph message persist failed run=%s: %s", run_id, e)
        try:
            _emit(
                store,
                org=org,
                run_id=run_id,
                session_id=session_id,
                seq=seq + 1,
                event_type="runtime.error",
                payload={
                    "code": "persist_failed",
                    "message": f"{type(e).__name__}: role={role}",
                },
            )
        except Exception:
            logger.debug("persist failure event emit failed run=%s", run_id, exc_info=True)
            return seq
        return seq + 1


def _history_messages(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """재개용 이력 → provider 메시지. 체크포인트 마커는 제외한다."""
    out: list[dict[str, Any]] = []
    for m in rows:
        role = str(m.get("role") or "")
        content = str(m.get("content") or "")
        if not content or role not in ("system", "user", "assistant"):
            continue
        if role == "assistant" and content.startswith(_PAUSE_MARKER_PREFIX):
            continue
        out.append({"role": role, "content": content})
    return out


def _usage_add(usage: dict[str, Any], step_usage: Any) -> dict[str, Any]:
    def _int(u: Any, *keys: str) -> int:
        if not isinstance(u, dict):
            return 0
        for k in keys:
            if u.get(k) is not None:
                try:
                    return int(u[k])
                except (TypeError, ValueError):
                    return 0
        return 0

    return {
        "tokens_in": int(usage.get("tokens_in") or 0)
        + _int(step_usage, "tokens_in", "input_tokens"),
        "tokens_out": int(usage.get("tokens_out") or 0)
        + _int(step_usage, "tokens_out", "output_tokens"),
    }


# ---- approval 행 (storeio 규약 + graph 재개 정보) ----


def _create_graph_approval(
    store: Any,
    *,
    org: str,
    run_id: str,
    tool: str,
    arguments: dict[str, Any],
    node_id: str,
    iterations: int,
    answer: str,
    actor: str = "",
) -> dict[str, Any]:
    """승인 행 생성 — purpose='runtime_tool', operation_id=run_id 규약 유지
    (storeio.create_approval_request와 동일), scope_snapshot에 재개 정보 추가."""
    scope = {
        "run_id": run_id,
        "tool": tool,
        "arguments": arguments,
        "node": node_id,
        "iterations": int(iterations),
        "answer": str(answer or "")[:2000],
    }
    fn = getattr(store, "create_runtime_approval", None) or getattr(store, "create_approval", None)
    if fn is None:
        return storeio.create_approval_request(
            store,
            organization_id=org,
            run_id=run_id,
            tool_name=tool,
            arguments=arguments,
            actor=actor,
        )
    try:
        row = fn(
            organization_id=org,
            operation_id=run_id,
            purpose="runtime_tool",
            scope_snapshot=scope,
            requested_by=actor,
        )
    except TypeError:
        # 시그니처가 좁은 구현 — storeio 레거시 경로(node/iterations 손실)
        row = storeio.create_approval_request(
            store,
            organization_id=org,
            run_id=run_id,
            tool_name=tool,
            arguments=arguments,
            actor=actor,
        )
    return dict(row or {})


def _find_pending_approval(
    store: Any, *, org: str, run_id: str, tool: str, node_id: str
) -> dict[str, Any] | None:
    """같은 run+tool+node의 pending 승인 재사용 — 재호출 시 중복 행 방지."""
    for row in storeio.list_run_approvals(store, organization_id=org, run_id=run_id):
        if str(row.get("decision") or "") != "pending":
            continue
        scope = storeio.loads_json(row.get("scope_snapshot"), {}) or {}
        if not isinstance(scope, dict):
            continue
        if tool and str(scope.get("tool") or "") != tool:
            continue
        if str(scope.get("node") or "") == node_id:
            return row
    return None


def _execute_approved(
    registry: ToolRegistry, tool_name: str, arguments: dict[str, Any], run_ctx: dict
) -> ToolOutcome:
    """승인 완료된 tool 실행 — registry.execute의 approval 게이트를 우회해야
    하므로 동일 패키지 내부(_scope_allowed/_dispatch)를 사용한다.
    검증/실행 semantics는 execute()와 동일(게이트 제외)."""
    row = registry.get(tool_name)
    if row is None:
        return ToolOutcome(
            ok=False, tool=tool_name, error=f"unknown or not allowed tool: {tool_name}"
        )
    if not registry._scope_allowed(row):
        return ToolOutcome(
            ok=False,
            tool=tool_name,
            error=f"permission denied for scope: {row.get('permission_scope')}",
        )
    schema = storeio.loads_json(row.get("input_schema"), {})
    errors = validate_arguments(schema if isinstance(schema, dict) else {}, arguments)
    if errors:
        return ToolOutcome(ok=False, tool=tool_name, error="; ".join(errors))
    executor = str(row.get("executor") or "")
    try:
        content = registry._dispatch(executor, arguments, row, run_ctx)
    except NotImplementedError:
        return ToolOutcome(ok=False, tool=tool_name, error=f"not_implemented: {executor}")
    except Exception as e:
        logger.warning("graph approved tool %s failed: %s", tool_name, e)
        return ToolOutcome(ok=False, tool=tool_name, error=f"{type(e).__name__}: {e}")
    text = (
        content
        if isinstance(content, str)
        else json.dumps(content, ensure_ascii=False, default=str)
    )
    return ToolOutcome(ok=True, tool=tool_name, content=text)


# ---- condition 평가 ----


def _resolve_field(state: dict[str, Any], field: str) -> Any:
    """check.field 해석 — 'answer'/'iterations' 등 채널, 'outputs.<node>' 중첩 경로."""
    parts = [p for p in str(field).split(".") if p]
    if not parts:
        return None
    cur: Any = state
    if parts[0] == "outputs":
        cur = state.get("outputs") or {}
        parts = parts[1:]
    for p in parts:
        if isinstance(cur, dict):
            cur = cur.get(p)
        elif cur is None:
            return None
        else:
            cur = getattr(cur, p, None)
    return cur


def _eval_check(check: dict[str, Any], state: dict[str, Any]) -> bool:
    op = str(check.get("op") or "exists").strip().lower()
    want = check.get("value")
    actual = _resolve_field(state, str(check.get("field") or ""))
    if op == "exists":
        return actual is not None
    if op == "equals":
        return actual == want
    if op == "not_equals":
        return actual != want
    if op in ("contains", "not_contains"):
        if actual is None:
            hay = ""
        elif isinstance(actual, str):
            hay = actual
        else:
            hay = json.dumps(actual, ensure_ascii=False, default=str)
        hit = str(want) in hay
        return hit if op == "contains" else not hit
    if op in ("gt", "lt"):
        try:
            a = float(actual)
            b = float(want)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return False
        return a > b if op == "gt" else a < b
    return False


def _when_matches(when: Any, result: Any) -> bool:
    if isinstance(when, str):
        want = when.strip().lower() in ("true", "1", "yes", "pass")
    else:
        want = bool(when)
    return want == bool(result)


def _node_start(state: dict[str, Any], max_iterations: int) -> tuple[int, dict[str, Any] | None]:
    """노드 공통 시작 — 카운터 증가 + 상한/cancel 검사.

    반환: (iterations, 조기종료 dict|None) — engine의 매 step cancel
    경합 검사(run 상태 재확인)와 동일 의도."""
    it = int(state.get("iterations") or 0) + 1
    if it > max_iterations:
        return it, {"iterations": it, "fail_reason": "max_iterations_exceeded"}
    if state.get("stop"):
        return it, {"iterations": it}
    status = storeio.get_run_status(state["store"], str(state["run_id"]))
    if status == "cancelled":
        return it, {"iterations": it, "stop": "cancelled"}
    if status in _TERMINAL_STATUSES:
        return it, {"iterations": it, "stop": status}
    return it, None


# ---- 노드 팩토리 ----


def _make_node(cfg: dict[str, Any], max_iterations: int) -> Any:
    ntype = str(cfg.get("type") or "")
    if ntype == "llm":
        fn = _node_llm
    elif ntype == "tool":
        fn = _node_tool
    elif ntype == "condition":
        fn = _node_condition
    else:
        fn = _node_approval
    node_id = str(cfg["id"])

    def node(state: dict[str, Any]) -> dict[str, Any]:
        return fn(state, cfg, node_id, max_iterations)

    return node


def _node_llm(
    state: dict[str, Any], cfg: dict[str, Any], node_id: str, max_iterations: int
) -> dict[str, Any]:
    store = state["store"]
    org = str(state["organization_id"])
    run_id = str(state["run_id"])
    session_id = str(state["session_id"])
    it, early = _node_start(state, max_iterations)
    if early is not None:
        return early

    messages = list(state.get("messages") or [])
    call_messages = list(messages)
    prompt = str(cfg.get("prompt") or "")
    if prompt:
        call_messages.append({"role": "user", "content": prompt})

    seq = int(state.get("seq") or 0)
    seq += 1
    _emit(
        store,
        org=org,
        run_id=run_id,
        session_id=session_id,
        seq=seq,
        event_type="runtime.llm_call",
        payload={
            "node": node_id,
            "model": getattr(state.get("model_cfg"), "model", ""),
            "messages": len(call_messages),
        },
    )
    try:
        result, step_usage = state["provider"].complete_with_tools(
            model=state.get("model_cfg"),
            messages=call_messages,
            tools=None,
            tool_choice="auto",
        )
    except Exception as e:
        seq += 1
        _emit(
            store,
            org=org,
            run_id=run_id,
            session_id=session_id,
            seq=seq,
            event_type="runtime.error",
            payload={"node": node_id, "message": f"{type(e).__name__}: {e}"},
        )
        return {
            "iterations": it,
            "seq": seq,
            "fail_reason": f"llm_error:{type(e).__name__}",
        }

    content = str(getattr(result, "content", "") or "")
    usage = _usage_add(dict(state.get("usage") or _TERMINAL_USAGE), step_usage)
    storeio.record_run_usage(
        store,
        organization_id=org,
        run_id=run_id,
        event_seq=seq,
        tokens_in=int(step_usage.get("tokens_in") or 0) if isinstance(step_usage, dict) else 0,
        tokens_out=int(step_usage.get("tokens_out") or 0) if isinstance(step_usage, dict) else 0,
    )

    content = state["registry"].ground_conversation_answer(content)
    seq += 1
    _emit(store, org=org, run_id=run_id, session_id=session_id, seq=seq,
          event_type="runtime.grounding_check",
          payload=state["registry"].grounding_diagnostics())
    outputs = dict(state.get("outputs") or {})
    outputs[node_id] = content
    msg = {"role": "assistant", "content": content}
    seq = _persist_msg(
        store,
        org=org,
        session_id=session_id,
        run_id=run_id,
        role="assistant",
        content=content,
        seq=seq,
    )
    seq += 1
    _emit(
        store,
        org=org,
        run_id=run_id,
        session_id=session_id,
        seq=seq,
        event_type="runtime.graph_node",
        payload={"node": node_id, "type": "llm", "status": "completed"},
    )
    return {
        "iterations": it,
        "seq": seq,
        "messages": [msg],
        "outputs": outputs,
        "usage": usage,
        "answer": content,
        "condition_result": None,
    }


def _pause_for_approval(
    state: dict[str, Any],
    *,
    node_id: str,
    ntype: str,
    tool: str,
    arguments: dict[str, Any],
    it: int,
    seq: int,
) -> dict[str, Any]:
    """승인 대기 — approvals 행 + 체크포인트 메시지 + pause_node 세팅."""
    store = state["store"]
    org = str(state["organization_id"])
    run_id = str(state["run_id"])
    session_id = str(state["session_id"])
    existing = _find_pending_approval(store, org=org, run_id=run_id, tool=tool, node_id=node_id)
    if existing is None:
        existing = _create_graph_approval(
            store,
            org=org,
            run_id=run_id,
            tool=tool,
            arguments=arguments,
            node_id=node_id,
            iterations=it,
            answer=str(state.get("answer") or ""),
            actor=str(state.get("actor") or ""),
        )
    seq += 1
    _emit(
        store,
        org=org,
        run_id=run_id,
        session_id=session_id,
        seq=seq,
        event_type="runtime.approval_request",
        payload={
            "approval_id": str(existing.get("id") or ""),
            "tool": tool,
            "arguments": arguments,
            "node": node_id,
        },
    )
    # 체크포인트 마커 — worker resume 감지(_run_has_progress) 보장
    marker = f"{_PAUSE_MARKER_PREFIX} node '{node_id}' awaiting approval for {tool or 'gate'}"
    seq = _persist_msg(
        store,
        org=org,
        session_id=session_id,
        run_id=run_id,
        role="assistant",
        content=marker,
        seq=seq,
    )
    seq += 1
    _emit(
        store,
        org=org,
        run_id=run_id,
        session_id=session_id,
        seq=seq,
        event_type="runtime.graph_node",
        payload={"node": node_id, "type": ntype, "status": "paused"},
    )
    return {
        "iterations": it,
        "seq": seq,
        "messages": [{"role": "assistant", "content": marker}],
        "pause_node": node_id,
        "condition_result": None,
    }


def _node_tool(
    state: dict[str, Any], cfg: dict[str, Any], node_id: str, max_iterations: int
) -> dict[str, Any]:
    store = state["store"]
    org = str(state["organization_id"])
    run_id = str(state["run_id"])
    session_id = str(state["session_id"])
    it, early = _node_start(state, max_iterations)
    if early is not None:
        return early

    name = str(cfg.get("tool") or "")
    raw_arguments = cfg.get("arguments")
    arguments = raw_arguments if isinstance(raw_arguments, dict) else {}
    registry: ToolRegistry = state["registry"]
    row = registry.get(name) if name else None
    if row is None:
        return {"iterations": it, "fail_reason": f"unknown_tool:{name}"}

    seq = int(state.get("seq") or 0)
    seq += 1
    _emit(
        store,
        org=org,
        run_id=run_id,
        session_id=session_id,
        seq=seq,
        event_type="runtime.tool_call",
        payload={"node": node_id, "tool": name, "arguments": arguments},
    )

    needs = tool_needs_approval(row)
    approved = name in [str(t) for t in (state.get("approved_tools") or [])]
    if needs and not approved:
        return _pause_for_approval(
            state, node_id=node_id, ntype="tool", tool=name, arguments=arguments, it=it, seq=seq
        )

    run_ctx = state.get("run_ctx") or {}
    approved_exec = approved and needs
    if approved_exec:
        outcome = _execute_approved(registry, name, arguments, run_ctx)
    else:
        outcome = registry.execute(name, arguments, run_ctx=run_ctx)

    tool_usage = getattr(outcome, "usage", {})
    if tool_usage:
        seq += 1
        _emit(
            store, org=org, run_id=run_id, session_id=session_id, seq=seq,
            event_type="runtime.llm_call", payload={
                "node": node_id, "stage": "conversation_rerank",
                "model": getattr(outcome, "usage_model", ""), **tool_usage,
            },
        )
        storeio.record_run_usage(
            store, organization_id=org, run_id=run_id, event_seq=seq,
            tokens_in=int(tool_usage.get("tokens_in") or 0),
            tokens_out=int(tool_usage.get("tokens_out") or 0),
        )
    content = outcome.message_content
    seq += 1
    _emit(
        store,
        org=org,
        run_id=run_id,
        session_id=session_id,
        seq=seq,
        event_type="runtime.tool_result",
        payload={"node": node_id, "tool": name, "ok": outcome.ok, "content": content[:2000]},
    )
    wrapped = wrap_untrusted(
        f"tool:{name}", sanitize_untrusted(registry.model_message_content(content))[:8000]
    )
    seq = _persist_msg(
        store,
        org=org,
        session_id=session_id,
        run_id=run_id,
        role="user",
        content=wrapped,
        seq=seq,
    )
    outputs = dict(state.get("outputs") or {})
    outputs[node_id] = content
    seq += 1
    _emit(
        store,
        org=org,
        run_id=run_id,
        session_id=session_id,
        seq=seq,
        event_type="runtime.graph_node",
        payload={
            "node": node_id,
            "type": "tool",
            "status": "completed" if outcome.ok else "failed",
        },
    )
    result = {
        "iterations": it,
        "seq": seq,
        "messages": [{"role": "user", "content": wrapped}],
        "outputs": outputs,
        "condition_result": None,
    }
    if tool_usage:
        result["usage"] = _usage_add(dict(state.get("usage") or _TERMINAL_USAGE), tool_usage)
    if approved_exec:
        # 승인 소비 — 동일 툴 재호출은 새 승인을 요구한다 (A-F6)
        result["approved_tools"] = []
    return result


def _node_condition(
    state: dict[str, Any], cfg: dict[str, Any], node_id: str, max_iterations: int
) -> dict[str, Any]:
    store = state["store"]
    org = str(state["organization_id"])
    run_id = str(state["run_id"])
    session_id = str(state["session_id"])
    it, early = _node_start(state, max_iterations)
    if early is not None:
        return early

    raw_check = cfg.get("check")
    check = raw_check if isinstance(raw_check, dict) else {}
    result = _eval_check(check, state)
    seq = int(state.get("seq") or 0)
    seq += 1
    _emit(
        store,
        org=org,
        run_id=run_id,
        session_id=session_id,
        seq=seq,
        event_type="runtime.graph_node",
        payload={"node": node_id, "type": "condition", "status": "completed", "result": result},
    )
    outputs = dict(state.get("outputs") or {})
    outputs[node_id] = result
    return {
        "iterations": it,
        "seq": seq,
        "outputs": outputs,
        "condition_result": result,
    }


def _node_approval(
    state: dict[str, Any], cfg: dict[str, Any], node_id: str, max_iterations: int
) -> dict[str, Any]:
    it, early = _node_start(state, max_iterations)
    if early is not None:
        return early
    seq = int(state.get("seq") or 0)

    decision = str(state.get("approval_decision") or "")
    if decision == "approved":
        # resume — 게이트 통과, 결정은 소비, tool 바인딩이 있으면 승인 목록에 유지
        seq += 1
        _emit(
            state["store"],
            org=str(state["organization_id"]),
            run_id=str(state["run_id"]),
            session_id=str(state["session_id"]),
            seq=seq,
            event_type="runtime.graph_node",
            payload={"node": node_id, "type": "approval", "status": "approved"},
        )
        return {"iterations": it, "seq": seq, "condition_result": None, "approval_decision": ""}
    if decision:
        # run_graph이 invoke 전에 rejected/expired를 처리한다 — 방어적 종단
        return {"iterations": it, "fail_reason": f"approval_{decision}"}

    tool = str(cfg.get("tool") or "")
    raw_arguments = cfg.get("arguments")
    arguments = raw_arguments if isinstance(raw_arguments, dict) else {}
    return _pause_for_approval(
        state, node_id=node_id, ntype="approval", tool=tool, arguments=arguments, it=it, seq=seq
    )


# ---- 그래프 컴파일 ----


def _compile(spec: dict[str, Any], start_node: str, checkpointer: Any = None) -> Any:
    from langgraph.graph import END, START, StateGraph

    nodes = spec["nodes"]
    edges_by_from: dict[str, list[dict[str, Any]]] = {}
    for e in spec["edges"]:
        edges_by_from.setdefault(str(e.get("from")), []).append(e)
    max_iterations = int(spec["max_iterations"])

    graph = StateGraph(_graph_state_schema())
    for node_cfg in nodes:
        graph.add_node(str(node_cfg["id"]), _make_node(node_cfg, max_iterations))

    path_map: dict[Hashable, str] = {str(n["id"]): str(n["id"]) for n in nodes}
    path_map[END] = END
    for node_cfg in nodes:
        nid = str(node_cfg["id"])
        outs = edges_by_from.get(nid, [])

        def _router(state: dict[str, Any], _outs: list = outs) -> str:
            if state.get("fail_reason") or state.get("pause_node") or state.get("stop"):
                return END
            for e in _outs:
                when = e.get("when")
                if when is None:
                    return str(e.get("to"))
                if _when_matches(when, state.get("condition_result")):
                    return str(e.get("to"))
            return END

        graph.add_conditional_edges(nid, _router, path_map)
    graph.add_edge(START, start_node)
    return graph.compile(checkpointer=checkpointer)
