"""spec 012 US5 — graph 실행 E2E: conditional 분기/상한 루프/승인
일시정지·재개(approved/rejected/expired)/write tool 게이트/스펙 검증 실패.
실제 Store(SQLite) + FakeAgentProvider — test_e2e.py와 동일 픽스처 규약."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentcenter.llm.provider import FakeAgentProvider
from agentcenter.runtime import service as svc
from agentcenter.runtime import worker
from agentcenter.store.db import Store

ORG = "org-graph"


@pytest.fixture()
def store(tmp_path: Path):
    s = Store(tmp_path / "graph.db")
    yield s
    s.close()


@pytest.fixture()
def settings():
    return SimpleNamespace(
        llm_model="fake-model",
        llm_base_url="http://localhost:9/v1",
        llm_api_key="",
        llm_timeout_seconds=5.0,
    )


def _echo_tool(store: Store, *, side_effect: str = "read") -> dict:
    return svc.create_tool(
        store,
        organization_id=ORG,
        name="echo",
        description="echo back",
        input_schema={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
        executor="builtin:echo",
        permission_scope="runtime:read",
        side_effect=side_effect,
    )


def _agent(store: Store, tools: list[str], graph: dict) -> dict:
    return svc.create_agent_definition(
        store,
        organization_id=ORG,
        name="graph-bot",
        description="",
        system_prompt="Graph agent.",
        model="fake-model",
        tools=tools,
        step_budget=5,
        memory_policy="session",
        graph=graph,
    )


def _run_job(store: Store, run_id: str) -> None:
    worker.handle_runtime_run(store, SimpleNamespace(), {"resource_id": run_id})


def _events(store: Store, run_id: str) -> list[dict]:
    # list_events는 receive_cursor DESC(최신 먼저) — 시간순 어서션에는
    # list_run_events(오래된 순 ASC)가 맞다
    return store.list_run_events(ORG, run_id, limit=200)


def _event_payloads(store: Store, run_id: str, event_type: str) -> list[dict]:
    out = []
    for e in _events(store, run_id):
        if e["type"] == event_type:
            payload = e.get("payload")
            if isinstance(payload, str):
                payload = json.loads(payload or "{}")
            out.append(payload or {})
    return out


def _scope_of(approval: dict) -> dict:
    scope = approval.get("scope_snapshot")
    if isinstance(scope, str):
        scope = json.loads(scope or "{}")
    return scope or {}


# ---- 분기 그래프: gen → check(contains FAIL) → true: gen / false: done ----

_BRANCH_GRAPH = {
    "entry": "gen",
    "max_iterations": 10,
    "nodes": [
        {"id": "gen", "type": "llm", "prompt": "generate"},
        {
            "id": "check",
            "type": "condition",
            "check": {"field": "answer", "op": "contains", "value": "FAIL"},
        },
        {"id": "done", "type": "llm", "prompt": "finalize"},
    ],
    "edges": [
        {"from": "gen", "to": "check"},
        {"from": "check", "to": "gen", "when": True},
        {"from": "check", "to": "done", "when": False},
    ],
}


def test_conditional_branch_loops_until_ok(store: Store, settings, monkeypatch) -> None:
    agent = _agent(store, [], _BRANCH_GRAPH)
    provider = FakeAgentProvider(
        [{"content": "FAIL", "tool_calls": []}, {"content": "ok", "tool_calls": []}]
    )
    monkeypatch.setattr(
        "agentcenter.llm.provider.OpenAICompatAgentProvider",
        lambda *a, **k: provider,
    )
    out = svc.start_run(store, settings, org_id=ORG, agent_id=agent["id"], task="loop")
    run_id = out["run_id"]
    _run_job(store, run_id)

    run = svc.get_run(store, ORG, run_id)
    assert run is not None and run["status"] == "completed"

    # gen 2회(FAIL→ok 루프) + done 1회 = llm 호출 3회
    assert len(provider.calls) == 3
    node_events = _event_payloads(store, run_id, "runtime.graph_node")
    gen_nodes = [p for p in node_events if p.get("node") == "gen"]
    assert len(gen_nodes) == 2
    assert any(p.get("node") == "done" for p in node_events)
    # 조건 노드 결과가 이벤트에 실려 있다
    check_nodes = [p for p in node_events if p.get("node") == "check"]
    assert check_nodes and check_nodes[-1].get("result") is False


def test_max_iterations_bounds_loop(store: Store, settings, monkeypatch) -> None:
    graph = json.loads(json.dumps(_BRANCH_GRAPH))
    graph["max_iterations"] = 3
    agent = _agent(store, [], graph)
    provider = FakeAgentProvider([{"content": "FAIL", "tool_calls": []}])
    monkeypatch.setattr(
        "agentcenter.llm.provider.OpenAICompatAgentProvider",
        lambda *a, **k: provider,
    )
    out = svc.start_run(store, settings, org_id=ORG, agent_id=agent["id"], task="loop")
    run_id = out["run_id"]
    _run_job(store, run_id)

    run = svc.get_run(store, ORG, run_id)
    assert run is not None and run["status"] == "failed"
    errors = _event_payloads(store, run_id, "runtime.error")
    assert any("max_iterations_exceeded" in str(p.get("message", "")) for p in errors)


# ---- 승인 게이트: gen → gate(approval) → done ----

_GATE_GRAPH = {
    "entry": "gen",
    "max_iterations": 10,
    "nodes": [
        {"id": "gen", "type": "llm", "prompt": "think"},
        {"id": "gate", "type": "approval"},
        {"id": "done", "type": "llm", "prompt": "finalize"},
    ],
    "edges": [
        {"from": "gen", "to": "gate"},
        {"from": "gate", "to": "done"},
    ],
}


def _start_gate_run(store: Store, settings, monkeypatch, responses) -> str:
    agent = _agent(store, [], _GATE_GRAPH)
    provider = FakeAgentProvider(responses)
    monkeypatch.setattr(
        "agentcenter.llm.provider.OpenAICompatAgentProvider",
        lambda *a, **k: provider,
    )
    out = svc.start_run(store, settings, org_id=ORG, agent_id=agent["id"], task="gate")
    _run_job(store, out["run_id"])
    return out["run_id"]


def test_approval_gate_pauses_then_resume_completes(store: Store, settings, monkeypatch) -> None:
    run_id = _start_gate_run(
        store,
        settings,
        monkeypatch,
        [{"content": "thinking", "tool_calls": []}, {"content": "final answer", "tool_calls": []}],
    )
    run = svc.get_run(store, ORG, run_id)
    assert run is not None and run["status"] == "waiting_approval"

    approvals = store.list_approvals(ORG, operation_id=run_id)
    assert approvals and approvals[0]["decision"] == "pending"
    assert approvals[0]["purpose"] == "runtime_tool"
    scope = _scope_of(approvals[0])
    assert scope.get("node") == "gate"
    assert int(scope.get("iterations") or 0) >= 1
    assert scope.get("answer") == "thinking"

    # 승인 요청/일시정지 이벤트
    req = _event_payloads(store, run_id, "runtime.approval_request")
    assert req and req[0].get("node") == "gate"
    paused = [
        p
        for p in _event_payloads(store, run_id, "runtime.graph_node")
        if p.get("status") == "paused"
    ]
    assert paused and paused[0].get("node") == "gate"

    store.update_approval_decision(approvals[0]["id"], decision="approved", decided_by="t")
    svc.resume_run(store, ORG, run_id, actor="t")
    _run_job(store, run_id)

    run = svc.get_run(store, ORG, run_id)
    assert run is not None and run["status"] == "completed"
    # 재개 전이 이벤트 waiting_approval → running
    transitions = [
        p
        for p in _event_payloads(store, run_id, "runtime.state_transition")
        if p.get("from") == "waiting_approval"
    ]
    assert any(p.get("to") == "running" for p in transitions)
    assert any(
        p.get("to") == "completed"
        for p in _event_payloads(store, run_id, "runtime.state_transition")
    )


def test_rejected_approval_cancels_run(store: Store, settings, monkeypatch) -> None:
    run_id = _start_gate_run(
        store, settings, monkeypatch, [{"content": "thinking", "tool_calls": []}]
    )
    approvals = store.list_approvals(ORG, operation_id=run_id)
    store.update_approval_decision(approvals[0]["id"], decision="rejected", decided_by="t")
    svc.resume_run(store, ORG, run_id, actor="t")
    _run_job(store, run_id)

    run = svc.get_run(store, ORG, run_id)
    assert run is not None and run["status"] == "cancelled"


def test_expired_approval_fails_run(store: Store, settings, monkeypatch) -> None:
    run_id = _start_gate_run(
        store, settings, monkeypatch, [{"content": "thinking", "tool_calls": []}]
    )
    approvals = store.list_approvals(ORG, operation_id=run_id)
    store.update_approval_decision(approvals[0]["id"], decision="expired", decided_by="t")
    svc.resume_run(store, ORG, run_id, actor="t")
    _run_job(store, run_id)

    run = svc.get_run(store, ORG, run_id)
    assert run is not None and run["status"] == "failed"
    errors = _event_payloads(store, run_id, "runtime.error")
    assert any("approval_expired" in str(p.get("message", "")) for p in errors)


# ---- 두 승인 게이트: gateA 승인 후 gateB는 새 승인 필요 (A-F6 회귀) ----
_TWO_GATE_GRAPH = {
    "entry": "gen",
    "max_iterations": 10,
    "nodes": [
        {"id": "gen", "type": "llm", "prompt": "think"},
        {"id": "gateA", "type": "approval"},
        {"id": "gateB", "type": "approval"},
        {"id": "done", "type": "llm", "prompt": "finalize"},
    ],
    "edges": [
        {"from": "gen", "to": "gateA"},
        {"from": "gateA", "to": "gateB"},
        {"from": "gateB", "to": "done"},
    ],
}


def test_second_approval_gate_requires_fresh_approval(store: Store, settings, monkeypatch) -> None:
    # A-F6: gateA의 승인 결정이 gateB로 새면 안 된다 — gateB는 새 승인을
    # 요구하고 일시정지해야 한다(자동 통과 시 run이 completed로 감).
    agent = _agent(store, [], _TWO_GATE_GRAPH)
    provider = FakeAgentProvider(
        [{"content": "thinking", "tool_calls": []}, {"content": "final", "tool_calls": []}]
    )
    monkeypatch.setattr(
        "agentcenter.llm.provider.OpenAICompatAgentProvider",
        lambda *a, **k: provider,
    )
    out = svc.start_run(store, settings, org_id=ORG, agent_id=agent["id"], task="gates")
    run_id = out["run_id"]
    _run_job(store, run_id)

    run = svc.get_run(store, ORG, run_id)
    assert run is not None and run["status"] == "waiting_approval"
    approvals = store.list_approvals(ORG, operation_id=run_id)
    assert approvals and _scope_of(approvals[0]).get("node") == "gateA"

    store.update_approval_decision(approvals[0]["id"], decision="approved", decided_by="t")
    svc.resume_run(store, ORG, run_id, actor="t")
    _run_job(store, run_id)

    # gateB 도달 — 새 승인 대기 정지, completed 아님
    run = svc.get_run(store, ORG, run_id)
    assert run is not None and run["status"] == "waiting_approval"
    gateB = [
        a
        for a in store.list_approvals(ORG, operation_id=run_id)
        if _scope_of(a).get("node") == "gateB"
    ]
    assert gateB and gateB[0]["decision"] == "pending"


# ---- write tool 노드 게이트: 승인 후 실제 실행 ----

_TOOL_GRAPH = {
    "entry": "act",
    "max_iterations": 10,
    "nodes": [
        {"id": "act", "type": "tool", "tool": "echo", "arguments": {"text": "deploy"}},
        {"id": "done", "type": "llm", "prompt": "finalize"},
    ],
    "edges": [{"from": "act", "to": "done"}],
}


def test_write_tool_node_pauses_then_executes_on_approval(
    store: Store, settings, monkeypatch
) -> None:
    _echo_tool(store, side_effect="write")
    agent = _agent(store, ["echo"], _TOOL_GRAPH)
    provider = FakeAgentProvider([{"content": "final", "tool_calls": []}])
    monkeypatch.setattr(
        "agentcenter.llm.provider.OpenAICompatAgentProvider",
        lambda *a, **k: provider,
    )
    out = svc.start_run(store, settings, org_id=ORG, agent_id=agent["id"], task="deploy")
    run_id = out["run_id"]
    _run_job(store, run_id)

    run = svc.get_run(store, ORG, run_id)
    assert run is not None and run["status"] == "waiting_approval"
    approvals = store.list_approvals(ORG, operation_id=run_id)
    scope = _scope_of(approvals[0])
    assert scope.get("tool") == "echo"
    assert scope.get("node") == "act"
    # 일시정지 시점에는 아직 실행되지 않았다
    assert not [p for p in _event_payloads(store, run_id, "runtime.tool_result")]

    store.update_approval_decision(approvals[0]["id"], decision="approved", decided_by="t")
    svc.resume_run(store, ORG, run_id, actor="t")
    _run_job(store, run_id)

    run = svc.get_run(store, ORG, run_id)
    assert run is not None and run["status"] == "completed"
    results = _event_payloads(store, run_id, "runtime.tool_result")
    assert results and results[0].get("ok") is True
    assert "deploy" in str(results[0].get("content", ""))


# ---- 스펙 검증 실패 ----


def test_invalid_node_type_fails_run(store: Store, settings) -> None:
    graph = {
        "entry": "x",
        "nodes": [{"id": "x", "type": "bogus"}],
        "edges": [],
    }
    agent = _agent(store, [], graph)
    out = svc.start_run(store, settings, org_id=ORG, agent_id=agent["id"], task="x")
    run_id = out["run_id"]
    _run_job(store, run_id)

    run = svc.get_run(store, ORG, run_id)
    assert run is not None and run["status"] == "failed"
    errors = _event_payloads(store, run_id, "runtime.error")
    assert any("invalid_graph" in str(p.get("message", "")) for p in errors)


# ---- 체크포인터: Super-step 스냅샷이 Store에 영속된다 ----


def _checkpoint_rows(store: Store, run_id: str) -> list[dict]:
    # thread_id는 재개 시도별 f"{run_id}:{seq0}" — seq0는 이벤트 슬롯 기반
    # (신규 run은 보통 0/1)이라 후보를 훑어 찾는다.
    for attempt in range(4):
        rows = store.list_runtime_checkpoints(thread_id=f"{run_id}:{attempt}", limit=50)
        if rows:
            return rows
    return []


def test_run_persists_langgraph_checkpoints(store: Store, settings, monkeypatch) -> None:
    agent = _agent(store, [], _BRANCH_GRAPH)
    provider = FakeAgentProvider([{"content": "ok", "tool_calls": []}])
    monkeypatch.setattr(
        "agentcenter.llm.provider.OpenAICompatAgentProvider",
        lambda *a, **k: provider,
    )
    out = svc.start_run(store, settings, org_id=ORG, agent_id=agent["id"], task="cp")
    run_id = out["run_id"]
    _run_job(store, run_id)

    rows = _checkpoint_rows(store, run_id)
    assert rows, "graph 실행이 체크포인트를 남기지 않았다"
    assert all(r["run_id"] == run_id for r in rows)

    from agentcenter.runtime.checkpoint import StoreCheckpointSaver

    saver = StoreCheckpointSaver(store)
    tup = saver.get_tuple({"configurable": {"thread_id": rows[0]["thread_id"]}})
    assert tup is not None
    values = tup.checkpoint["channel_values"]
    assert values.get("answer")
    assert "store" not in values  # 런타임 의존 객체는 직렬화에서 제외
