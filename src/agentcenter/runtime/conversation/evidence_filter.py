"""대화 검색 결과의 근거 걸러내기 — 답의 근거로 쓰면 안 되는 턴을 뺀다(담당: Claude, 1213-LG28).

검색 엔진(`search.py`: 임베딩·SQL·순위·중복 억제·시간 예산, 담당 Codex)과 분리한다. 규칙은
답 채점(28번 §3.1 G6·X5)에서 나오고, 검색 엔진은 본문 불러오기 직후 `filter_sources` 하나만 부른다.
"""

from __future__ import annotations

import re
from typing import Any

_ECHO_STRIP = re.compile(r"[\W_]+")
_ECHO_MIN_CHARS = 10
_QUESTION_ITEM = re.compile(
    r"(?m)^\s*(?:\d+[.)]|[-*]|\|(?:[^|\n]{0,12}\|)?)\s*\**[`\"「]?([^\n`|]{4,120}?)\?"
)
_QUESTION_CONTEXT = re.compile(
    r"테스트|시험|재시작|질문\s*(?:예시|줘|목록|해\s*(?:주세요|봐))|질문해|물어보"
)
_RUBRIC_CODE = re.compile(r"\b(?:G\d{1,2}|R[1-8]|X\d{1,2})\b")
_REPORT_CONTEXT = re.compile(r"평가|채점|루브릭")
_REPORT_MIN_CODES = 5


def echo_key(text: str) -> str:
    """공백·문장부호를 뺀 비교 키. 짧은 질문(10자 미만)은 우연히 겹치므로 빈 키."""
    key = _ECHO_STRIP.sub("", text)
    return key if len(key) >= _ECHO_MIN_CHARS else ""


def is_question_list(turn: dict[str, Any]) -> bool:
    """시험할 질문 목록을 주고받은 턴인가 — 번호 목록·표의 질문 2개 이상 + '질문' + 시험 맥락.

    운영 대화 2,328턴 실측: 해당 38턴이 모두 챗봇 시험 질문 목록이었고, 학습 세션의 질문형 소제목
    (예: '2. 왜 사용할까?')은 시험 맥락 조건으로 걸리지 않았다(조건 없이는 42턴 오탐)."""
    user = str(turn.get("user_text") or "")
    answer = str(turn.get("final_answer_text") or "")
    return (
        len(_QUESTION_ITEM.findall(answer)) >= 2
        and ("질문" in answer or "문항" in answer)
        and bool(_QUESTION_CONTEXT.search(user) or _QUESTION_CONTEXT.search(answer[:400]))
    )


def is_eval_report(turn: dict[str, Any]) -> bool:
    """챗봇 평가 보고 턴인가 — 루브릭 항목 코드(G·R·X) 5종 이상 + 평가·채점·루브릭 맥락.

    운영 2,352턴 실측: 5종 이상 5턴(루브릭 작성·Codex 평가 보고 5bceb86b 등)이 모두 평가 보고.
    4종짜리 4턴은 담당 분담 같은 실제 결정 기록이 섞여 있어 제외 기준에서 뺐다."""
    user = str(turn.get("user_text") or "")
    answer = str(turn.get("final_answer_text") or "")
    return len(set(_RUBRIC_CODE.findall(answer))) >= _REPORT_MIN_CODES and bool(
        _REPORT_CONTEXT.search(user) or _REPORT_CONTEXT.search(answer[:600])
    )


def _is_meta(turn: dict[str, Any]) -> bool:
    return is_question_list(turn) or is_eval_report(turn)


def filter_sources(
    rows: list[dict[str, Any]], echo_text: str, diag: dict[str, Any]
) -> list[dict[str, Any]]:
    """본문(user_text·final_answer_text)이 붙은 후보에서 근거가 될 수 없는 턴을 뺀다.

    - 답 본문에 지금 질문 원문을 그대로 담은 턴: 질문을 인용한 기록이지 근거가 아님(항상 제외).
    - 질문 목록(시험 안내)·평가 보고 턴: 표현이 달라도 걸린다 — 다른 후보가 남을 때만 제외(G10).
    뺀 수는 진단에 `question_echo_excluded`·`question_list_excluded`로 남긴다."""
    echo = echo_key(echo_text)
    kept = []
    for row in rows:
        if echo and echo in echo_key(str(row.get("final_answer_text") or "")):
            diag["question_echo_excluded"] = diag.get("question_echo_excluded", 0) + 1
            continue
        kept.append(row)
    listed = [r for r in kept if _is_meta(r)]
    if listed and len(listed) < len(kept):
        kept = [r for r in kept if not _is_meta(r)]
        diag["question_list_excluded"] = len(listed)
    return kept
