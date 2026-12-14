"""US3 메모리/compaction 단위 테스트 — 임계치 트리거, 요약 폴백,
compacted 행 마킹, role/tool_calls 직렬화 왕복, engine 이력 연동.

memory.maybe_compact는 모든 예외를 삼키므로 실패 경로가 run을 죽이지
않는것도 함께 검증한다. FakeStore는 실제 store 시그니처(org 우선 위치
인자, mark는 seq < before_seq)를 흉내낸다.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from agentcenter.config import Settings
from agentcenter.runtime import engine, memory, storeio

ORG = "org-1"
COMPACT_PREFIX = "[compacted session history — earlier turns summarized]\n"
EXCERPT_MARK = "[excerpts of earlier turns — verbatim content compacted]"


class FakeStore:
    """memory/engine이 호출하는 최소 store duck-type — 실제 store와 동일한
    호출 계약(org 우선 위치 인자, compaction 마킹은 seq < before_seq)."""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.runs: dict[str, dict[str, Any]] = {}
        self._seq = 0

    def list_runtime_tools(self, *, organization_id: str, **_kw):
        return []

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

    def load_runtime_messages(self, organization_id, session_id, *, limit=100, **_kw):
        return [m for m in self.messages if m["session_id"] == session_id][:limit]

    def mark_runtime_messages_compacted(self, organization_id, session_id, *, before_seq):
        marked = 0
        for m in self.messages:
            if (m["session_id"] == session_id
                    and int(m.get("seq") or 0) < before_seq and not m["compacted"]):
                m["compacted"] = True
                marked += 1
        return marked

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

    def audit(self, *args, **kwargs):
        return "audit-1"


class FakeLLM:
    """요약용 complete + tool-loop용 complete_with_tools canned 응답."""

    def __init__(self, summary: str = "SUMMARY-OF-TURNS", answer: str = "done") -> None:
        self.summary = summary
        self.answer = answer
        self.complete_calls: list[dict[str, Any]] = []
        self.tool_calls: list[dict[str, Any]] = []

    def complete(self, *, model, system, user):
        self.complete_calls.append({"model": model, "system": system, "user": user})
        return self.summary, {"tokens_in": 0, "tokens_out": 0}

    def complete_with_tools(self, *, model, messages, tools=None, tool_choice="auto"):
        self.tool_calls.append({"messages": messages, "tools": tools})
        res = SimpleNamespace(
            content=self.answer, tool_calls=[], raw_message={"role": "assistant"}
        )
        return res, {"tokens_in": 10, "tokens_out": 5}


def _seed(store: FakeStore, n: int, *, session_id: str = "sess-1",
          roles: tuple[str, ...] | None = None,
          contents: list[str] | None = None) -> None:
    """세션 메시지 시드 — append_runtime_message로 적재해 seq를 실제 store처럼
    단조 증가시킨다(요약 행 seq가 이전 턴 마킹 범위와 겹치지 않도록)."""
    roles = roles or ("user", "assistant")
    for i in range(1, n + 1):
        content = contents[i - 1] if contents else f"turn {i} content"
        store.append_runtime_message(
            session_id=session_id, role=roles[(i - 1) % len(roles)], content=content,
        )


def _settings() -> Settings:
    return Settings(mode="debug", llm_model="fake-model", llm_base_url="http://x")


# ---- 트리거 조건 / 경계 ----


def test_below_thresholds_returns_false() -> None:
    store = FakeStore()
    _seed(store, 4)
    assert memory.maybe_compact(store, organization_id=ORG, session_id="sess-1") is False
    # 임계치와 정확히 같아도 compaction하지 않는다
    _seed(store, 1, session_id="sess-2")
    assert memory.maybe_compact(store, organization_id=ORG, session_id="sess-2",
                                agent_def={"memory_max_messages": 5}) is False
    assert len(store.messages) == 5  # 요약이 추가되지 않음


def test_invalid_settings_fall_back_to_defaults() -> None:
    store = FakeStore()
    _seed(store, 6)
    agent_def = {"memory_max_messages": "abc", "memory_max_tokens": None,
                 "memory_recent_messages": object()}
    assert memory.maybe_compact(store, organization_id=ORG, session_id="sess-1",
                                agent_def=agent_def) is False


def test_empty_session_id_returns_false() -> None:
    store = FakeStore()
    _seed(store, 10)
    assert memory.maybe_compact(store, organization_id=ORG, session_id="") is False


def test_empty_session_returns_false() -> None:
    store = FakeStore()
    assert memory.maybe_compact(store, organization_id=ORG, session_id="sess-x") is False
    assert store.messages == []


def test_store_failure_returns_false_without_raising() -> None:
    class BrokenStore(FakeStore):
        def load_runtime_messages(self, *args, **kwargs):
            raise RuntimeError("db down")

    store = BrokenStore()
    _seed(store, 10)
    assert memory.maybe_compact(store, organization_id=ORG, session_id="sess-1") is False


def test_no_summarizable_content_skips_compaction() -> None:
    """content가 없고 tool_calls만 있는 행은 결정적 요약이 빈 문자열 —
    null-honest: 요약할 내용이 없으면 compaction을 건너뛴다."""
    store = FakeStore()
    _seed(store, 4, contents=["", "", "", ""])
    for m in store.messages:
        m["tool_calls"] = [{"id": "c1"}]
    did = memory.maybe_compact(store, organization_id=ORG, session_id="sess-1",
                               agent_def={"memory_max_messages": 3})
    assert did is False
    assert len(store.messages) == 4


# ---- compaction 트리거 ----


def test_compaction_on_message_count() -> None:
    store = FakeStore()
    _seed(store, 6)
    did = memory.maybe_compact(
        store, organization_id=ORG, session_id="sess-1", run_id="run-1",
        agent_def={"memory_max_messages": 5, "memory_recent_messages": 2},
    )
    assert did is True
    summary = store.messages[-1]
    assert summary["role"] == "user"
    assert summary["content"].startswith(COMPACT_PREFIX)
    by_seq = {int(m["seq"]): m for m in store.messages}
    assert all(by_seq[s]["compacted"] for s in (1, 2, 3))  # 이전 턴 마킹
    assert not by_seq[5]["compacted"] and not by_seq[6]["compacted"]  # 최근 턴 유지
    active = [m for m in store.messages if not m["compacted"]]
    assert len(active) <= 5


def test_repeated_compaction_is_noop_below_threshold() -> None:
    store = FakeStore()
    _seed(store, 6)
    agent_def = {"memory_max_messages": 5, "memory_recent_messages": 2}
    assert memory.maybe_compact(store, organization_id=ORG, session_id="sess-1",
                                agent_def=agent_def) is True
    # 요약 포함 active가 임계 이하로 떨어졌으므로 재호출은 no-op
    assert memory.maybe_compact(store, organization_id=ORG, session_id="sess-1",
                                agent_def=agent_def) is False
    summaries = [m for m in store.messages if str(m["content"]).startswith(COMPACT_PREFIX)]
    assert len(summaries) == 1


def test_compaction_on_token_estimate() -> None:
    store = FakeStore()
    _seed(store, 4, contents=["x" * 400] * 4)
    did = memory.maybe_compact(
        store, organization_id=ORG, session_id="sess-1",
        agent_def={"memory_max_tokens": 100, "memory_recent_messages": 2},
    )
    assert did is True
    by_seq = {int(m["seq"]): m for m in store.messages}
    assert by_seq[1]["compacted"]
    assert not by_seq[3]["compacted"] and not by_seq[4]["compacted"]
    assert store.messages[-1]["content"].startswith(COMPACT_PREFIX)


def test_system_messages_are_never_summarized() -> None:
    store = FakeStore()
    _seed(store, 6, roles=("system", "user", "assistant", "user", "assistant", "user"))
    store.messages[0]["content"] = "SYSTEM-TEXT"
    did = memory.maybe_compact(
        store, organization_id=ORG, session_id="sess-1",
        agent_def={"memory_max_messages": 5, "memory_recent_messages": 2},
    )
    assert did is True
    summary_content = store.messages[-1]["content"]
    assert "SYSTEM-TEXT" not in summary_content
    assert EXCERPT_MARK in summary_content


def test_all_system_messages_skip_compaction() -> None:
    store = FakeStore()
    _seed(store, 5, roles=("system",) * 5)
    did = memory.maybe_compact(store, organization_id=ORG, session_id="sess-1",
                               agent_def={"memory_max_messages": 3})
    assert did is False
    assert len(store.messages) == 5


# ---- 요약 생성 경로 ----


def test_llm_summary_used_when_provider_available() -> None:
    store = FakeStore()
    _seed(store, 6)
    provider = FakeLLM(summary="FACT: the user asked about X")
    model_cfg = object()
    did = memory.maybe_compact(
        store, organization_id=ORG, session_id="sess-1", provider=provider,
        model_cfg=model_cfg,
        agent_def={"memory_max_messages": 5, "memory_recent_messages": 2},
    )
    assert did is True
    assert provider.complete_calls, "complete()가 호출되어야 함"
    call = provider.complete_calls[0]
    assert call["model"] is model_cfg
    assert "Summarize" in call["system"]
    assert "user: turn 1 content" in call["user"]  # transcript 렌더링
    assert "FACT: the user asked about X" in store.messages[-1]["content"]


def test_llm_failure_falls_back_to_deterministic() -> None:
    class BoomLLM:
        def complete(self, **kwargs):
            raise RuntimeError("provider down")

    store = FakeStore()
    _seed(store, 6)
    did = memory.maybe_compact(
        store, organization_id=ORG, session_id="sess-1", provider=BoomLLM(),
        model_cfg=object(),
        agent_def={"memory_max_messages": 5, "memory_recent_messages": 2},
    )
    assert did is True
    assert EXCERPT_MARK in store.messages[-1]["content"]


def test_missing_provider_uses_deterministic_summary() -> None:
    store = FakeStore()
    _seed(store, 6)
    did = memory.maybe_compact(
        store, organization_id=ORG, session_id="sess-1", provider=None, model_cfg=None,
        agent_def={"memory_max_messages": 5, "memory_recent_messages": 2},
    )
    assert did is True
    assert EXCERPT_MARK in store.messages[-1]["content"]


def test_empty_llm_response_falls_back() -> None:
    store = FakeStore()
    _seed(store, 6)
    provider = FakeLLM(summary="")
    did = memory.maybe_compact(
        store, organization_id=ORG, session_id="sess-1", provider=provider,
        model_cfg=object(),
        agent_def={"memory_max_messages": 5, "memory_recent_messages": 2},
    )
    assert did is True
    assert EXCERPT_MARK in store.messages[-1]["content"]


def test_model_cfg_none_skips_llm() -> None:
    store = FakeStore()
    _seed(store, 6)
    provider = FakeLLM()
    did = memory.maybe_compact(
        store, organization_id=ORG, session_id="sess-1", provider=provider,
        model_cfg=None,
        agent_def={"memory_max_messages": 5, "memory_recent_messages": 2},
    )
    assert did is True
    assert provider.complete_calls == []
    assert EXCERPT_MARK in store.messages[-1]["content"]


def test_summary_truncated_to_max_chars() -> None:
    store = FakeStore()
    _seed(store, 6)
    provider = FakeLLM(summary="y" * 5000)
    did = memory.maybe_compact(
        store, organization_id=ORG, session_id="sess-1", provider=provider,
        model_cfg=object(),
        agent_def={"memory_max_messages": 5, "memory_recent_messages": 2},
    )
    assert did is True
    content = store.messages[-1]["content"]
    assert content.startswith(COMPACT_PREFIX)
    assert len(content) == len(COMPACT_PREFIX) + memory.SUMMARY_MAX_CHARS


# ---- role/tool_calls 직렬화 왕복 ----


def test_history_to_messages_serialization_roundtrip() -> None:
    tc = [{"id": "c1", "type": "function",
           "function": {"name": "echo", "arguments": json.dumps({"text": "hi"})}}]
    rows = [
        {"seq": 1, "role": "user", "content": "q1", "tool_calls": [],
         "tool_call_id": "", "compacted": False},
        {"seq": 2, "role": "assistant", "content": "", "tool_calls": json.dumps(tc),
         "tool_call_id": "", "compacted": False},
        {"seq": 3, "role": "tool", "content": "echo ok", "tool_calls": [],
         "tool_call_id": "c1", "compacted": False},
        {"seq": 4, "role": "user", "content": "dropped", "tool_calls": [],
         "tool_call_id": "", "compacted": True},
    ]
    msgs = engine._history_to_messages(rows)
    assert [m["role"] for m in msgs] == ["user", "assistant", "tool"]
    assert msgs[0]["content"] == "q1"
    assert msgs[1]["tool_calls"] == tc  # JSON 문자열 → 리스트 복원
    assert msgs[2]["tool_call_id"] == "c1"


def test_storeio_append_load_roundtrip_preserves_tool_calls() -> None:
    store = FakeStore()
    tc = [{"id": "c1", "type": "function",
           "function": {"name": "echo", "arguments": "{}"}}]
    storeio.append_runtime_message(
        store, organization_id=ORG, session_id="sess-1", run_id="run-1",
        role="assistant", content="", tool_calls=tc,
    )
    storeio.append_runtime_message(
        store, organization_id=ORG, session_id="sess-1", run_id="run-1",
        role="tool", content="echo ok", tool_call_id="c1",
    )
    # DB TEXT 컬럼처럼 JSON 문자열로 직렬화된 형태를 흉내낸다
    store.messages[0]["tool_calls"] = json.dumps(tc)
    rows = storeio.load_runtime_messages(store, "sess-1", organization_id=ORG)
    msgs = engine._history_to_messages(rows)
    assert msgs[0]["role"] == "assistant" and msgs[0]["tool_calls"] == tc
    assert msgs[1]["tool_call_id"] == "c1" and msgs[1]["content"] == "echo ok"


# ---- engine 연동 (US3 인수 시나리오 1) ----


def test_engine_run_compacts_and_llm_sees_summary() -> None:
    store = FakeStore()
    _seed(store, 4, contents=["old turn 1", "old turn 2", "old turn 3", "old turn 4"])
    provider = FakeLLM(summary="SUMMARY-OF-TURNS", answer="follow-up done")
    agent_def = {
        "id": "agent-1", "organization_id": ORG, "name": "a",
        "system_prompt": "You are a test agent.", "model": "fake-model",
        "tools": [], "step_budget": 5, "memory_policy": "session",
        "memory_max_messages": 3, "memory_recent_messages": 1,
        "enabled": True, "version": 1,
    }
    store.runs["run-1"] = {"id": "run-1", "status": "queued"}
    out = engine.run_agent_loop(
        store=store, settings=_settings(), provider=provider,
        run_id="run-1", session_id="sess-1", agent_def=agent_def,
        task="follow up",
    )
    assert out["status"] == "completed"
    # 요약 행이 적재되었고 LLM이 요약 + 최근 턴을 컨텍스트로 받는다
    assert any(str(m.get("content", "")).startswith(COMPACT_PREFIX)
               for m in store.messages)
    assert provider.complete_calls and "Summarize" in provider.complete_calls[0]["system"]
    joined = json.dumps(provider.tool_calls[0]["messages"], ensure_ascii=False, default=str)
    assert "SUMMARY-OF-TURNS" in joined
    assert "old turn 3" in joined and "old turn 4" in joined
    assert "old turn 1" not in joined  # compaction된 이전 턴은 컨텍스트에서 제외