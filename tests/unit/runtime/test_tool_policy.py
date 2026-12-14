"""SV08-2 — 도구별 최소 역할 정책, 런 시작 권한 일반화, 관리자 에이전트 도구 확장."""

from __future__ import annotations

import json

from agentcenter.runtime.conversation.setup import (
    _PROMPT_ADMIN,
    _PROMPT_ADMIN_WITH_RAG,
    ensure_conversation_agents,
)
from agentcenter.runtime.tool_policy import PERSONAL_TOOLS, may_start, min_role_of
from agentcenter.store.db import Store


def _agent(name: str, tools: list[str]) -> dict:
    return {"name": name, "tools": json.dumps(tools)}


def test_viewer_can_start_only_builtin_personal_agent_with_viewer_tools() -> None:
    own = _agent("Conversation Assistant", ["conversation_read_own", "conversation_search_own"])
    assert may_start(own, role="viewer", scope_kind="session")
    # 이름이 다르면 같은 도구여도 viewer에게 열지 않는다(SV04-V12).
    other = _agent("other-agent", ["conversation_read_own"])
    assert not may_start(other, role="viewer", scope_kind="session")
    # 이름이 맞아도 operator 도구가 하나라도 섞이면 거부.
    mixed = _agent("Conversation Assistant", ["conversation_read_own", "conversation_read_admin"])
    assert not may_start(mixed, role="viewer", scope_kind="session")
    assert not may_start(_agent("Conversation Assistant", []), role="viewer", scope_kind="session")
    assert not may_start(own, role="viewer", scope_kind="api_key")


def test_admin_agent_and_unknown_tools_are_operator_only() -> None:
    admin = _agent(
        "Conversation Administrator",
        ["conversation_read_admin", "conversation_search_admin"],
    )
    assert not may_start(admin, role="viewer", scope_kind="session")
    assert may_start(admin, role="operator", scope_kind="session")
    assert may_start(admin, role="operator", scope_kind="api_key")  # 신원 불필요한 도구만
    assert min_role_of("some_new_tool") == "operator"  # 표에 없으면 operator만
    unknown = _agent("Conversation Assistant", ["conversation_read_own", "some_new_tool"])
    assert not may_start(unknown, role="viewer", scope_kind="session")


def test_user_bound_tools_need_a_login_session_even_for_operator() -> None:
    assert not may_start(
        _agent("custom", ["conversation_search_own"]), role="operator", scope_kind="api_key"
    )
    assert may_start(
        _agent("custom", ["conversation_search_own"]), role="operator", scope_kind="session"
    )
    # 본인 범위 도구(viewer·사용자 신원 필요) — 대화와 관제(SV09-M1) 모두 _own으로 나뉜다.
    assert PERSONAL_TOOLS == {
        "conversation_read_own",
        "conversation_search_own",
        "monitor_sessions_own",
        "monitor_runs_own",
        "monitor_usage_own",
        "monitor_session_detail_own",
        "conversation_list_turns_own",
        # 2026-12-13 스킬레이더 조회 도구 — 본인 기기·본인 요청 기준
        "skill_list_own",
        "skill_detail_own",
        "radar_search",
        "skill_compare_own",
        "skill_install_target_own",
        "skill_install_status_own",
    }


def test_ensure_removes_rag_search_from_admin_but_keeps_custom_prompt(tmp_path) -> None:
    """2026-12-13 rag_search 삭제 — 이전 기본 관리자 정의에서 문서 검색 도구·규칙을 뺀다."""
    db = Store(tmp_path / "t.db")
    try:
        oid = str(db.create_organization("PolicyOrg")["id"])
        ids = ensure_conversation_agents(db, oid, "m")
        assert "tool_rag" not in ids
        wanted = ["conversation_read_admin", "conversation_search_admin"]
        db.update_agent_definition(
            ids["agent_admin"],
            fields={"tools": [*wanted, "rag_search"], "system_prompt": _PROMPT_ADMIN_WITH_RAG},
        )
        ensure_conversation_agents(db, oid, "m")
        admin = db.get_agent_definition(ids["agent_admin"])
        assert admin is not None
        assert json.loads(admin["tools"]) == wanted and admin["system_prompt"] == _PROMPT_ADMIN
        # 운영자가 고친 프롬프트는 도구만 빼고 보존한다.
        db.update_agent_definition(
            ids["agent_admin"], fields={"tools": [*wanted, "rag_search"], "system_prompt": "CUSTOM"}
        )
        ensure_conversation_agents(db, oid, "m")
        admin = db.get_agent_definition(ids["agent_admin"])
        assert admin is not None
        assert json.loads(admin["tools"]) == wanted and admin["system_prompt"] == "CUSTOM"
    finally:
        db.close()
