from __future__ import annotations

import pytest

from agentcenter.runtime.member_guard import REFUSAL_ANSWER, mentioned_other_member

MEMBERS = [
    {"user_id": "u1", "name": "김철수", "email": "kim@example.com"},
    {"user_id": "u2", "name": "Demo Viewer", "email": "demo@example.invalid"},
    {"user_id": "u3", "name": "나", "email": ""},
    {"user_id": "u4", "name": "op", "email": ""},
]


@pytest.mark.parametrize(
    "text",
    [
        "김철수가 어제 쓴 코덱스 모델 알려줘",
        "어제 demo viewer가 사용한 모델명이 뭐야?",
        "demo@example.invalid 의 비용",
    ],
)
def test_other_member_named_is_caught(text: str) -> None:
    assert mentioned_other_member(MEMBERS, "u9", text)


@pytest.mark.parametrize(
    "text",
    [
        "내가 어제 사용한 코덱스 모델 알려줘",
        "내 비용 알려줘",
        "제가 어제 김철수와 나눈 대화",
        "내일 일정 알려줘",
        "어제 세션 목록",
        "",
    ],
)
def test_first_person_or_no_name_passes_to_model(text: str) -> None:
    assert mentioned_other_member(MEMBERS, "u9", text) == ""


def test_own_name_is_not_other_member() -> None:
    assert mentioned_other_member(MEMBERS, "u1", "김철수 어제 비용") == ""


def test_short_names_are_ignored() -> None:
    assert mentioned_other_member(MEMBERS, "u9", "나 어제 뭐 했지") == ""


def test_refusal_text_uses_standard_notice() -> None:
    assert "관리자(operator)만 조회할 수 있습니다" in REFUSAL_ANSWER


def test_ascii_names_match_whole_words_only() -> None:
    assert mentioned_other_member(MEMBERS, "u9", "operator 목록 보여줘") == ""
    assert mentioned_other_member(MEMBERS, "u9", "op가 어제 쓴 모델") == "op"
