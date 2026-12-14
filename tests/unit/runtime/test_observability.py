"""US2 관측성 단위 테스트 — usage 집계·llm_call 이벤트·usage_records·에러 경로.

test_engine.py와 동일한 FakeProvider/FakeStore duck-type 패턴을 사용한다.
obs테스트는 per-step usage 기록(insert_usage_record) 캡처가 필요하므로
FakeStore를 이 파일에서 별도로 정의한다.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from agentcenter.config import Settings
from agentcenter.runtime import engine, storeio

ORG = "org-1"


def _tool_result(content: str = "", tool_calls: list | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        content=content,
        tool_calls=tool_calls or [],
        raw_message={"role": "assistant"},
    )


def _echo_call(call_id: str = "c1") -> SimpleNamespace:
    return SimpleNamespace(id=call_id, name="echo", arguments={"text": "hi"})


class FakeProvider:
    """(result, usage) 시퀀스 — 소진 시 마지막 항목 반복."""

    def __init__(self, steps: list[tuple[Any, Any]], *, on_call=None) -> None:
        self._steps = list(steps)
        self.calls = 0
        self._on_call = on_call

    def complete_with_tools(self, *, model, messages, tools=None, tool_choice="auto"):
        self.calls += 1
        if self._on_call:
            self._on_call(self.calls)
        idx = min(self.calls - 1, len(self._steps) - 1)
        return self._steps[idx]


class ExplodingProvider:
    def complete_with_tools(self, **_kw):
        raise RuntimeError("boom")


class FakeStore:
    """storeio/engine이 호출하는 최소 store duck-type."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.usage_records: list[dict[str, Any]] = []
        self.runs: dict[str, dict[str, Any]] = {}

    def list_runtime_tools(self, *, organization_id: str, **_kw):
        return [{
            "id": "tool-echo", "organization_id": organization_id, "name": "echo",
            "description": "echo args", "input_schema": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
            "executor": "builtin:echo", "permission_scope": "runtime:read",
            "requires_approval": False, "side_effect": "read", "enabled": True,
        }]

    def get_run(self, run_id):
        return self.runs.get(run_id)

    def update_run_status(self, run_id, status):
        row = self.runs.setdefault(run_id, {"id": run_id})
        row["status"] = status
        return row

    def insert_event(self, **kwargs):
        row = {"id": f"ev-{len(self.events) + 1}", **kwargs}
        self.events.append(row)
        return row

    def list_events(self, organization_id, *, run_id="", **_kw):
        return [e for e in self.events if e.get("run_id") == run_id]

    def list_run_events(self, organization_id, run_id, *, limit=200):
        return self.list_events(organization_id, run_id=run_id)

    def insert_usage_record(self, **kwargs):
        self.usage_records.append(kwargs)
        return {"id": len(self.usage_records)}

    def audit(self, *args, **kwargs):
        return "audit-1"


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


def _run(store, provider, agent_def=None, task="do it", run_id="run-1"):
    store.runs.setdefault(run_id, {"id": run_id, "status": "queued"})
    return engine.run_agent_loop(
        store=store, settings=_settings(), provider=provider,
        run_id=run_id, session_id="sess-1",
        agent_def=agent_def or _agent_def(), task=task,
    )


def _events_of_type(store, event_type):
    return [e for e in store.events if e["type"] == event_type]


# ---- _usage_get 단위 ----

def test_usage_get_prefers_first_present_key() -> None:
    usage = {"tokens_in": 1, "prompt_tokens": 2}
    assert engine._usage_get(usage, "tokens_in", "prompt_tokens") == 1


def test_usage_get_falls_back_to_alias_key() -> None:
    assert engine._usage_get({"prompt_tokens": 7}, "tokens_in", "prompt_tokens") == 7
    assert engine._usage_get(
        {"completion_tokens": 3}, "tokens_out", "completion_tokens") == 3


def test_usage_get_handles_bad_values() -> None:
    assert engine._usage_get(None, "tokens_in") == 0
    assert engine._usage_get("nope", "tokens_in") == 0
    assert engine._usage_get({}, "tokens_in") == 0
    assert engine._usage_get({"tokens_in": None}, "tokens_in") == 0
    assert engine._usage_get({"tokens_in": "abc"}, "tokens_in") == 0
    assert engine._usage_get({"tokens_in": "5"}, "tokens_in") == 5


# ---- run 수준 usage 집계 ----

def test_usage_accumulates_across_steps() -> None:
    store = FakeStore()
    provider = FakeProvider([
        (_tool_result(tool_calls=[_echo_call()]), {"tokens_in": 10, "tokens_out": 5}),
        (_tool_result(content="done"), {"tokens_in": 20, "tokens_out": 7}),
    ])
    result = _run(store, provider)
    assert result["status"] == "completed"
    assert result["steps"] == 2
    assert result["usage"] == {"tokens_in": 30, "tokens_out": 12}


