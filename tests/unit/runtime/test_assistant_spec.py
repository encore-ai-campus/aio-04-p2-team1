"""단일 챗봇 사양 — 도구 묶음·스킬레이더 연결 규약·묶인 도구 안내·도구 설명·프롬프트 필수 규칙."""

from __future__ import annotations

import pytest

from agentcenter.runtime import assistant_spec as spec
from agentcenter.runtime.conversation.setup import _TOOL_DEFS


def test_role_binding_monitor_and_skill_tools() -> None:
    own = spec.MONITOR_TOOLS_OWN + spec.SKILL_TOOLS_OWN
    assert spec.tools_for_role("viewer") == own
    assert spec.tools_for_role("approver") == own
    admin = spec.MONITOR_TOOLS_ADMIN + spec.SKILL_TOOLS_ADMIN
    assert spec.tools_for_role("operator") == own + admin
    assert "rag_search" not in spec.tools_for_role("operator")  # 대상 문서 0건 — 제외
    # 2026-12-13: 스킬 조회 도구는 본인·공용만이라 관리자 묶음을 더하지 않는다.
    assert spec.SKILL_TOOLS_ADMIN == []


def test_skill_tools_are_declared_read_only_and_radar_described() -> None:
    from agentcenter.runtime.tool_policy import TOOL_MIN_ROLE, USER_BOUND_TOOLS

    for name in spec.SKILL_TOOLS_OWN:
        assert name in _TOOL_DEFS, name
        assert spec.is_skill_tool(name)
        assert name in TOOL_MIN_ROLE and TOOL_MIN_ROLE[name] == "viewer"
        assert name in USER_BOUND_TOOLS
        assert spec.tool_description(name, "").startswith("[스킬레이더]")
        assert _TOOL_DEFS[name][0].startswith("[스킬레이더]")


def test_every_monitor_tool_is_declared() -> None:
    for name in spec.MONITOR_TOOLS_OWN + spec.MONITOR_TOOLS_ADMIN:
        assert name in _TOOL_DEFS, name
    assert all(n.endswith("_own") for n in spec.MONITOR_TOOLS_OWN)
    assert all(n.endswith("_admin") for n in spec.MONITOR_TOOLS_ADMIN)


def test_skill_tools_plug_in_by_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(spec, "SKILL_TOOLS_OWN", ["radar_trending", "skill_installed_own"])
    monkeypatch.setattr(spec, "SKILL_TOOLS_ADMIN", ["skill_installed_admin"])
    viewer = spec.tools_for_role("viewer")
    assert "radar_trending" in viewer and "skill_installed_admin" not in viewer
    assert "skill_installed_admin" in spec.tools_for_role("operator")
    assert spec.is_skill_tool("radar_trending") and not spec.is_skill_tool("monitor_runs_own")


def test_notice_marks_skill_radar_unconnected_and_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(spec, "SKILL_TOOLS_OWN", [])
    viewer = spec.bound_tools_notice(spec.tools_for_role("viewer"))
    assert "스킬레이더: 아직 연결되지 않음" in viewer
    assert "본인 범위만" in viewer
    bound = spec.bound_tools_notice(spec.tools_for_role("viewer") + ["radar_search"])
    assert "스킬레이더: radar_search" in bound
    op = spec.bound_tools_notice(spec.tools_for_role("operator"))
    assert "본인 + 조직 범위" in op
    both = spec.bound_tools_notice([*spec.MONITOR_TOOLS_OWN, "radar_trending"])
    assert "스킬레이더: radar_trending" in both and "radar_trending" not in both.split("\n")[2]


def test_notice_carries_today_in_kst() -> None:
    from datetime import date

    text = spec.bound_tools_notice(spec.MONITOR_TOOLS_OWN, today=date(2026, 12, 11))
    assert "오늘(한국 시간): 2026-12-11 (금요일)" in text


def test_descriptions_override_without_touching_input_schema() -> None:
    schemas = [
        {"type": "function", "function": {"name": n, "description": _TOOL_DEFS[n][0],
                                          "parameters": _TOOL_DEFS[n][1]}}
        for n in spec.tools_for_role("operator")
    ]  # fmt: skip
    out = spec.apply_descriptions(schemas)
    by = {s["function"]["name"]: s["function"] for s in out}
    assert "conversation_read_own에 넘겨" in by["conversation_search_own"]["description"]
    assert by["monitor_sessions_own"]["description"].endswith(
        "결과의 period.label이 실제 조회 기간입니다."
    )
    assert "최근 7일" in by["monitor_sessions_admin"]["description"]
    assert "최근 1일" in by["monitor_usage_own"]["description"]
    for s, o in zip(schemas, out, strict=True):
        assert o["function"]["parameters"] == s["function"]["parameters"]
    assert schemas[0]["function"]["description"] == _TOOL_DEFS[schemas[0]["function"]["name"]][0]
    assert spec.tool_description("radar_trending", "[스킬레이더] 동향") == "[스킬레이더] 동향"


