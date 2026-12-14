"""pricing.py 테스트 — LiteLLM 파싱·candidates·suffixMatch·cost."""

from __future__ import annotations

import json

import pytest
from connector.phosphor.logscanner import TokenUsage
from connector.phosphor.pricing import ModelPrice, PriceTable

LITELLM_SAMPLE = {
    "sample_spec": {"ignore": True},
    "claude-opus-4-1": {
        "input_cost_per_token": 1.5e-5,
        "output_cost_per_token": 7.5e-5,
        "cache_read_input_token_cost": 1.5e-6,
        "cache_creation_input_token_cost": 1.8e-5,
    },
    "gpt-5": {
        "input_cost_per_token": 1.25e-6,
        "output_cost_per_token": 1e-5,
    },
    "openai.gpt-5": {
        "input_cost_per_token": 1.0e-6,
        "output_cost_per_token": 8e-6,
    },
    "azure/eu/gpt-5": {
        "input_cost_per_token": 2e-6,
        "output_cost_per_token": 2e-5,
    },
    "gemini/gemini-2.5-pro": {
        "input_cost_per_token": 1.25e-6,
        "output_cost_per_token": 1e-5,
        "cache_read_input_token_cost": 3e-7,
    },
    "no-cost-model": {"input_cost_per_token": None},
    "bad-entry": "not a dict",
}


@pytest.fixture
def table() -> PriceTable:
    return PriceTable.from_json(json.dumps(LITELLM_SAMPLE))


class TestFromJson:
    def test_parses_prices(self, table: PriceTable):
        assert "claude-opus-4-1" in table.prices
        assert "sample_spec" not in table.prices
        assert "no-cost-model" not in table.prices  # input/output 없으면 제외
        p = table.prices["gpt-5"]
        assert p.input == 1.25e-6 and p.output == 1e-5
        assert p.cache_read is None

    def test_rejects_non_json(self):
        with pytest.raises(ValueError):
            PriceTable.from_json(b"not json")
        with pytest.raises(ValueError):
            PriceTable.from_json(b"[1,2]")


class TestCandidates:
    @pytest.mark.parametrize(
        "model,expected_first",
        [
            ("Claude-Opus-4-1", "claude-opus-4-1"),
            ("anthropic/claude-opus-4-1", "anthropic/claude-opus-4-1"),
            ("openai/gpt-5", "openai/gpt-5"),
        ],
    )
    def test_lowercases(self, model: str, expected_first: str):
        assert PriceTable.candidates(model)[0] == expected_first

    def test_bracket_tag_stripped(self):
        c = PriceTable.candidates("gpt-5[1m]")
        assert "gpt-5" in c

    def test_last_path_segment(self):
        c = PriceTable.candidates("openai/gpt-5")
        assert "gpt-5" in c

    def test_date_and_latest_stripped(self):
        for model in ("gpt-5-20250101", "gpt-5-2025-01-01", "gpt-5-latest"):
            c = PriceTable.candidates(model)
            assert "gpt-5" in c, model

    def test_dedup(self):
        c = PriceTable.candidates("gpt-5")
        assert len(c) == len(set(c))

    def test_prefix_variants(self):
        c = PriceTable.candidates("gpt-5")
        for p in ("anthropic/gpt-5", "openai/gpt-5", "gemini/gpt-5"):
            assert p in c


class TestPriceFor:
    def test_exact_match(self, table: PriceTable):
        p = table.price_for("claude-opus-4-1")
        assert p is not None and p.input == 1.5e-5

    def test_provider_prefix_fallback(self, table: PriceTable):
        # "anthropic/claude-opus-4-1" → 후보에 bare 이름 포함
        p = table.price_for("anthropic/claude-opus-4-1")
        assert p is not None and p.input == 1.5e-5

    def test_suffix_match_prefers_openai(self, table: PriceTable):
        # "gpt-5" 정확 일치는 openai.gpt-5보다 plain "gpt-5" 키
        p = table.price_for("gpt-5")
        assert p is not None and p.input == 1.25e-6

    def test_suffix_match_openai_prefix_rank(self, table: PriceTable):
        # azure/eu 도 suffix 매칭되지만 openai/ 가 rank 1로 우선
        t2 = PriceTable(
            {
                "vendor/gpt-5x": ModelPrice(9e-9, 9e-9),
                "openai/gpt-5x": ModelPrice(1e-9, 1e-9),
                "azure/eu/gpt-5x": ModelPrice(5e-9, 5e-9),
            }
        )
        p = t2.price_for("gpt-5x")
        assert p is not None and p.input == 1e-9

    def test_unknown_model_no_price(self, table: PriceTable):
        assert table.price_for("never-heard-of-this") is None


class TestCost:
    def test_basic_cost(self, table: PriceTable):
        u = TokenUsage(input=1000, output=100, cache_read=500, cache_write=100)
        # 1000*1.5e-5 + 100*7.5e-5 + 500*1.5e-6 + 100*1.8e-5
        expected = 0.015 + 0.0075 + 0.00075 + 0.0018
        assert table.cost(u, "claude-opus-4-1") == pytest.approx(expected)

    def test_cache_falls_back_to_input_price(self):
        t = PriceTable({"m": ModelPrice(input=1e-6, output=2e-6)})
        u = TokenUsage(input=100, output=10, cache_read=50, cache_write=20)
        # cache 단가 없으면 input 단가 사용
        assert t.cost(u, "m") == pytest.approx(100e-6 + 20e-6 + 50e-6 + 20e-6)

    def test_logged_cost_wins(self, table: PriceTable):
        u = TokenUsage(input=1, output=1, logged_cost=0.42)
        assert table.cost(u, "claude-opus-4-1") == pytest.approx(0.42)
        # 가격 없는 모델도 logged_cost면 계산됨
        assert table.cost(u, "unknown") == pytest.approx(0.42)

    def test_unpriced_returns_none(self, table: PriceTable):
        assert table.cost(TokenUsage(input=100), "unknown-model") is None

    def test_is_empty(self):
        assert PriceTable().is_empty
        assert not PriceTable({"a": ModelPrice(1, 1)}).is_empty
