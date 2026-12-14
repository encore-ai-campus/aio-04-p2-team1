"""PriceTable 포팅 (phosphor-hud Pricing.swift) — spec 011 US3.

LiteLLM model_prices_and_context_window.json의 API 정가표를 서버가
하루 1회 가져와 usage_price_table에 캐시한다. 원본과 동일하게:

- candidates(): 소문자 → [..] 태그 제거 → 마지막 path segment →
  날짜/-latest 꼬리 제거 → anthropic//openai//gemini/ 프리픽스 변형
- suffixMatch: 마지막 segment 또는 `.`/`/` 접미 일치, rank
  (openai 직통 0 > openai/* 1 > 기타 4 > azure 지역 8)
- cost(): input*in + output*out + cacheRead*(cr ?? in) +
  cacheWrite*(cw ?? in); loggedCost가 있으면 그 값이 우선.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from .models import TokenUsage

logger = logging.getLogger("agentcenter.usage_hud.pricing")

SOURCE_URL = (
    "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
)
PRICE_TABLE_KEY = "litellm"
_REFRESH_AFTER = timedelta(hours=24)
_FETCH_TIMEOUT = 30.0

_TAG_RE = re.compile(r"\[[^\]]*\]$")
_DATE_RE = re.compile(r"([-@]\d{8}|-\d{4}-\d{2}-\d{2}|-latest)$")


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v)
        except ValueError:
            return None
    return None


def _dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


class PriceTable:
    """모델명 → {input,output,cache_read,cache_write} (USD/토큰)."""

    def __init__(self, prices: dict[str, dict[str, float | None]] | None = None) -> None:
        self.prices: dict[str, dict[str, float | None]] = prices or {}

    @classmethod
    def from_litellm_json(cls, data: bytes | str) -> PriceTable:
        """LiteLLM JSON 파싱 — input/output 비용이 있는 엔트리만 채택
        (키는 소문자 정규화, sample_spec 제외)."""
        try:
            root = json.loads(data)
        except (TypeError, ValueError, UnicodeDecodeError) as e:
            raise ValueError(f"litellm price table is not JSON: {e}") from e
        if not isinstance(root, dict):
            raise ValueError("litellm price table root must be an object")
        out: dict[str, dict[str, float | None]] = {}
        for key, val in root.items():
            if key == "sample_spec" or not isinstance(val, dict):
                continue
            inp = _num(val.get("input_cost_per_token"))
            outp = _num(val.get("output_cost_per_token"))
            if inp is None or outp is None:
                continue
            out[key.lower()] = {
                "input": inp,
                "output": outp,
                "cache_read": _num(val.get("cache_read_input_token_cost")),
                "cache_write": _num(val.get("cache_creation_input_token_cost")),
            }
        return cls(out)

    @property
    def is_empty(self) -> bool:
        return not self.prices

    @staticmethod
    def candidates(model: str) -> list[str]:
        """exact 조회용 후보 키 목록 — Swift candidates() 포팅."""
        m = model.strip().lower()
        out = [m]
        m2 = _TAG_RE.sub("", m)
        if m2 != m:
            m = m2
            out.append(m)
        if "/" in m:
            m = m.rsplit("/", 1)[1]
            out.append(m)
        m2 = _DATE_RE.sub("", m)
        if m2 != m:
            m = m2
            out.append(m)
        out += [f"anthropic/{m}", f"openai/{m}", f"gemini/{m}"]
        seen: set[str] = set()
        deduped: list[str] = []
        for k in out:
            if k not in seen:
                seen.add(k)
                deduped.append(k)
        return deduped

    def price(self, model: str) -> dict[str, float | None] | None:
        for key in self.candidates(model):
            p = self.prices.get(key)
            if p is not None:
                return p
        return self._suffix_match(model)

    def _suffix_match(self, model: str) -> dict[str, float | None] | None:
        cands = self.candidates(model)
        want = cands[0] if cands else model.lower()
        if not want:
            return None
        best_rank: int | None = None
        best: dict[str, float | None] | None = None
        for k, p in self.prices.items():
            last = k.rsplit("/", 1)[-1]
            if not (last == want or k.endswith("." + want) or k.endswith("/" + want)):
                continue
            if k == want or k == "openai/" + want:
                rank = 0
            elif (
                k.startswith("openai/") or k.startswith("openai.") or k.startswith("global.openai.")
            ):
                rank = 1
            elif (
                k.startswith("azure/eu/")
                or k.startswith("azure/apac/")
                or k.startswith("azure/us/")
            ):
                rank = 8
            else:
                rank = 4
            if best_rank is None or rank < best_rank:
                best_rank = rank
                best = p
        return best

    def cost(self, usage: TokenUsage, model: str) -> float | None:
        """API-equivalent USD — loggedCost 우선, 가격표 없으면 None."""
        if usage.logged_cost is not None:
            return usage.logged_cost
        p = self.price(model)
        if p is None:
            return None
        inp = p.get("input") or 0.0
        out = p.get("output") or 0.0
        cr = p.get("cache_read")
        cw = p.get("cache_write")
        return (
            usage.input * inp
            + usage.output * out
            + usage.cache_read * (cr if cr is not None else inp)
            + usage.cache_write * (cw if cw is not None else inp)
        )


def load_price_table(store: Any) -> PriceTable:
    """usage_price_table 캐시 → PriceTable."""
    row = store.get_price_table(PRICE_TABLE_KEY)
    if not row:
        return PriceTable()
    raw = row.get("prices_json")
    try:
        data = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except (TypeError, ValueError):
        return PriceTable()
    prices: dict[str, dict[str, float | None]] = {}
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, dict):
                prices[str(k)] = {
                    "input": _num(v.get("input")),
                    "output": _num(v.get("output")),
                    "cache_read": _num(v.get("cache_read")),
                    "cache_write": _num(v.get("cache_write")),
                }
    return PriceTable(prices)


def _fetched_at(store: Any) -> datetime | None:
    row = store.get_price_table(PRICE_TABLE_KEY)
    return _dt(row.get("fetched_at")) if row else None


def ensure_price_table(
    store: Any,
    *,
    fetch: Any = None,
    now: datetime | None = None,
) -> PriceTable:
    """24시간 지난 가격표를 지연 갱신 — 실패 시 마지막 캐시 유지.

    fetch: () -> bytes 주입 가능(테스트). 기본은 httpx로 LiteLLM JSON GET."""
    now = now or datetime.now(UTC)
    table = load_price_table(store)
    fetched = _fetched_at(store)
    fresh = fetched is not None and now - fetched < _REFRESH_AFTER
    if fresh and not table.is_empty:
        return table
    if fetch is None:

        def fetch() -> bytes:  # noqa: ANN202 — 지연 정의
            with httpx.Client(timeout=_FETCH_TIMEOUT) as client:
                resp = client.get(SOURCE_URL)
                resp.raise_for_status()
                return resp.content

    try:
        data = fetch()
        parsed = PriceTable.from_litellm_json(data)
    except Exception as e:  # 네트워크·파싱 실패 — 캐시 유지
        logger.warning("litellm price table refresh failed: %s", e)
        return table
    if parsed.is_empty:
        logger.warning("litellm price table refresh returned empty table")
        return table
    store.upsert_price_table(
        parsed.prices,
        key=PRICE_TABLE_KEY,
        fetched_at=now.isoformat(),
        source_url=SOURCE_URL,
    )
    return parsed
