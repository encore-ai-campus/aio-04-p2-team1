"""사용량 기록 — usage_reported 이벤트 → usage_records (spec 005 US2, T024).

규칙 (17 §8, spec US2):
- 토큰 필드 미수집은 NULL로 저장한다 — 0으로 집계·대체 금지(null≠0).
- estimated_cost는 명시 정밀도의 십진 문자열 — 부동소수 반올림 없음.
- 공급자 청구액(actual)과 에이전트 추정치(estimated)는 currency·
  pricing_version·evidence로 구분한다 — 여기서는 커넥터 실측 경로이므로
  evidence='observed'.
- 재투영(동일 run_id+event_id)은 UNIQUE 제약 + INSERT OR IGNORE로 차단.
"""

from __future__ import annotations

import json
import math
from decimal import Decimal, InvalidOperation
from typing import Any


def _payload_dict(payload_raw: str) -> dict[str, Any]:
    try:
        data = json.loads(payload_raw or "{}")
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _tok(usage: dict[str, Any], key: str) -> int | None:
    v = usage.get(key)
    if v is None:
        return None
    try:
        # bool은 int 서브클래스라 명시 배제, 비정수 float는 절삭하지 않고
        # 미기록 처리(1.9→1 같은 조용한 데이터 오염 방지).
        if isinstance(v, bool) or (isinstance(v, float) and not v.is_integer()):
            return None
        iv = int(v)
    except (TypeError, ValueError):
        return None
    return iv if iv >= 0 else None


def _cost_str(v: Any) -> str | None:
    """estimated_cost 정규화 — 수치로 해석 불가한 값은 None(미기록).

    계약은 "명시 정밀도의 십진 문자열" — dict/list 등 비수치가
    str()로 저장돼 downstream 합산을 깨는 것을 막는다. float는
    shortest-repr, 문자열은 Decimal 파싱 가능해야 한다."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(v) if math.isfinite(v) else None
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        try:
            d = Decimal(s)
        except InvalidOperation:
            return None
        # NaN/sNaN/Infinity는 파싱되지만 합산을 깨므로 거부.
        if not d.is_finite():
            return None
        return s
    return None


def record_usage_event(
    store: Any,
    *,
    organization_id: str,
    run_id: str,
    event_row: dict[str, Any],
) -> dict[str, Any] | None:
    """usage_reported 이벤트 1건 → usage_records 1행(중복 시 None)."""
    payload = _payload_dict(event_row.get("payload") or "{}")
    usage_raw = payload.get("usage")
    usage: dict[str, Any] = usage_raw if isinstance(usage_raw, dict) else payload

    cost = usage.get("estimated_cost")
    return store.insert_usage_record(
        organization_id=organization_id,
        run_id=run_id,
        event_id=str(event_row.get("id") or ""),
        input_tokens=_tok(usage, "input_tokens"),
        output_tokens=_tok(usage, "output_tokens"),
        cached_tokens=_tok(usage, "cached_tokens"),
        estimated_cost=_cost_str(cost),
        currency=str(usage.get("currency") or ""),
        pricing_version=str(usage.get("pricing_version") or ""),
        evidence="observed",  # 커넥터 실측 경로
        response_model=(str(payload["response_model"]).strip() or "unknown"
                        if isinstance(payload.get("response_model"), str) else None),
    )