def test_usage_accepts_openai_style_keys() -> None:
    store = FakeStore()
    provider = FakeProvider([
        (_tool_result(content="done"), {"prompt_tokens": 4, "completion_tokens": 6}),
    ])
    result = _run(store, provider)
    assert result["usage"] == {"tokens_in": 4, "tokens_out": 6}


def test_usage_defaults_to_zero_when_provider_omits_usage() -> None:
    store = FakeStore()
    provider = FakeProvider([(_tool_result(content="done"), None)])
    result = _run(store, provider)
    assert result["status"] == "completed"
    assert result["usage"] == {"tokens_in": 0, "tokens_out": 0}


def test_cancelled_run_returns_partial_usage() -> None:
    store = FakeStore()

    def cancel_after_first(n: int) -> None:
        if n == 1:
            store.runs["run-1"]["status"] = "cancelled"

    provider = FakeProvider([
        (_tool_result(tool_calls=[_echo_call()]), {"tokens_in": 10, "tokens_out": 5}),
        (_tool_result(content="done"), {"tokens_in": 99, "tokens_out": 99}),
    ], on_call=cancel_after_first)
    result = _run(store, provider)
    assert result["status"] == "cancelled"
    assert result["steps"] == 1
    assert result["usage"] == {"tokens_in": 10, "tokens_out": 5}


# ---- 이벤트 관측성 ----

def test_llm_call_event_per_step_with_token_counts() -> None:
    store = FakeStore()
    provider = FakeProvider([
        (_tool_result(tool_calls=[_echo_call()]), {"tokens_in": 10, "tokens_out": 5}),
        (_tool_result(content="done"), {"tokens_in": 20, "tokens_out": 7}),
    ])
    _run(store, provider)
    llm_events = _events_of_type(store, "runtime.llm_call")
    assert len(llm_events) == 2
    first = json.loads(llm_events[0]["payload"])
    assert first["step"] == 1
    assert first["model"] == "fake-model"
    assert first["tokens_in"] == 10 and first["tokens_out"] == 5
    assert first["latency_ms"] >= 0
    second = json.loads(llm_events[1]["payload"])
    assert second["step"] == 2
    assert second["tokens_in"] == 20 and second["tokens_out"] == 7


def test_usage_records_written_per_step_and_linked_to_events() -> None:
    store = FakeStore()
    provider = FakeProvider([
        (_tool_result(tool_calls=[_echo_call()]), {"tokens_in": 10, "tokens_out": 5}),
        (_tool_result(content="done"), {"tokens_in": 20, "tokens_out": 7}),
    ])
    _run(store, provider)
    assert len(store.usage_records) == 2
    llm_events = {e["event_id"]: e for e in _events_of_type(store, "runtime.llm_call")}
    for rec in store.usage_records:
        assert rec["run_id"] == "run-1"
        assert rec["organization_id"] == ORG
        # event_id는 emit_run_event와 같은 run_id:seq 규약 — llm_call 이벤트와 1:1 연결
        assert rec["event_id"] in llm_events
    totals = {(r["input_tokens"], r["output_tokens"]) for r in store.usage_records}
    assert totals == {(10, 5), (20, 7)}


# ---- 에러 경로 관측성 ----

def test_provider_error_emits_error_event_and_fails_run() -> None:
    store = FakeStore()
    result = _run(store, ExplodingProvider())
    assert result["status"] == "failed"
    assert result["error"].startswith("provider_error:")
    assert "RuntimeError" in result["error"]
    err_events = _events_of_type(store, "runtime.error")
    assert len(err_events) == 1
    payload = json.loads(err_events[0]["payload"])
    assert payload["code"] == "provider_error"
    assert payload["message"] == "RuntimeError"
    assert payload["step"] == 1
    assert store.runs["run-1"]["status"] == "failed"
    # 실패 step의 토큰은 집계되지 않는다
    assert result["usage"] == {"tokens_in": 0, "tokens_out": 0}


# ---- F8: event_id seq 충돌 (list_events 기본 limit=50) ----

def test_next_event_seq_parses_max_suffix() -> None:
    """F8 재현: list_events 기본 limit=50 때문에 len(rows)+1이 기존 event_id와 충돌한다.
    event_id 접미사(run_id:seq)의 최대 seq를 파싱해야 한다."""

    class SeqStore:
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            self._rows = rows

        def list_events(
            self, organization_id: str, *, run_id: str = "", **_kw: Any
        ) -> list[dict[str, Any]]:
            # 실제 store의 list_events는 기본 limit=50 — 최근 50개만 반환
            return self._rows[-50:]

    rows = [{"event_id": f"run-1:{i}"} for i in range(1, 61)]  # 이벤트 60개
    assert storeio.next_event_seq(SeqStore(rows), ORG, "run-1") == 61
    # 이벤트가 없으면 1
    assert storeio.next_event_seq(SeqStore([]), ORG, "run-1") == 1
