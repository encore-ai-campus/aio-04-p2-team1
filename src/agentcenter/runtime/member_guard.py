"""질문에 다른 구성원의 이름·이메일이 있는지 서버가 먼저 확인한다(viewer 전용).

도구 묶음(`_own`만)은 데이터 범위를 코드로 막지만, 질문이 "누구에 대한 것인지"는 모델이 판단해
왔다. 모델이 이름을 무시하고 본인 자료로 답하는 일을 막으려고, 분명한 경우는 모델을 부르지 않고
정해진 안내로 끝낸다. 애매한 경우(본인이 말한 질문 속 이름 등)는 모델과 프롬프트 지침에 맡긴다.

- 확인 대상은 같은 조직의 구성원(표시 이름·이메일)이다. 구성원이 아닌 이름은 잡지 못한다.
- 질문에 1인칭 표현(내가·제가·나의 등)이 있으면 본인 질문일 수 있어 통과시킨다.
"""

from __future__ import annotations

import re
from typing import Any

from . import assistant_spec as spec

# 본인 이야기일 수 있는 표현 — 있으면 코드가 거절하지 않고 모델 판단에 맡긴다.
_FIRST_PERSON = re.compile(
    r"(?:^|\s)(?:내가|나의|나는|나도|제가|저의|저는|내|제|my|i)(?=\s|$)", re.IGNORECASE
)
_MIN_NAME_LEN = 2

REFUSAL_ANSWER = (
    f"{spec.BOUNDARY_NOTICES[4]} 이 챗봇에서는 질문하신 구성원의 기록을 확인할 수 없습니다.\n\n"
    "본인 기록이 궁금하시면 \"내가 어제 쓴 모델\"처럼 물어봐 주세요."
)


def _members(store: Any, organization_id: str) -> list[dict[str, str]]:
    with store.tx() as c:
        rows = c.execute(
            "SELECT mb.user_id, u.display_name, u.email FROM memberships mb"
            " LEFT JOIN users u ON u.id=mb.user_id"
            " WHERE mb.organization_id=? AND mb.status='active'",
            [organization_id],
        ).fetchall()
    return [
        {
            "user_id": str(r["user_id"]),
            "name": str(r["display_name"] or "").strip(),
            "email": str(r["email"] or "").strip(),
        }
        for r in rows
    ]


def _name_in(name: str, question: str) -> bool:
    """영문 이름은 단어 경계로('op'가 'operator'에 걸리지 않게), 한글 이름은 부분 일치로."""
    if name.isascii():
        return re.search(rf"(?<![a-z0-9]){re.escape(name)}(?![a-z0-9])", question) is not None
    return name in question


def mentioned_other_member(
    members: list[dict[str, str]], actor_user_id: str, text: str
) -> str:
    """질문에 본인이 아닌 구성원의 이름·이메일이 있으면 그 표시 이름(없으면 이메일), 없으면 ''."""
    question = str(text or "").strip().lower()
    if not question or _FIRST_PERSON.search(question):
        return ""
    for m in members:
        if m["user_id"] == actor_user_id:
            continue
        name, email = m["name"].lower(), m["email"].lower()
        if len(name) >= _MIN_NAME_LEN and _name_in(name, question):
            return m["name"]
        if email and email in question:
            return m["name"] or m["email"]
    return ""


def other_member_in_question(store: Any, organization_id: str, actor: str, text: str) -> str:
    """구성원을 읽어 `mentioned_other_member`를 적용한다. 조회 실패는 통과(모델에 맡김)."""
    if not actor.startswith("user:") or not actor[5:]:
        return ""
    try:
        members = _members(store, organization_id)
    except Exception:
        return ""
    return mentioned_other_member(members, actor[5:], text)
