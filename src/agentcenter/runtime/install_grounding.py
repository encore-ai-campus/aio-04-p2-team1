"""개인 설치 상태 답변의 근거 고정 (2026-12-13).

실제 모델이 `awaiting_inventory`를 "설치 확인됨"으로, 작업 `executing`을 "실행 중"으로 옮겼고
검증 모델도 통과시켰다. 그래서 설치 상태를 말하는 답은 모델 문장을 쓰지 않고 서버가
카드(같은 조회 결과)로 직접 작성한다. 아래 정규식은 문장의 참·거짓을 판정하지 않고, 서버 작성
답으로 보낼지(안전한 쪽)만 정한다.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from .assistant_spec import BOUNDARY_NOTICES
from .skill_cards import INSTALL_STATE_TEXT

STATUS_TOOL = "skill_install_status_own"
CATEGORY = "server_status"
EVIDENCE_LINE = f"근거: 조회 {STATUS_TOOL}"
_KST = ZoneInfo("Asia/Seoul")
_INSTALL_CLAIM = re.compile(
    r"(설치|install)[^\n.!?]{0,20}?"
    r"(완료|성공|상태|대기|실패|진행|중\b|됐|되었|끝났|installed|complet|success)"
    r"|(완료|성공)[^\n.!?]{0,12}설치",
    re.IGNORECASE,
)
_COMPLETION = re.compile(
    r"(설치|install)[^\n.!?]{0,20}?(완료|성공|끝났|됐|확인됨|확인됐|확인되었|installed|success)"
    r"|(완료|성공)[^\n.!?]{0,12}설치",
    re.IGNORECASE,
)
# "설치할 수 있는 …" 같은 탐색 질문은 설치 상태의 후속 질문이 아니다.
_FOLLOW_UP = re.compile(r"설치(?!할|\s*가능)|완료|성공|대기|install", re.IGNORECASE)
_UNSAFE = re.compile(r"[\x00-\x1f\x7f`*_<>\[\]()|#]")


def needs_server_answer(
    *,
    question: str,
    draft: str,
    status_tool_used: bool,
    status_tool_bound: bool,
    queried_before: bool,
    other_evidence: bool,
    detail_evidence: bool = False,
) -> bool:
    """이 답을 서버 작성 설치 상태 요약으로 바꿔야 하는가.

    detail_evidence: 본인 Skill 목록·상세·비교 결과도 읽었는가. 설치 상태를 묻지 않은 상세 질문에서
    모델이 상태 도구까지 부른 경우(격리 실제 모델: "done-skill 자세히 알려줘")는 답 전체를 상태
    요약으로 바꾸지 않고, 설치 완료를 주장할 때만 바꾼다."""
    rest = draft
    for notice in BOUNDARY_NOTICES:
        rest = rest.replace(notice, "")
    if status_tool_used:
        if detail_evidence and not _INSTALL_CLAIM.search(question):
            return bool(_COMPLETION.search(rest))
        return True
    if not status_tool_bound:
        return False
    # 정해진 안내만 있는 첫 답은 그대로 둔다. 안내에 다른 말을 덧붙였거나, 앞에서 상태를 조회한
    # 대화라면 아래 규칙을 똑같이 적용한다(안내 문장이 완료 주장의 통로가 되지 않게).
    if not rest.strip() and draft.strip() and not queried_before:
        return False
    # 앞에서 상태를 조회한 대화 — 다른 도구를 쓴 답이라도 설치 완료 주장은 그대로 두지 않는다.
    if queried_before and (_INSTALL_CLAIM.search(question) or _COMPLETION.search(rest)):
        return True
    if other_evidence:
        return False
    if queried_before:
        return bool(_FOLLOW_UP.search(f"{question}\n{rest}"))
    return bool(_INSTALL_CLAIM.search(question) or _INSTALL_CLAIM.search(rest))


def _name(value: Any, limit: int = 80) -> str:
    return _UNSAFE.sub("", str(value or "")).strip()[:limit]


def _observed(cards: list[dict[str, Any]]) -> str:
    try:
        ts = datetime.fromisoformat(str(cards[0].get("observed_at"))).astimezone(_KST)
    except (IndexError, ValueError):
        return ""
    return f"({ts:%Y-%m-%d %H:%M} KST 조회 기준)"


def summary(
    cards: list[dict[str, Any]],
    notices: list[dict[str, Any]],
    *,
    machine_names: dict[str, str],
    other_cards: bool,
    other_evidence: bool,
) -> str:
    """설치 상태 카드만으로 만든 답. 카드에 없는 사건·시각·식별자는 쓰지 않는다."""
    status_notices = {n.get("status") for n in notices if n.get("tool") == STATUS_TOOL}
    lines: list[str] = []
    if cards:
        done = sum(1 for c in cards if c.get("display") == "verified_installed")
        lines.append(f"본인이 동의한 개인 설치 요청 상태입니다{_observed(cards)}.")
        lines.append(
            f"조회한 최근 요청 {len(cards)}건 중 설치 완료가 확인된 요청은 {done}건입니다."
        )
        labels = []
        for card in cards:
            machine_id = str(card.get("machine_id") or "")
            where = [_name(machine_names.get(machine_id)), _name(card.get("source_id"))]
            label = _name(card.get("planned_folder_name")) or "이름 없는 요청"
            where_text = " · ".join(w for w in where if w)
            labels.append(f"{label} — {where_text}" if where_text else label)
        for card, label in zip(cards, labels, strict=True):
            if labels.count(label) > 1:  # 같은 이름·기기의 다른 요청을 섞지 않게 구분한다
                label = f"{label} · 요청 {_name(card.get('consent_id'))[:8]}"
            text = INSTALL_STATE_TEXT.get(str(card.get("display")), INSTALL_STATE_TEXT["unknown"])
            lines.append(f"- {label}: {text}")
    if "error" in status_notices:
        lines.append("설치 상태를 지금 확인할 수 없습니다. 잠시 후 다시 조회해 주세요.")
    if "not_found" in status_notices:
        lines.append("요청한 설치 요청을 본인 요청에서 찾지 못했습니다.")
    if not cards and not status_notices - {"empty"}:
        lines.append("동의한 개인 설치 요청이 없습니다.")
    if cards:
        lines.append(
            "동의·검사·라이선스 정보는 아래 카드를 확인하세요. 상태는 이후 달라질 수 있어 "
            "카드의 '현재 설치 상태 다시 조회'로 확인할 수 있습니다."
        )
    if other_cards:
        lines.append("함께 조회한 다른 결과도 아래 카드에 있습니다.")
    if other_evidence:
        lines.append("함께 물으신 다른 내용은 따로 다시 질문해 주세요.")
    # 서버 작성 답에도 출처를 밝힌다 — 근거 없는 한 줄 답이 루브릭 G1에서 실패했다
    # (2026-12-13 배포 #7 "동의한 개인 설치 요청이 없습니다.").
    lines.append(EVIDENCE_LINE)
    return "\n".join(lines)
