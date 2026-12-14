"""원문 근거 설명 — 최종 답의 근거 줄을 사용자가 알아볼 수 있는 목록으로 바꾼다(2026-12-11).

근거 검사(`ToolRegistry.ground_conversation_answer`)를 통과한 답은 끝에
`근거: 세션 <id> · 턴 <n> · "인용"` 줄을 갖는다. 이 줄은 원문 대조와 평가가 쓰는 기준이라
그대로 두고, 화면에는 이 모듈이 만든 목록(대화 제목·AI 도구·발화 시각·발화자·인용)을
함께 내보낸다. 답 문장만으로 다시 만들 수 있으므로 별도 저장 없이 읽을 때 계산한다 —
예전 답에도 적용된다.

권한: 조회는 같은 조직·같은 세션·같은 턴 번호로만 한다. 답은 실행 당시 권한으로 읽은
원문에서 나온 것이고, 이 목록은 그 출처의 제목·시각 같은 설명만 더한다.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

_LINE = re.compile(
    r"^\s*(?:[-*]\s*)?근거\s*:\s*세션\s+([A-Za-z0-9_-]+)\s*·\s*턴\s*(\d+)\s*·\s*[\"“](.+)[\"”]\s*$"
)
_MAX_ITEMS = 10
_KST = timezone(timedelta(hours=9))

# client_name 접두 → 화면 이름. 위에서부터 먼저 맞는 항목을 쓴다.
_TOOL_NAMES: tuple[tuple[str, str], ...] = (
    ("claude-code", "Claude Code"),
    ("claude", "Claude"),
    ("codex", "Codex"),
    ("antigravity", "Antigravity"),
    ("opencode", "OpenCode"),
)
SPEAKER_LABELS = {"user": "사용자 질문", "assistant": "AI 답변"}


def citation_lines(answer: str) -> list[tuple[str, int, str]]:
    """답에서 근거 줄 (세션 id, 턴 번호, 인용)을 순서대로. 같은 근거는 한 번만."""
    out: list[tuple[str, int, str]] = []
    for line in str(answer or "").splitlines():
        m = _LINE.match(line)
        if m and (m[1], int(m[2]), m[3]) not in out:
            out.append((m[1], int(m[2]), m[3]))
    return out[:_MAX_ITEMS]


def tool_name(client_name: str, surface: str = "") -> str:
    name = str(client_name or "")
    label = next((v for k, v in _TOOL_NAMES if name.startswith(k)), name)
    if label and str(surface or "") == "desktop-app":
        return f"{label} 데스크톱"
    return label


def kst_label(value: Any) -> str:
    """ISO 시각 → '2026-12-10 23:23'(한국 시간). 해석할 수 없으면 빈 값."""
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(_KST).strftime("%Y-%m-%d %H:%M")


def _speaker(quote: str, row: dict[str, Any]) -> str:
    plain = quote.replace("`", "")
    for field, who in (
        ("user_text", "user"),
        ("final_answer_text", "assistant"),
        ("commentary_text", "assistant"),
    ):
        text = str(row.get(field) or "")
        if quote in text or (plain and plain in text.replace("`", "")):
            return who
    return ""


def describe_citations(store: Any, organization_id: str, answer: str) -> list[dict[str, Any]]:
    """근거 줄 → 화면용 목록. 출처를 찾지 못한 줄도 인용은 남긴다(설명만 빈 값)."""
    lines = citation_lines(answer)
    if not lines:
        return []
    items: list[dict[str, Any]] = []
    for index, (session_id, turn_no, quote) in enumerate(lines, start=1):
        row: dict[str, Any] = {}
        try:
            found = store._conn.execute(
                "SELECT t.user_text,t.commentary_text,t.final_answer_text,t.occurred_at,"
                "s.title,a.client_name,a.surface "
                "FROM conversation_turns t "
                "LEFT JOIN agent_sessions s ON s.id=t.agent_session_id "
                "AND s.organization_id=t.organization_id "
                "LEFT JOIN agents a ON a.id=s.agent_id AND a.organization_id=t.organization_id "
                "WHERE t.organization_id=? AND t.agent_session_id=? AND t.turn_no=? "
                "ORDER BY t.updated_at DESC LIMIT 1",
                (organization_id, session_id, turn_no),
            ).fetchall()
            row = dict(found[0]) if found else {}
        except Exception:  # 설명은 부가 정보 — 조회 실패가 답 표시를 막지 않는다
            row = {}
        speaker = _speaker(quote, row) if row else ""
        items.append(
            {
                "index": index,
                "session_id": session_id,
                "turn_no": turn_no,
                "session_title": str(row.get("title") or ""),
                "tool": tool_name(str(row.get("client_name") or ""), str(row.get("surface") or "")),
                "occurred_at": kst_label(row.get("occurred_at")) if row else "",
                "speaker": speaker,
                "speaker_label": SPEAKER_LABELS.get(speaker, ""),
                "quote": quote,
            }
        )
    return items
