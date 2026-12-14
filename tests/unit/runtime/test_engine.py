"""US1 engine 단위 테스트 — FakeProvider canned 응답 + 인메모리 fake store.

runtime_domain storeio 백엔드가 아직 병렬 개발 중이므로 storeio가 기대하는
메서드만 구현한 FakeStore를 사용한다 — 실제 Store 없이 결정적으로 검증.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from agentcenter.config import Settings
from agentcenter.runtime import engine

ORG = "org-1"


def _tool_result(content: str = "", tool_calls: list | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        content=content,
        tool_calls=tool_calls or [],
        raw_message={"role": "assistant"},
    )


def _call(name: str, arguments: Any, call_id: str = "c1") -> SimpleNamespace:
    return SimpleNamespace(id=call_id, name=name, arguments=arguments)


class FakeProvider:
    """complete_with_tools canned 시퀀스 — 소진 시 마지막 응답 반복."""

    def __init__(self, responses: list[Any], *, on_call=None) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []
        self._on_call = on_call

    def complete_with_tools(self, *, model, messages, tools=None, tool_choice="auto"):
        self.calls.append({"messages": messages, "tools": tools})
        if self._on_call:
            self._on_call(len(self.calls))
        idx = min(len(self.calls) - 1, len(self._responses) - 1)
        res = self._responses[idx]
        usage = {"tokens_in": 10, "tokens_out": 5}
        if isinstance(res, tuple):
            return res[0], res[1] if len(res) > 1 else usage
        return res, usage


class FakeStore:
    """storeio가 호출하는 최소 store duck-type."""

    def __init__(self, tools: list[dict[str, Any]] | None = None) -> None:
        self.tools = tools or []
        self.events: list[dict[str, Any]] = []
        self.messages: list[dict[str, Any]] = []
        self.approvals: list[dict[str, Any]] = []
        self.runs: dict[str, dict[str, Any]] = {}
        self.jobs: list[dict[str, Any]] = []
        self._seq = 0

    # tools
    def list_runtime_tools(self, *, organization_id: str, **_kw):
        return [t for t in self.tools if t.get("organization_id", ORG) == organization_id]

    # sessions/messages
    def create_runtime_session(self, *, organization_id, agent_id, title=""):
        return {"id": "sess-1", "organization_id": organization_id, "agent_id": agent_id}

    def get_runtime_session(self, session_id):
        return {"id": session_id, "organization_id": ORG}

    def append_runtime_message(self, *, session_id, run_id="", role, content="",
                               tool_calls=None, tool_call_id="", **_kw):
        self._seq += 1
        row = {
            "id": f"m{self._seq}", "session_id": session_id, "run_id": run_id,
            "seq": self._seq, "role": role, "content": content,
            "tool_calls": tool_calls or [], "tool_call_id": tool_call_id,
            "compacted": False,
        }
        self.messages.append(row)
        return row

    def load_runtime_messages(self, session_id, *, limit=100, **_kw):
        return [m for m in self.messages if m["session_id"] == session_id][:limit]

    # runs
    def get_run(self, run_id):
        return self.runs.get(run_id)

    def update_run_status(self, run_id, status):
        row = self.runs.setdefault(run_id, {"id": run_id})
        row["status"] = status
        return row

    def update_run_projection(self, run_id, *, status=None, **_kw):
        return self.update_run_status(run_id, status) if status else self.runs.get(run_id)

    def create_runtime_run(self, *, organization_id, agent_id, session_id, task, actor=""):
        rid = f"run-{len(self.runs) + 1}"
        self.runs[rid] = {
            "id": rid, "run_id": rid, "organization_id": organization_id,
            "agent_id": agent_id, "session_id": session_id, "status": "queued",
        }
        self.jobs.append({"kind": "runtime_run", "resource_id": rid})
        return self.runs[rid]

    def create_job(self, kind, *, organization_id="", resource_id="", **_kw):
        job = {"id": f"job-{len(self.jobs) + 1}", "kind": kind, "resource_id": resource_id}
        self.jobs.append(job)
        return job

    # approvals
    def create_approval(self, **kwargs):
        row = {"id": f"appr-{len(self.approvals) + 1}", **kwargs}
        self.approvals.append(row)
        return row

    def list_approvals(self, *, organization_id="", operation_id="", **_kw):
        rows = [a for a in self.approvals
                if str(a.get("operation_id") or "") == str(operation_id)]
        return list(reversed(rows))  # newest first — mirrors ORDER BY created_at DESC

    # events
    def insert_event(self, **kwargs):
        row = {"id": f"ev-{len(self.events) + 1}", **kwargs}
        self.events.append(row)
        return row

    def list_events(self, organization_id, *, run_id="", **_kw):
        return [e for e in self.events if e.get("run_id") == run_id]

    def list_run_events(self, organization_id, run_id, *, limit=200):
        return self.list_events(organization_id, run_id=run_id)

    def audit(self, *args, **kwargs):
        return "audit-1"


def _echo_tool(**over) -> dict[str, Any]:
    row = {
        "id": "tool-echo", "organization_id": ORG, "name": "echo",
        "description": "echo args", "input_schema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
        "executor": "builtin:echo", "permission_scope": "runtime:read",
        "requires_approval": False, "side_effect": "read", "enabled": True,
    }
    row.update(over)
    return row


def _agent_def(**over) -> dict[str, Any]:
    row = {
        "id": "agent-1", "organization_id": ORG, "name": "a",
        "system_prompt": "You are a test agent.", "model": "fake-model",
        "tools": ["echo"], "step_budget": 5, "memory_policy": "none",
        "enabled": True, "version": 1,
    }
    row.update(over)
    return row


def _settings() -> Settings:
    return Settings(mode="debug", llm_model="fake-model", llm_base_url="http://x")


def _run(store, provider, agent_def=None, task="do it", session_id="sess-1", run_id="run-1"):
    store.runs.setdefault(run_id, {"id": run_id, "status": "queued"})
    return engine.run_agent_loop(
        store=store, settings=_settings(), provider=provider,
        run_id=run_id, session_id=session_id,
        agent_def=agent_def or _agent_def(), task=task,
    )


def test_nested_rerank_usage_is_included_in_run_total(monkeypatch) -> None:
    original = engine.ToolRegistry.execute

    def execute(self, *args, **kwargs):
        outcome = original(self, *args, **kwargs)
        outcome.usage = {"tokens_in": 7, "tokens_out": 3}
        outcome.usage_model = "synthetic-reranker"
        return outcome

    monkeypatch.setattr(engine.ToolRegistry, "execute", execute)
    store = FakeStore([_echo_tool()])
    provider = FakeProvider([
        _tool_result(tool_calls=[_call("echo", {"text": "hi"})]),
        _tool_result(content="done"),
    ])
    result = _run(store, provider)
    assert result["usage"] == {"tokens_in": 27, "tokens_out": 13}
    payloads = [
        json.loads(event["payload"]) if isinstance(event["payload"], str) else event["payload"]
        for event in store.events if event["type"] == "runtime.llm_call"
    ]
    assert any(p.get("stage") == "conversation_rerank" for p in payloads)


def test_happy_path_tool_loop() -> None:
    store = FakeStore([_echo_tool()])
    provider = FakeProvider([
        _tool_result(tool_calls=[_call("echo", {"text": "hi"})]),
        _tool_result(content="done"),
    ])
    out = _run(store, provider)
    assert out["status"] == "completed"
    assert out["answer"] == "done"
    assert out["steps"] == 2
    types = [e["type"] for e in store.events]
    assert types == [
        "runtime.llm_call", "runtime.tool_call", "runtime.tool_result",
        "runtime.llm_call", "runtime.state_transition",
    ]
    assert store.events[0]["event_id"] == "run-1:1"
    assert store.events[0]["connector_id"] == "runtime"
    # tool 메시지가 untrusted 래핑되어 두 번째 호출에 들어갔다
    second_msgs = provider.calls[1]["messages"]
    assert any(m.get("role") == "tool" and "untrusted_source" in m.get("content", "")
               for m in second_msgs)


def test_budget_exceeded() -> None:
    store = FakeStore([_echo_tool()])
    provider = FakeProvider([_tool_result(tool_calls=[_call("echo", {"text": "x"})])])
    out = _run(store, provider, agent_def=_agent_def(step_budget=2))
    assert out["status"] == "failed"
    assert out["error"] == "budget_exceeded"
    assert store.runs["run-1"]["status"] == "failed"
    assert any(e["type"] == "runtime.error" and '"budget_exceeded"' in e["payload"]
               for e in store.events)


def test_malformed_tool_arguments_feed_back() -> None:
    store = FakeStore([_echo_tool()])
    provider = FakeProvider([
        _tool_result(tool_calls=[_call("echo", "not-a-dict")]),
        _tool_result(content="recovered"),
    ])
    out = _run(store, provider)
    assert out["status"] == "completed"
    tool_result_events = [e for e in store.events if e["type"] == "runtime.tool_result"]
    assert tool_result_events and '"ok": false' in tool_result_events[0]["payload"]


def test_tool_exception_returns_error_to_model() -> None:
    store = FakeStore([_echo_tool(
        name="search", executor="builtin:nonexistent",
        input_schema={"type": "object", "properties": {}},
    )])
    provider = FakeProvider([
        _tool_result(tool_calls=[_call("search", {"q": "x"})]),
        _tool_result(content="no data"),
    ])
    agent = _agent_def(tools=["search"])
    out = _run(store, provider, agent_def=agent)
    assert out["status"] == "completed"
    tr = [e for e in store.events if e["type"] == "runtime.tool_result"][0]
    assert '"ok": false' in tr["payload"] and "unknown builtin executor" in tr["payload"]


def test_approval_needed_pauses_run() -> None:
    store = FakeStore([_echo_tool(requires_approval=True)])
    provider = FakeProvider([_tool_result(tool_calls=[_call("echo", {"text": "hi"})])])
    out = _run(store, provider)
    assert out["status"] == "waiting_approval"
    assert out["approval_id"] == "appr-1"
    assert store.runs["run-1"]["status"] == "waiting_approval"
    assert store.approvals and store.approvals[0]["purpose"] == "runtime_tool"
    types = [e["type"] for e in store.events]
    assert "runtime.approval_request" in types
    assert "runtime.tool_result" in types


def test_json_fallback_tool_call() -> None:
    store = FakeStore([_echo_tool()])
    provider = FakeProvider([
        _tool_result(content='{"tool": "echo", "arguments": {"text": "fb"}}'),
        _tool_result(content="ok"),
    ])
    out = _run(store, provider)
    assert out["status"] == "completed"
    tool_msgs = [m for m in provider.calls[1]["messages"] if m.get("role") == "tool"]
    assert tool_msgs, "JSON fallback should have produced a tool result message"


def test_cancel_mid_run() -> None:
    store = FakeStore([_echo_tool()])

    def cancel_after_first(_n: int) -> None:
        store.runs["run-1"]["status"] = "cancelled"

    provider = FakeProvider(
        [_tool_result(tool_calls=[_call("echo", {"text": "x"})])],
        on_call=cancel_after_first,
    )
    out = _run(store, provider, agent_def=_agent_def(step_budget=5))
    assert out["status"] == "cancelled"
    assert out["steps"] == 1


def test_memory_policy_session_loads_and_persists() -> None:
    store = FakeStore([_echo_tool()])
    store.messages.append({
        "id": "m0", "session_id": "sess-1", "run_id": "run-0", "seq": 1,
        "role": "user", "content": "earlier question", "tool_calls": [],
        "tool_call_id": "", "compacted": False,
    })
    provider = FakeProvider([_tool_result(content="answered")])
    out = _run(store, provider, agent_def=_agent_def(memory_policy="session"))
    assert out["status"] == "completed"
    first_msgs = provider.calls[0]["messages"]
    assert any(m.get("content") == "earlier question" for m in first_msgs)
    roles = [m["role"] for m in store.messages]
    assert "user" in roles and "assistant" in roles


def test_provider_error_marks_failed() -> None:
    class Boom:
        def complete_with_tools(self, **_kw):
            raise RuntimeError("boom")

    store = FakeStore([_echo_tool()])
    out = _run(store, Boom())
    assert out["status"] == "failed"
    assert store.runs["run-1"]["status"] == "failed"
    assert any(e["type"] == "runtime.error" for e in store.events)


def test_events_are_json_payloads() -> None:
    store = FakeStore([_echo_tool()])
    provider = FakeProvider([_tool_result(content="x")])
    _run(store, provider)
    for e in store.events:
        assert e["type"].startswith("runtime.")
        json.loads(e["payload"])  # 직렬화 가능해야 함


def test_resume_matches_approval_by_tool_and_arguments() -> None:
    # A-F1+F3 — approval rows must be matched by (tool, arguments), not tool name alone.
    store = FakeStore([_echo_tool()])
    store.runs["run-1"] = {"id": "run-1", "status": "waiting_approval"}
    store.messages.append({
        "id": "m0", "session_id": "sess-1", "run_id": "run-1", "seq": 1,
        "role": "assistant", "content": "",
        "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "echo", "arguments": json.dumps({"text": "new"})}},
            {"id": "c2", "type": "function",
             "function": {"name": "echo", "arguments": json.dumps({"text": "old"})}},
        ],
        "tool_call_id": "", "compacted": False,
    })
    store.approvals.append({
        "id": "appr-1", "operation_id": "run-1", "decision": "rejected",
        "scope_snapshot": {"tool": "echo", "arguments": {"text": "old"}, "run_id": "run-1"},
    })
    store.approvals.append({
        "id": "appr-2", "operation_id": "run-1", "decision": "approved",
        "scope_snapshot": {"tool": "echo", "arguments": {"text": "new"}, "run_id": "run-1"},
    })
    provider = FakeProvider([_tool_result(content="done")])
    out = engine.run_agent_loop(
        store=store, settings=_settings(), provider=provider,
        run_id="run-1", session_id="sess-1",
        agent_def=_agent_def(), task="do it", resume=True,
    )
    assert out["status"] == "completed"
    tr = [json.loads(e["payload"]) for e in store.events
          if e["type"] == "runtime.tool_result"]
    approved = [p for p in tr if p.get("approval_id") == "appr-2"]
    assert approved and approved[0].get("ok") is True
    rejected = [p for p in tr if p.get("approval_id") == "appr-1"]
    assert rejected and rejected[0].get("ok") is False


def test_resume_self_heals_missing_approval_row() -> None:
    # A-F2 — missing approval row must be self-healed (recreated), not silently pass.
    store = FakeStore([_echo_tool()])
    store.runs["run-1"] = {"id": "run-1", "status": "waiting_approval"}
    store.messages.append({
        "id": "m0", "session_id": "sess-1", "run_id": "run-1", "seq": 1,
        "role": "assistant", "content": "",
        "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "echo", "arguments": json.dumps({"text": "hi"})}},
        ],
        "tool_call_id": "", "compacted": False,
    })
    provider = FakeProvider([_tool_result(content="done")])
    out = engine.run_agent_loop(
        store=store, settings=_settings(), provider=provider,
        run_id="run-1", session_id="sess-1",
        agent_def=_agent_def(), task="do it", resume=True,
    )
    assert out["status"] == "waiting_approval"
    assert store.approvals, "self-heal should create an approval row"
    assert store.approvals[0].get("scope_snapshot", {}).get("tool") == "echo"


def test_approval_creation_failure_marks_run_failed() -> None:
    # A-F4 — approval creation failure must fail the run, not continue pseudo-approved.
    class BoomStore(FakeStore):
        def create_approval(self, **kwargs):
            raise RuntimeError("approval store down")

    store = BoomStore([_echo_tool(requires_approval=True)])
    provider = FakeProvider([_tool_result(tool_calls=[_call("echo", {"text": "hi"})])])
    out = _run(store, provider)
    assert out["status"] == "failed"
    assert store.runs["run-1"]["status"] == "failed"
    assert "approval_request_failed" in out.get("error", "")


def test_memory_policy_none_still_persists_run_messages() -> None:
    # A-F5 — assistant/tool/final messages persist as run audit even with policy=none.
    store = FakeStore([_echo_tool()])
    provider = FakeProvider([
        _tool_result(tool_calls=[_call("echo", {"text": "hi"})]),
        _tool_result(content="done"),
    ])
    out = _run(store, provider)  # default _agent_def() = memory_policy="none"
    assert out["status"] == "completed"
    roles = [m["role"] for m in store.messages]
    assert "tool" in roles, "tool result should be persisted even with policy=none"
    assert "assistant" in roles, "assistant message should be persisted even with policy=none"


def test_resume_loads_history_beyond_default_limit() -> None:
    # A-F9 — default limit=100 truncates recent pending tool_call; limit=1000 loads it.
    store = FakeStore([_echo_tool()])
    store.runs["run-1"] = {"id": "run-1", "status": "waiting_approval"}
    for i in range(1, 121):
        store.messages.append({
            "id": f"m{i}", "session_id": "sess-1", "run_id": "run-0", "seq": i,
            "role": "user", "content": f"old-{i}", "tool_calls": [],
            "tool_call_id": "", "compacted": False,
        })
    store.messages.append({
        "id": "m121", "session_id": "sess-1", "run_id": "run-1", "seq": 121,
        "role": "assistant", "content": "",
        "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "echo", "arguments": json.dumps({"text": "recent"})}},
        ],
        "tool_call_id": "", "compacted": False,
    })
    store.approvals.append({
        "id": "appr-1", "operation_id": "run-1", "decision": "approved",
        "scope_snapshot": {"tool": "echo", "arguments": {"text": "recent"}, "run_id": "run-1"},
    })
    provider = FakeProvider([_tool_result(content="done")])
    engine.run_agent_loop(
        store=store, settings=_settings(), provider=provider,
        run_id="run-1", session_id="sess-1",
        agent_def=_agent_def(), task="do it", resume=True,
    )
    tr = [json.loads(e["payload"]) for e in store.events
          if e["type"] == "runtime.tool_result"]
    msg = "pending tool_call beyond default limit should be resolved on resume"
    assert any(p.get("approval_id") == "appr-1" for p in tr), msg


def test_persist_failure_emits_runtime_error_event() -> None:
    # spec 013 US1-6 — message 적재 실패는 run을 죽이지 않되 runtime.error
    # 이벤트로 run 기록에 남아야 한다(이전엔 warning 로그만 남고 묻혔다).
    class _FailStore(FakeStore):
        def append_runtime_message(self, **kwargs):
            raise RuntimeError("db gone")

    store = _FailStore([_echo_tool()])
    provider = FakeProvider([_tool_result(content="final answer")])
    out = _run(store, provider)
    assert out["status"] == "completed"
    errors = [
        e for e in store.events
        if e["type"] == "runtime.error"
        and "persist_failed" in str(e.get("payload") or "")
    ]
    assert errors, "persist failure must be recorded as a runtime.error event"
