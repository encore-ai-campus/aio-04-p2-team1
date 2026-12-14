"""SV08-4 / D32 — 프롬프트 인젝션 탐지 결과를 감사·응답용 값으로 만든다.

- 탐지 규칙은 `radar.guards.detect_injection`을 그대로 쓴다.
  가져다 쓰기만 하고 규칙은 바꾸지 않는다.
- 원문은 절대 담지 않는다. 결과는 **패턴 이름**과 출처(`user_input`/`tool_result`)뿐이다.
- 대응은 차단이 아니라 표시다. 실행 여부는 바꾸지 않고, 모델 입력은 기존 살균·경계 블록이 막는다.
"""

from __future__ import annotations

from typing import Any

from ..radar.guards import detect_injection

AUDIT_ACTION = "runtime_injection_detected"
SOURCE_USER_INPUT = "user_input"
SOURCE_TOOL_RESULT = "tool_result"
_SOURCES = frozenset({SOURCE_USER_INPUT, SOURCE_TOOL_RESULT})


def scan(text: str | None) -> list[str]:
    """매칭된 패턴 이름을 중복 없이 정렬해 돌려준다. 원문은 돌려주지 않는다."""
    return sorted(set(detect_injection(str(text or ""))))


def flag(source: str, patterns: list[str]) -> dict[str, Any] | None:
    """화면 표시용 값 — 탐지가 없으면 None."""
    if not patterns:
        return None
    if source not in _SOURCES:
        raise ValueError(f"unknown injection source: {source}")
    return {"source": source, "patterns": list(patterns)}


def audit_details(source: str, patterns: list[str], **ids: str) -> dict[str, Any]:
    """감사 details — 출처·패턴 이름·식별자만. 식별자 외 값은 받지 않는다."""
    details: dict[str, Any] = {"source": source, "patterns": list(patterns)}
    details.update({k: str(v or "") for k, v in ids.items()})
    return details
