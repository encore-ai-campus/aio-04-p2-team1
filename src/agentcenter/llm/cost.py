"""LLM 호출 비용 환산 — usage_hud 가격표(LiteLLM 정가) × 토큰 사용량.

계약:
- 가격표는 usage_price_table 캐시에 있는 것만 사용한다 — 네트워크
  fetch·가격표 갱신은 호출부(app lifespan의 ensure_price_table)가
  담당하고, 이 모듈은 저장소 조회만 한다. 가격표가 없거나 모델이
  미등록이면 None을 반환한다 — 비용을 지어내지 않는다(0이 아니라
  None: '무료'와 '미상'을 구분해 상한 검사의 보수성을 지킨다).
- store가 없거나 조회가 실패하면 None — 분석 경로는 store가 항상
  있지만 테스트 fake store는 가격표 메서드가 없을 수 있다.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger("agentcenter.llm.cost")


def _price_table(store: Any) -> Any | None:
    try:
        from ..services.usage_hud.pricing import load_price_table

        table = load_price_table(store)
        return None if table.is_empty else table
    except Exception:
        logger.debug("price table unavailable", exc_info=True)
        return None


def call_cost_usd(
    store: Any,
    model: str,
    usage: dict[str, int],
) -> float | None:
    """usage{tokens_in,tokens_out} × 모델 가격 → USD. 미상이면 None."""
    table = _price_table(store)
    if table is None:
        return None
    price = table.price(model or "")
    if not price:
        return None
    inp = price.get("input") or 0.0
    out = price.get("output") or 0.0
    return (
        float(usage.get("tokens_in") or 0) * inp
        + float(usage.get("tokens_out") or 0) * out
    )


def estimate_input_cost_usd(
    store: Any,
    model: str,
    text: str,
) -> float | None:
    """호출 전 입력 토큰(tiktoken 추정) × 입력 단가 — 사전 비용 추정.

    출력 토큰은 호출 전 알 수 없으므로 입력분만 추정한다 —
    before_llm_call의 est_cost_usd는 보수적 하한이다."""
    table = _price_table(store)
    if table is None:
        return None
    price = table.price(model or "")
    if not price:
        return None
    from .tokens import count_tokens

    return count_tokens(text, model=model) * float(price.get("input") or 0.0)
