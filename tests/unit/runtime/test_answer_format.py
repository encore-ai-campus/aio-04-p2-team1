"""구조화된 최종 답 — 값 채우기·관제센터 규칙표·검증 LLM 조건(1213-LG19~21)."""

from __future__ import annotations

from agentcenter.runtime import answer_format as af

RUNS = af.result_record(
    "r1", "monitor_runs_admin", {"day_offset": 1},
    '{"total": 76, "shown": 20, "scope": "organization", "period": {"label": "어제"},'
    ' "runs": [{"model": "gpt-x", "session_title": "데모"}],'
    ' "totals": {"estimated_cost": {"USD": "155.7770"}},'
    ' "turns": [{"snippet_user": "질문", "occurred_at": "2026-12-12T11:13:00+00:00"}]}',
)  # fmt: skip


def test_fill_formats_values_and_rejects_text_fields() -> None:
    body, problems, used = af.fill_placeholders(
        "{r1.total}건, {r1.totals.estimated_cost.USD}, {r1.turns[0].occurred_at}", [RUNS]
    )
    assert body == "76건, $155.78, 2026-12-12 20:13" and not problems and used == ["r1"]
    _, problems, _ = af.fill_placeholders("{r1.turns[0].snippet_user} {r1.nope}", [RUNS])
    assert len(problems) == 2


def test_rule_table_checks_topic_conditions_and_raw_numbers() -> None:
    claims = [
        {"kind": "value", "topic": "session_name", "ref": "r1.turns[0].snippet_user"},
        {"kind": "value", "topic": "run_count", "ref": "r1.total",
         "conditions": {"client": "codex"}},
        {"kind": "not_found", "ref": "r1.total"},
    ]  # fmt: skip
    problems = af.check_claims("실행 76건, 토큰 7,900만", claims, [RUNS])
    text = " ".join(problems)
    assert "session_name" in text and "client=codex" in text and "없음" in text
    assert "본문의 수 7,900" in text and "본문의 수 76" not in text  # 결과에 있는 76은 통과
    ok = [{"kind": "value", "topic": "model", "ref": "r1.runs[0].model"}]
    assert af.check_claims("모델은 {r1.runs[0].model}", ok, [RUNS]) == []


def test_sources_note_partial_results_and_llm_conditions() -> None:
    line = "조회: 조직 전체 · 어제 · 실행 · 전체 76건 중 20건 확인"
    assert af.source_lines(["r1"], [RUNS]) == [line]
    # 전체 수(total)만 쓴 답에는 일부 확인 문구를 붙이지 않는다 — 목록 항목을 쓴 경우만
    assert af.source_lines(["r1"], [RUNS], {"r1": ["total"]}) == ["조회: 조직 전체 · 어제 · 실행"]
    assert af.source_lines(["r1"], [RUNS], {"r1": ["runs[0].model"]}) == [line]
    assert af.needs_llm("어제 실행 몇 건", [{"kind": "value"}], []) == []
    assert "summary" in af.needs_llm("왜 실패했어", [{"kind": "summary"}], [])
    assert "multi_part" in af.needs_llm("세션 수랑 비용", [{"kind": "value"}], [])


def test_citation_lines_keep_multiline_quotes() -> None:
    grounded = '본문\n\n근거: 세션 s1 · 턴 3 · "첫 줄\n둘째 줄"\n근거: 세션 s1 · 턴 4 · "다음"'
    conv = {"candidates": {"t": {"session_id": "s1", "turn_no": 3, "session_title": "제목",
                                 "score": 0.487}}}  # fmt: skip
    assert af.citation_lines(grounded, conv) == [
        '「제목」 · 유사도 0.49 · "첫 줄 둘째 줄"',
        '제목 없는 세션 · "다음"',
    ]


def test_lg26_kinds_conditions_inline_values_and_claim_sources() -> None:
    """1213-LG26 — 종류 추정, 빈 조건·범위 조건, 직접 쓴 정수 대조, 주장 출처로 근거 목록."""
    claims = af.normalize_claims([
        {"session_id": "s", "turn_no": 1, "quote": "원문"}, {"ref": "r1.total"}, {"topic": "x"},
    ])  # fmt: skip
    assert [c.get("kind") for c in claims] == ["quote", "value", None]
    assert "unknown_kind" in af.needs_llm("질문", claims, [])
    ok = [{"kind": "value", "ref": "r1.total", "conditions": {"client": "", "scope": "org"}}]
    assert af.check_claims("실행은 76건입니다", ok, [RUNS]) == []
    bad = [{"kind": "value", "ref": "r1.total", "conditions": {"scope": "own"}}]
    text = " ".join(af.check_claims("실행은 75건입니다", bad, [RUNS]))
    assert "scope=own" in text and "값 76" in text
    assert af.claim_paths(ok) == {"r1": ["total"]}
    assert af.source_lines(["r1"], [RUNS], {"r1": ["total"]}) == ["조회: 조직 전체 · 어제 · 실행"]


SKILLS = af.result_record(
    "r1", "skill_list_own", {},
    '{"scope": "own_machines", "total": 6, "shown": 6,'
    ' "items": [{"name": "done-skill", "machine_name": "alice-pc", "enabled": true,'
    ' "inspection": {"risk": "low"}}]}',
)  # fmt: skip


def test_skill_topics_accept_skill_tool_results() -> None:
    """Skill 도구 결과는 skill_count·skill 주제로 통과한다(격리 실제 모델의 none 오분류)."""
    ok = [
        {"kind": "value", "topic": "skill_count", "ref": "r1.total"},
        {"kind": "value", "topic": "skill", "ref": "r1.items[0].name"},
        {"kind": "value", "topic": "skill", "ref": "r1.items[0].inspection.risk"},
        {"kind": "value", "topic": "skill", "ref": "r1.items[0]"},  # 항목 전체(목록의 한 Skill)
        {"kind": "value", "topic": "skill", "ref": "r1.items"},  # 목록 전체
    ]
    body = "설치된 Skill은 {r1.total}개입니다. {r1.items[0].name}"
    assert af.check_claims(body, ok, [SKILLS]) == []
    assert "skill_count" in af.FINAL_ANSWER_SCHEMA["function"]["parameters"]["properties"][
        "claims"]["items"]["properties"]["topic"]["enum"]


def test_skill_topics_keep_rule_table_strict() -> None:
    """새 주제도 허용 항목 밖이면 거절하고, 값이 있는데 none이라 하면 그대로 거절한다."""
    wrong_field = [{"kind": "value", "topic": "skill_count", "ref": "r1.items[0].name"}]
    assert af.check_claims("{r1.items[0].name}", wrong_field, [SKILLS])
    none_on_value = [{"kind": "value", "topic": "none", "ref": "r1.total"}]
    text = " ".join(af.check_claims("{r1.total}개", none_on_value, [SKILLS]))
    assert "'없음'이라고 할 수 없습니다" in text


def test_zero_value_may_be_written_as_none_in_words() -> None:
    """값 0은 숫자 대신 "없습니다"로 써도 통과한다. 0이 아닌 값은 계속 본문에 있어야 한다."""
    empty = af.result_record("r1", "monitor_runs_own", {}, '{"total": 0, "runs": []}')
    claims = [{"kind": "value", "topic": "run_count", "ref": "r1.total"}]
    assert af.check_claims("어제 실행은 없습니다.", claims, [empty]) == []
    text = " ".join(af.check_claims("실행은 없습니다.", claims, [RUNS]))
    assert "본문에 없습니다" in text
