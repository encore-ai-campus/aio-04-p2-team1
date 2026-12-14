"""레이더 검색의 주제 되묻기와 연결 상태 안내 방어 (2026-12-13).

실제 모델이 radar_search가 묶인 요청에 "아직 연결되지 않았습니다"라고 답했고, 안내 문장이 들어
있다는 이유로 검증 없이 통과했다. 연결 여부의 정본은 이번 요청에 실제로 묶인 도구다.
문장 검사는 참·거짓 판정이 아니라 서버의 되묻기·교정 경로로 보낼지만 정한다.
"""

from __future__ import annotations

import re
from typing import Any

SEARCH_TOOL = "radar_search"
CLARIFY_ANSWER = "어떤 용도의 스킬을 찾으시나요? 예: 코드 리뷰, 문서 정리, 테스트 자동화."
FALLBACK_ANSWER = "레이더 검색 결과를 정리하지 못했습니다. 찾는 용도나 주제를 다시 말씀해 주세요."
CORRECTION = (
    "[검증 피드백] 이번 요청에는 radar_search가 연결돼 있습니다. 레이더가 연결되지 않았다고 "
    "답하지 마세요. 검색 주제가 있으면 radar_search를 호출해 결과로 답하고, 주제가 없으면 어떤 "
    "용도의 스킬을 찾는지 되물으세요. 이전 답변은 언급하지 마세요."
)
# 레이더 전체가 미연결이라는 주장만. "의미 검색은 연결되지 않았습니다" 같은 부분 제약은 아니다.
_UNCONNECTED = re.compile(
    r"(스킬\s*)?레이더\s*(조회|검색|기능|도구)?\s*(은|는|이|가)?\s*(아직\s*)?(이\s*챗봇에(는)?\s*)?"
    r"(연결(되어\s*있|돼\s*있|되|돼)?지\s*(는\s*)?않|연결(되어\s*있|돼\s*있)지\s*않|미연결"
    r"|지원(되|하)지\s*않)"
)
_INSTALLED = re.compile(r"설치(된|한|되어|돼)|내\s|내가|상태|사용|적용|비교")
_DISCOVERY = re.compile(r"설치할|설치\s*가능|쓸\s?만|추천|찾아|레이더|새로운|좋은|괜찮은|유용한")
_SKILL = re.compile(r"스킬|skill", re.IGNORECASE)
_WORD = re.compile(r"[가-힣A-Za-z0-9+#.\-]+")
# 검색 주제가 아닌 말 — 이것만 남으면 주제가 없는 것이다. 모르는 말은 주제로 본다.
_GENERIC = re.compile(
    r"(설치(할|하기)?(만한)?|가능(한|할까)?|수|있(는|을|나|어|니|나요|는지)?|만한|쓸|쓸만한"
    r"|좋은|괜찮은|유용한|새로운|새|추천(해|할)?(줘|주세요|해줘|해주세요|만한)?"
    r"|해?(줘|주세요|줄래|주라)|찾(아|아줘|아주세요|아볼래|아봐|고\s*싶어)(줘|주세요)?"
    r"|보여(줘|주세요|줄래|달라)?|알려(줘|주세요)?|검색(해)?(줘|주세요)?"
    r"|(스킬|skills?)(들)?(을|이|은|도|를)?|(스킬)?레이더(에서|의)?|목록(을|이)?"
    r"|뭐(가)?|어떤(게|거)?|거|것|좀|나|나한테|내게|나에게|한번|할|에서|중(에|에서)?|관련(된|한)?)",
    re.IGNORECASE,
)


def topic_words(text: str) -> list[str]:
    return [
        w for w in (t.strip(".") for t in _WORD.findall(text)) if w and not _GENERIC.fullmatch(w)
    ]


def is_topicless_discovery(question: str) -> bool:
    """설치할·쓸 만한 스킬을 찾는데 용도나 주제가 없는 질문."""
    q = question.strip()
    return bool(
        len(q) <= 80
        and _SKILL.search(q)
        and _DISCOVERY.search(q)
        and not _INSTALLED.search(q)
        and not topic_words(q)
    )


def claims_radar_unconnected(text: str) -> bool:
    return bool(_UNCONNECTED.search(text))


_UNSAFE = re.compile(r"[\x00-\x1f\x7f`*_<>\[\]()|#]")
_ACCESS_REASONS = {
    "collector_offline": "조직의 수집기가 오프라인입니다.",
    "connection_expired": "조직의 수집기 연결이 만료됐습니다.",
    "machine_not_registered": "조직에 연결된 수집기 기기가 없습니다.",
    "permission_denied": "레이더를 볼 권한이 확인되지 않았습니다.",
    "lookup_failed": "수집기 연결 상태를 지금 확인하지 못했습니다.",
}


def _name(value: Any) -> str:
    return _UNSAFE.sub("", str(value or "")).strip()[:80]


def search_answer(
    results: list[dict[str, Any]], cards: list[dict[str, Any]], *, other_cards: bool
) -> str:
    """레이더 검색만 한 답 — 모델 문장 대신 결과 상태와 후보 이름으로 쓴다.

    후보를 '설치할 수 있다'고 말하지 않고, 빈 결과·접근 조건·오류를 서로 구분한다."""
    done = [r for r in results if r.get("status") == "completed"]
    queries = ", ".join(
        dict.fromkeys(f"'{_name(r.get('query'))}'" for r in done if _name(r.get("query")))
    )
    lines: list[str] = []
    if cards:
        lines.append(f"{queries} 키워드로 찾은 검토 후보입니다.".strip())
        for card in cards:
            if card.get("kind") == "radar_repo":
                lines.append(f"- {_name(card.get('repo'))} — 레이더 저장소")
            else:
                lines.append(f"- {_name(card.get('name')) or '이름 없는 자산'} — 저장된 Skill 자산")
        lines.append(
            "설치할 수 있다고 확인된 목록이 아닙니다. 설치 조건은 후보를 골라 확인을 요청해 주세요."
        )
        lines.append("검색은 키워드 일치이며 의미 검색은 아닙니다.")
    elif done:
        lines.append(f"{queries} 키워드와 일치하는 후보를 찾지 못했습니다. 다른 주제로 찾아볼까요?")
        topics = [_name(topic) for topic in done[-1].get("example_topics") or []][:3]
        if topics:
            lines.append(f"지금 수집된 주제 예: {', '.join(topics)}")
    blocked = [r for r in results if r.get("status") == "collector_required"]
    if blocked:
        reason = _ACCESS_REASONS.get(str(blocked[-1].get("reason")), "")
        lines.append(f"레이더 검색은 조직에 수집기가 연결돼 있어야 합니다. {reason}".strip())
    if any(r.get("status") not in ("completed", "collector_required") for r in results):
        lines.append("지금은 레이더를 조회할 수 없습니다. 잠시 후 다시 시도해 주세요.")
    if other_cards:
        lines.append("함께 조회한 다른 결과도 아래 카드에 있습니다.")
    return "\n".join(lines) or FALLBACK_ANSWER
