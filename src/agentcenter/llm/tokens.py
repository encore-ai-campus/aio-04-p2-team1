"""토큰 계수 — tiktoken 기반 추정 (llm/budget 비용 상한의 입력).

계약:
- count_tokens는 실패해도 예외를 던지지 않는다 — 인코딩 조회·인코딩
  자체 오류 시 문자수/4 휴리스틱으로 폴백한다(예산 추정은 정확도보다
  가용성이 우선 — 과소 추정으로 상한을 넘기는 것보다 과대 추정이 안전).
- tiktoken은 선택 의존이 아니라 필수 의존이지만, 인코딩 파일 다운로드가
  오프라인 환경에서 실패할 수 있어 이중 폴백을 유지한다.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger("agentcenter.llm.tokens")

_encodings: dict[str, Any] = {}


def _encoding(model: str = "") -> Any | None:
    """모델별 인코딩 조회 — 실패 시 None(호출부가 휴리스틱 사용)."""
    try:
        import tiktoken
    except Exception:
        return None
    name = model or "gpt-4o"
    if name in _encodings:
        return _encodings[name]
    try:
        enc = tiktoken.encoding_for_model(name)
    except Exception:
        try:
            enc = tiktoken.get_encoding("cl100k_base")
        except Exception:
            logger.debug("tiktoken encoding unavailable", exc_info=True)
            return None
    _encodings[name] = enc
    return enc


def count_tokens(text: str, *, model: str = "") -> int:
    """텍스트의 토큰 수 추정 — 정확한 BPE 계수 우선, 실패 시 len/4."""
    if not text:
        return 0
    enc = _encoding(model)
    if enc is not None:
        try:
            return len(enc.encode(text))
        except Exception:
            logger.debug("tiktoken encode failed", exc_info=True)
    return max(1, len(text) // 4)
