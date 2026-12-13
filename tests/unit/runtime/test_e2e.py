"""spec 012 — runtime E2E: service → storeio → worker handler → engine →
observability/events, 실제 Store(SQLite) + FakeAgentProvider."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from agentcenter.llm.provider import FakeAgentProvider
from agentcenter.runtime import service as svc
from agentcenter.runtime import worker
from agentcenter.store.db import Store

ORG = "org-e2e"


@pytest.fixture()
def store(tmp_path: Path):
    s = Store(tmp_path / "e2e.db")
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


def _agent(store: Store, tools: list[str]) -> dict:
    return svc.create_agent_definition(
        store,
        organization_id=ORG,
        name="bot",
        description="",
        system_prompt="Use tools to answer.",
        model="fake-model",
        tools=tools,
        step_budget=5,
        memory_policy="session",
        graph=None,
    )


def _run_job(store: Store, run_id: str) -> None:
    worker.handle_runtime_run(store, SimpleNamespace(), {"resource_id": run_id})


def test_run_completes_with_tool_call(store: Store, settings, monkeypatch) -> None:
    _echo_tool(store)
    agent = _agent(store, ["echo"])
    provider = FakeAgentProvider(
        [
            {"content": "", "tool_calls": [
                {"id": "c1", "name": "echo", "arguments": {"text": "hi"}}
            ]},
            {"content": "done: hi", "tool_calls": []},
        ]
    )
    monkeypatch.setattr(
        "agentcenter.llm.provider.OpenAICompatAgentProvider",
        lambda *a, **k: provider,
    )

    out = svc.start_run(
        store, settings, org_id=ORG, agent_id=agent["id"], task="echo hi"
    )
    run_id = out["run_id"]
    _run_job(store, run_id)

    run = svc.get_run(store, ORG, run_id)
    assert run is not None and run["status"] == "completed"
    assert run["origin"] == "runtime"

    events = [
        e for e in store.list_events(ORG, run_id=run_id)
    ]
    types = [e["type"] for e in events]
    assert "runtime.llm_call" in types
    assert "runtime.tool_call" in types
    assert "runtime.tool_result" in types
    assert types[-1] == "runtime.state_transition" or "runtime.state_transition" in types

    msgs = svc.list_session_messages(store, ORG, out["session_id"], limit=100)
    roles = [m["role"] for m in msgs]
    assert "user" in roles and "assistant" in roles and "tool" in roles


def test_budget_exceeded_fails(store: Store, settings, monkeypatch) -> None:
    _echo_tool(store)
    agent = _agent(store, ["echo"])
    # 매번 tool_call만 요구 — budget=1로 즉시 소진
    agent = svc.update_agent_definition(
        store, ORG, agent["id"], step_budget=1
    )
    provider = FakeAgentProvider(
        [{"content": "", "tool_calls": [
            {"id": "c1", "name": "echo", "arguments": {"text": "x"}}
        ]}]
    )
    monkeypatch.setattr(
        "agentcenter.llm.provider.OpenAICompatAgentProvider",
        lambda *a, **k: provider,
    )
    out = svc.start_run(
        store, settings, org_id=ORG, agent_id=agent["id"], task="loop"
    )
    _run_job(store, out["run_id"])
    run = svc.get_run(store, ORG, out["run_id"])
    # budget=1: step1이 tool_call → 실행 후 loop 종료 조건 재평가 → step2 진입 전
    # while steps<budget 이므로 1 step만 실행되고 budget_exceeded → failed
    assert run is not None and run["status"] == "failed"


def test_write_tool_pauses_for_approval_then_resumes(
    store: Store, settings, monkeypatch
) -> None:
    _echo_tool(store, side_effect="write")
    agent = _agent(store, ["echo"])
    provider = FakeAgentProvider(
        [
            {"content": "", "tool_calls": [
                {"id": "c1", "name": "echo", "arguments": {"text": "hi"}}
            ]},
            {"content": "approved result used", "tool_calls": []},
        ]
    )
    monkeypatch.setattr(
        "agentcenter.llm.provider.OpenAICompatAgentProvider",
        lambda *a, **k: provider,
    )
    out = svc.start_run(
        store, settings, org_id=ORG, agent_id=agent["id"], task="write hi"
    )
    run_id = out["run_id"]
    _run_job(store, run_id)

    run = svc.get_run(store, ORG, run_id)
    assert run is not None and run["status"] == "waiting_approval"

    approvals = store.list_approvals(ORG, operation_id=run_id)
    assert approvals and approvals[0]["decision"] == "pending"
    assert approvals[0]["purpose"] == "runtime_tool"

    # 승인 결정 → resume → 두 번째 provider 응답으로 완료
    store.update_approval_decision(
        approvals[0]["id"], decision="approved", decided_by="tester"
    )
    svc.resume_run(store, ORG, run_id, actor="tester")
    _run_job(store, run_id)

    run = svc.get_run(store, ORG, run_id)
    assert run is not None and run["status"] == "completed"


def test_rejected_approval_feeds_back_to_model(
    store: Store, settings, monkeypatch
) -> None:
    _echo_tool(store, side_effect="write")
    agent = _agent(store, ["echo"])
    provider = FakeAgentProvider(
        [
            {"content": "", "tool_calls": [
                {"id": "c1", "name": "echo", "arguments": {"text": "hi"}}
            ]},
            {"content": "understood, cannot do that", "tool_calls": []},
        ]
    )
    monkeypatch.setattr(
        "agentcenter.llm.provider.OpenAICompatAgentProvider",
        lambda *a, **k: provider,
    )
    out = svc.start_run(
        store, settings, org_id=ORG, agent_id=agent["id"], task="write hi"
    )
    run_id = out["run_id"]
    _run_job(store, run_id)
    approvals = store.list_approvals(ORG, operation_id=run_id)
    store.update_approval_decision(
        approvals[0]["id"], decision="rejected", decided_by="tester"
    )
    svc.resume_run(store, ORG, run_id, actor="tester")
    _run_job(store, run_id)
    run = svc.get_run(store, ORG, run_id)
    assert run is not None and run["status"] == "completed"


def test_cancel_mid_run(store: Store, settings) -> None:
    _echo_tool(store)
    agent = _agent(store, ["echo"])
    # provider가 tool_call만 반복 — cancel 후 다음 step에서 중단 확인은
    # engine의 step 시작 전 status 체크로 검증(engine 단위 테스트가 커버).
    # 여기선 cancel API 계약만 확인.
    out = svc.start_run(
        store, settings, org_id=ORG, agent_id=agent["id"], task="x"
    )
    res = svc.cancel_run(store, ORG, out["run_id"], actor="t")
    assert res["status"] == "cancelled"
    res2 = svc.cancel_run(store, ORG, out["run_id"], actor="t")
    assert res2["changed"] is False  # 멱등


def test_start_run_rolls_back_run_when_job_creation_fails(
    store: Store, settings, monkeypatch
) -> None:
    """spec 013 T001 — run+job 생성은 단일 트랜잭션. job INSERT 실패 시
    run 행이 고아로 남으면 안 된다(이전엔 각 store 호출이 별도 tx였다)."""
    agent = _agent(store, [])

    def _boom(*_a, **_k):
        raise RuntimeError("job insert failed")

    monkeypatch.setattr(store, "create_job", _boom)
    with pytest.raises(RuntimeError, match="job insert failed"):
        svc.start_run(
            store, settings, org_id=ORG, agent_id=agent["id"], task="x"
        )
    assert store.list_runs(ORG) == []


def _named_agent(store: Store, name: str, prompt: str, model: str) -> dict:
    return svc.create_agent_definition(
        store, organization_id=ORG, name=name, description="", system_prompt=prompt,
        model=model, tools=[], step_budget=3, memory_policy="session", graph=None,
    )  # fmt: skip


def _system_text(provider: FakeAgentProvider, call: int) -> str:
    msgs = provider.calls[call]["messages"]
    return " ".join(str(m.get("content") or "") for m in msgs if m.get("role") == "system")


def test_run_executes_with_its_own_agent_in_existing_session(
    store: Store, settings, monkeypatch
) -> None:
    """SV08-V01·V02 — 같은 세션에 다른 agent_id로 보낸 run은 그 에이전트로 실행된다."""
    a = _named_agent(store, "agent-a", "PROMPT-A", "model-a")
    b = _named_agent(store, "agent-b", "PROMPT-B", "model-b")
    provider = FakeAgentProvider([{"content": "ok", "tool_calls": []}])
    monkeypatch.setattr(
        "agentcenter.llm.provider.OpenAICompatAgentProvider", lambda *x, **k: provider
    )
    first = svc.start_run(store, settings, org_id=ORG, agent_id=a["id"], task="q1")
    _run_job(store, first["run_id"])
    second = svc.start_run(
        store, settings, org_id=ORG, agent_id=b["id"], task="q2", session_id=first["session_id"]
    )
    _run_job(store, second["run_id"])

    assert second["session_id"] == first["session_id"]  # 같은 대화 맥락
    assert "PROMPT-A" in _system_text(provider, 0)
    assert "PROMPT-B" in _system_text(provider, 1)
    assert "PROMPT-A" not in _system_text(provider, 1)
    run2 = svc.get_run(store, ORG, second["run_id"])
    assert run2 is not None and run2["runtime_agent_id"] == b["id"]
    # 모델은 에이전트 저장값이 아니라 환경변수 모델을 따른다(1212-LG14).
    assert run2["requested_model"] == "fake-model"
    # 두 번째 run에서도 첫 질문 이력은 이어받는다
    assert any("q1" in str(m.get("content")) for m in provider.calls[1]["messages"])


def test_legacy_run_without_agent_falls_back_to_session_agent(
    store: Store, settings, monkeypatch
) -> None:
    a = _named_agent(store, "agent-a", "PROMPT-A", "model-a")
    provider = FakeAgentProvider([{"content": "ok", "tool_calls": []}])
    monkeypatch.setattr(
        "agentcenter.llm.provider.OpenAICompatAgentProvider", lambda *x, **k: provider
    )
    out = svc.start_run(store, settings, org_id=ORG, agent_id=a["id"], task="q")
    store._conn.execute("UPDATE runs SET runtime_agent_id='' WHERE id=?", (out["run_id"],))
    _run_job(store, out["run_id"])
    assert "PROMPT-A" in _system_text(provider, 0)
    run = svc.get_run(store, ORG, out["run_id"])
    assert run is not None and run["status"] == "completed"


def test_run_with_other_org_agent_is_rejected(store: Store, settings) -> None:
    a = _named_agent(store, "agent-a", "PROMPT-A", "model-a")
    with pytest.raises(Exception):  # noqa: B017, PT011 — 서비스 오류 형식과 무관하게 거부
        svc.start_run(store, settings, org_id="other-org", agent_id=a["id"], task="q")


# ---- 1212-LG14 모든 에이전트가 환경변수 모델을 따른다 ----


def test_model_follows_env_over_saved_agent_model() -> None:
    from agentcenter.runtime.context import effective_model, model_config

    env = SimpleNamespace(llm_model="gpt-4.1-mini", llm_base_url="", llm_api_key="")
    saved = {"model": "claude-haiku-5-5"}
    assert effective_model(env, saved) == "gpt-4.1-mini"
    assert model_config(env, saved).model == "gpt-4.1-mini"
    blank = SimpleNamespace(llm_model=" ", llm_base_url="", llm_api_key="")
    assert effective_model(blank, saved) == "claude-haiku-5-5"  # 환경변수가 비었을 때만 저장값


def test_legacy_agent_run_uses_env_model(store: Store, settings, monkeypatch) -> None:
    legacy = _named_agent(store, "Monitoring Administrator", "PROMPT-L", "claude-haiku-5-5")
    models: list[str] = []

    class Recorder(FakeAgentProvider):
        def complete_with_tools(self, *, model, **kwargs):  # type: ignore[override]
            models.append(model.model)
            return super().complete_with_tools(model=model, **kwargs)

    provider = Recorder([{"content": "ok", "tool_calls": []}])
    monkeypatch.setattr(
        "agentcenter.llm.provider.OpenAICompatAgentProvider", lambda *x, **k: provider
    )
    out = svc.start_run(store, settings, org_id=ORG, agent_id=legacy["id"], task="q")
    # 운영 워커처럼 설정을 넘긴다(_run_job은 빈 설정이라 저장 모델로 떨어진다).
    worker.handle_runtime_run(store, settings, {"resource_id": out["run_id"]})
    run = svc.get_run(store, ORG, out["run_id"])
    assert run is not None and run["requested_model"] == "fake-model"
    assert models == ["fake-model"]
