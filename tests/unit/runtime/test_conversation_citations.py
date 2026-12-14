"""원문 근거 설명 목록 — 답의 근거 줄 → 대화 제목·도구·시각·발화자·인용(2026-12-11)."""

from __future__ import annotations

import pytest

from agentcenter.runtime.conversation import citations as cit
from agentcenter.services.conversations import process_turns
from agentcenter.store.db import Store


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "cit.db")
    try:
        yield s
    finally:
        s.close()


def _seed(store) -> tuple[str, str]:
    org = str(store.create_organization("CitOrg")["id"])
    machine = str(store.create_machine(org, "pc", os="linux")["id"])
    turns = [
        {"turn_key": "t1", "turn_no": 1, "user_text": "벡터에 세션 정보도 들어가?",
         "final_answer_text": "세션 정보는 벡터 행에 직접 들어 있지 않습니다.",
         "status": "complete", "occurred_at": "2026-12-10T14:23:49Z"},
        {"turn_key": "t2", "turn_no": 2, "user_text": "텍스트도 중복 저장해?",
         "final_answer_text": "아니요.", "status": "complete",
         "occurred_at": "2026-12-10T15:00:00Z"},
    ]  # fmt: skip
    out = process_turns(
        store, organization_id=org, machine_id=machine, connector_id="conn-cit",
        payload={"session_id": "ext-1", "client_name": "claude-code", "title": "261210_데모수행",
                 "turns": turns},
        max_turns=50, max_chars=100_000, retention_days=30,
    )  # fmt: skip
    return org, str(out["agent_session_id"])


def test_citation_lines_parse_canonical_format_and_dedupe() -> None:
    answer = (
        "본문입니다.\n\n"
        '근거: 세션 abc123 · 턴 113 · "세션 정보는 벡터 행에 직접 들어 있지 않습니다."\n'
        '근거: 세션 abc123 · 턴 113 · "세션 정보는 벡터 행에 직접 들어 있지 않습니다."\n'
        "- 근거: 세션 def456 · 턴 81 · “텍스트를 중복 저장하지 않습니다.”"
    )
    assert cit.citation_lines(answer) == [
        ("abc123", 113, "세션 정보는 벡터 행에 직접 들어 있지 않습니다."),
        ("def456", 81, "텍스트를 중복 저장하지 않습니다."),
    ]
    assert cit.citation_lines("근거 없이 답한 문장입니다.") == []


def test_describe_adds_title_tool_time_and_speaker(store) -> None:
    org, sid = _seed(store)
    answer = (
        "두 가지입니다.\n\n"
        f'근거: 세션 {sid} · 턴 1 · "세션 정보는 벡터 행에 직접 들어 있지 않습니다."\n'
        f'근거: 세션 {sid} · 턴 2 · "텍스트도 중복 저장해?"'
    )
    items = cit.describe_citations(store, org, answer)
    assert [i["index"] for i in items] == [1, 2]
    first, second = items
    assert first["session_title"] == "261210_데모수행" and first["tool"] == "Claude Code"
    assert first["speaker"] == "assistant" and first["speaker_label"] == "AI 답변"
    assert second["speaker"] == "user" and second["speaker_label"] == "사용자 질문"
    assert first["quote"] == "세션 정보는 벡터 행에 직접 들어 있지 않습니다."
    assert first["occurred_at"] == "" or first["occurred_at"].startswith("2026-12-1")


def test_describe_is_org_scoped_and_keeps_quote_when_source_missing(store) -> None:
    org, sid = _seed(store)
    other = str(store.create_organization("Other")["id"])
    answer = f'근거: 세션 {sid} · 턴 1 · "세션 정보는 벡터 행에 직접 들어 있지 않습니다."'
    items = cit.describe_citations(store, other, answer)  # 다른 조직 — 설명 없음
    assert items[0]["session_title"] == "" and items[0]["tool"] == ""
    assert items[0]["quote"].startswith("세션 정보는")


def test_tool_name_and_kst_label() -> None:
    assert cit.tool_name("codex-desktop", "desktop-app") == "Codex 데스크톱"
    assert cit.tool_name("claude-code", "claude-cli") == "Claude Code"
    assert cit.tool_name("unknown-x") == "unknown-x"
    assert cit.kst_label("2026-12-10T14:23:49.650Z") == "2026-12-10 23:23"
    assert cit.kst_label("bad") == ""
