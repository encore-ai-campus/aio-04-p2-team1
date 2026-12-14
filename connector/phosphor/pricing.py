"""LiteLLM 가격표 — phosphor-hud Pricing.swift 포팅 (spec 011 T017).

`model_prices_and_context_window.json`에서 모델별 input/output/cache 단가
(USD/토큰)를 읽는다. 없는 모델은 가격을 추측하지 않는다 — logged_cost가
있으면 항상 그것이 우선한다.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.request
from dataclasses import dataclass
from typing import TYPE_CHECKING

from connector.phosphor import _core as core

if TYPE_CHECKING:
    from connector.phosphor.logscanner import TokenUsage

logger = logging.getLogger("agentcenter.phosphor.pricing")

SOURCE_URL = (
    "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
)
FETCH_TIMEOUT = 30.0


@dataclass(frozen=True)
class ModelPrice:
    """USD per token."""

    input: float
    output: float
    cache_read: float | None = None
    cache_write: float | None = None


class PriceTable:
    """모델명 → ModelPrice. 정확 일치 → 후보 변형 → 접미사 매칭 순."""

    last_raw: bytes | None = None  # fetch() 성공 시 원본 바이트(캐시 저장용)

    def __init__(self, prices: dict[str, ModelPrice] | None = None) -> None:
        self.prices: dict[str, ModelPrice] = prices or {}

    # -- 생성 ----------------------------------------------------------------

    @classmethod
    def from_json(cls, data: bytes | str) -> PriceTable:
        """LiteLLM JSON → PriceTable. sample_spec 키는 제외."""
        try:
            root = json.loads(data)
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise ValueError("litellm prices: not JSON") from e
        if not isinstance(root, dict):
            raise ValueError("litellm prices: not an object")
        out: dict[str, ModelPrice] = {}
        for k, v in root.items():
            if k == "sample_spec" or not isinstance(v, dict):
                continue
            i = core.num(v.get("input_cost_per_token"))
            o = core.num(v.get("output_cost_per_token"))
            if i is None or o is None:
                continue
            out[k.lower()] = ModelPrice(
                input=i,
                output=o,
                cache_read=core.num(v.get("cache_read_input_token_cost")),
                cache_write=core.num(v.get("cache_creation_input_token_cost")),
            )
        cls.last_raw = data if isinstance(data, bytes) else data.encode("utf-8")
        return cls(out)

    @classmethod
    def fetch(cls, *, timeout: float = FETCH_TIMEOUT) -> PriceTable | None:
        """공개 LiteLLM 파일 fetch — 실패 시 None(이전 캐시 유지)."""
        try:
            req = urllib.request.Request(  # noqa: S310 — 고정 공개 URL
                SOURCE_URL, headers={"User-Agent": "agentcenter/usage-hud"}
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                data = resp.read()
            return cls.from_json(data)
        except Exception as e:  # noqa: BLE001 — 네트워크/파싱 모든 실패는 캐시 폴백
            logger.warning("litellm prices fetch failed: %s", type(e).__name__)
            return None

    @property
    def is_empty(self) -> bool:
        return not self.prices

    # -- 조회 ----------------------------------------------------------------

    def price_for(self, model: str) -> ModelPrice | None:
        """정확 일치 → 후보 변형 → suffixMatch 순으로 가격 탐색."""
        for key in self.candidates(model):
            p = self.prices.get(key)
            if p is not None:
                return p
        return self._suffix_match(model)

    def _suffix_match(self, model: str) -> ModelPrice | None:
        want = (self.candidates(model) or [model.lower()])[0]
        if not want:
            return None
        best: tuple[int, ModelPrice] | None = None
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
            if best is None or rank < best[0]:
                best = (rank, p)
        return best[1] if best else None

    @staticmethod
    def candidates(model: str) -> list[str]:
        """모델명 변형 후보 — Swift candidates()와 동일 순서·중복 제거."""
        m = model.lower().strip()
        out = [m]
        r = re.search(r"\[[^\]]*\]$", m)
        if r:
            m = m[: r.start()]
            out.append(m)
        if "/" in m:
            m = m.rsplit("/", 1)[-1]
            out.append(m)
        for pattern in (r"[-@]\d{8}$", r"-\d{4}-\d{2}-\d{2}$", r"-latest$"):
            r = re.search(pattern, m)
            if r:
                m = m[: r.start()]
                out.append(m)
        out += [f"anthropic/{m}", f"openai/{m}", f"gemini/{m}"]
        return list(dict.fromkeys(out))

    # -- 비용 ----------------------------------------------------------------

    def cost(self, usage: TokenUsage, model: str) -> float | None:
        """API 환산 비용 USD — logged_cost 우선, 가격 없으면 None."""
        if usage.logged_cost is not None:
            return usage.logged_cost
        p = self.price_for(model)
        if p is None:
            return None
        return (
            usage.input * p.input
            + usage.output * p.output
            + usage.cache_read * (p.cache_read if p.cache_read is not None else p.input)
            + usage.cache_write * (p.cache_write if p.cache_write is not None else p.input)
        )