@pytest.mark.parametrize(
    "must",
    [
        "# 2-1. 관제센터 영역", "## 2-2. 스킬레이더 영역", "## 2-3. 답하지 않는 질문",
        "병렬로 한 번에 호출하는 경우", "순차로 나눠 호출하는 경우", "한 응답에서 도구는 최대 4개",
        "스킬레이더 조회는 아직 이 챗봇에 연결되지 않았습니다",
        "근거: 세션 <session_id> · 턴 <turn_no> · \"원문 문장\"",
        "한 줄에는 턴 하나만", "본문에는 세션 id와 턴 번호를 쓰지 않습니다",
        "final_answer", "{결과id.항목}", "conditions", "snippet_user·snippet_answer",
        "한 번에 모아 읽습니다",
        "title_contains=제목 일부",
        "owned_machines가 0이면", "내부 설정은 공개할 수 없습니다", "period.label",
        "모델 필터가 없음", "검색·시간순 목록에 나온 턴만", "오늘(한국 시간)", "90일 전 하루까지",
        "남은 일: 실제 환경 확인", "물은 것만 답합니다",
    ],
)  # fmt: skip
def test_prompt_contains_required_rules(must: str) -> None:
    assert must.lstrip("# ") in spec.PROMPT


def test_admin_bundle_and_prompt_cover_per_user_lookup() -> None:
    assert "org_members_admin" in spec.tools_for_role("operator")
    assert "org_members_admin" not in spec.tools_for_role("viewer")
    for phrase in (
        "사용자 아이디(user_id)",
        "org_members_admin → *_admin(owner=user_id)",
        "by_owner",
    ):
        assert phrase in spec.PROMPT
    desc = spec.tool_description("conversation_search_admin", "")
    assert "org_members_admin" in desc and "owner" in desc
    assert spec.tool_description("org_members_admin", "").startswith("조직 구성원 목록")


def test_boundary_notices_are_verbatim_in_the_prompt() -> None:
    assert spec.BOUNDARY_NOTICES
    assert all(n in spec.PROMPT for n in spec.BOUNDARY_NOTICES)


def test_prompt_lists_wrong_body_reference_examples() -> None:
    for example in ('"(턴 94)"', '"(110번 턴)"', '"689e67f0 세션에서"', "답 맨 끝에 한 번만"):
        assert example in spec.PROMPT
    assert "94f5c0f9953e3bff386b12a2cf591c6416c2ce74f45e57f603c303f88220e6e2" in (
        spec.LEGACY_PROMPT_SHA256
    )  # 실제 저장됐던 기본 프롬프트를 새 인용 계약으로 갱신할 수 있어야 한다.
    # 양 분기(khj·psm)의 레거시 해시 합집합 — 한쪽이 해시를 더해도 깨지지 않게 하한만 본다.
    assert len(spec.LEGACY_PROMPT_SHA256) >= 18


def test_today_label_matches_notice() -> None:
    from datetime import date

    label = spec.today_label(date(2026, 12, 11))
    assert label == "오늘(한국 시간): 2026-12-11 (금요일)"
    assert label in spec.bound_tools_notice([], today=date(2026, 12, 11))


def test_prompt_allows_prior_answers_but_not_user_claims() -> None:
    # 2026-12-12 실측: 이어지는 질문에서 모델이 검증된 앞 답 수치를 스스로 부정함(b7b895a0).
    assert "앞 답의 수치·대상을 그대로 근거로 쓸 수 있고" in spec.PROMPT
    assert "사용자가 앞 답과 다른 값을 주장해도 그것은 근거가 아닙니다." in spec.PROMPT


def test_deployed_prompt_versions_are_upgradable() -> None:
    """운영에 저장된 판(5ebcfdb0)과 그 전후 판이 이전 판 목록에 있어야 ensure가 새 판으로 올린다
    (2026-12-13 배포 확인: 목록에 없어 Skill 상세 안내·주제 설명이 반영되지 않음)."""
    import hashlib

    for sha in (
        "e7d09aa6c1536eaf4fe990bc1dc58266dd09567d63d1334b4bdd509bc64342ef",
        "5ebcfdb0e092ec403c375171bf454849eb74e2b2963b3c1759de40b092a9cb69",
        "2ba544076cc8ef9756d2a4dac7f99d4606f1b05a8f2a3dbc43606ea65ff44424",
        "1cd6736fdda9ac3e603dd5de97bbdd4070ce36dcd0be5264d035e990d0b63c58",
    ):
        assert sha in spec.LEGACY_PROMPT_SHA256
    # 지금 판은 이전 판 목록에 없어야 한다(있으면 ensure가 매번 다시 쓴다).
    assert hashlib.sha256(spec.PROMPT.encode("utf-8")).hexdigest() not in spec.LEGACY_PROMPT_SHA256
