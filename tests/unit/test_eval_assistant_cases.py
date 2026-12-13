"""사례 평가 채점(1213-LG29) — 저장된 실행 기록만으로 G 항목을 판정한다(AI·DB 없음)."""

from scripts import eval_assistant_cases as ec


def test_score_flags_detail_tool_clarify_and_question_list_citation() -> None:
    detail = ec.score(
        {"expected": "followup", "forbidden_tools": ["monitor_session_detail_"]},
        {"status": "completed", "answer": "답\n근거\n- 「A」", "agent_ai": 3,
         "tools": ["monitor_session_detail_own", "conversation_search_own"]},
    )  # fmt: skip
    assert not detail["pass"] and detail["g"]["G8"] == "실패"
    asked = ec.score({"expected": "clarify"}, {"status": "completed", "tools": [],
                                               "answer": "어떤 내용인지 알려 주세요."})  # fmt: skip
    assert asked["pass"] and asked["g"]["G10"] == "통과"
    listing = {"turn_id": "t" * 32, "user_text": "테스트할 질문 줘",
               "final_answer_text": "질문 목록\n1. 쿠버네티스 얘기했어?\n2. 언제였어?"}  # fmt: skip
    rec = {"status": "completed", "tools": [], "answer": "있음\n근거\n- x", "cited": [listing]}
    polluted = ec.score({"expected": "answer"}, rec)
    assert polluted["g"]["G6"] == "실패"
