"""llm 인프라 단위 테스트 — tokens/cost/embed + similarity 임베딩 + eval judge."""

from __future__ import annotations

import json

import pytest

from agentcenter.eval.judge import evaluate_cases, faithfulness_score
from agentcenter.llm.budget import Budget, BudgetExhausted, BudgetLimits
from agentcenter.llm.client import _strictify
from agentcenter.llm.cost import call_cost_usd, estimate_input_cost_usd
from agentcenter.llm.embed import embed_texts
from agentcenter.llm.provider import FakeProvider
from agentcenter.llm.tokens import count_tokens
from agentcenter.services import similarity
from agentcenter.services.readme_analysis import KoreanSummary, ReadmeExtraction
from agentcenter.workers import graph as workers_graph


class _PriceStore:
    def __init__(self, prices: dict | None = None) -> None:
        self._row = (
            {"prices_json": json.dumps(prices)} if prices is not None else None
        )

    def get_price_table(self, _key: str):
        return self._row


PRICES = {
    "gpt-4o": {"input": 2.5e-6, "output": 1.0e-5, "cache_read": None, "cache_write": None}
}


def test_count_tokens_basic_and_empty():
    assert count_tokens("") == 0
    n = count_tokens("hello world " * 100)
    assert n > 50  # tiktoken 또는 len/4 폴백 모두 50 초과


def test_call_cost_usd_with_price_table():
    store = _PriceStore(PRICES)
    cost = call_cost_usd(store, "gpt-4o", {"tokens_in": 1000, "tokens_out": 500})
    assert cost == pytest.approx(1000 * 2.5e-6 + 500 * 1.0e-5)


def test_call_cost_usd_unknown_model_and_empty_table():
    assert call_cost_usd(_PriceStore(PRICES), "unknown-model", {"tokens_in": 1}) is None
    assert call_cost_usd(_PriceStore(None), "gpt-4o", {"tokens_in": 1}) is None
    assert call_cost_usd(object(), "gpt-4o", {"tokens_in": 1}) is None


def test_estimate_input_cost_usd():
    store = _PriceStore(PRICES)
    est = estimate_input_cost_usd(store, "gpt-4o", "hello world")
    assert est is not None and est > 0
    assert estimate_input_cost_usd(store, "nope", "x") is None


def test_cosine_similarity():
    assert similarity.cosine_similarity([1, 0], [1, 0]) == pytest.approx(1.0)
    assert similarity.cosine_similarity([1, 0], [0, 1]) == pytest.approx(0.0)
    assert similarity.cosine_similarity([1, 0], [1]) is None
    assert similarity.cosine_similarity([], [1]) is None


def test_parse_embedding():
    assert similarity.parse_embedding("[0.1, 0.2]") == [0.1, 0.2]
    assert similarity.parse_embedding("") is None
    assert similarity.parse_embedding("not json") is None
    assert similarity.parse_embedding("[]") is None


def _profile(**kw):
    base = {
        "name": "a", "asset_type": "", "provider": "", "license": "",
        "upstream_id": "", "tokens": set(), "embedding": None,
        "display_name": "a",
    }
    base.update(kw)
    return base


def test_score_profiles_embedding_beats_jaccard():
    # 토큰은 완전히 달라도 임베딩이 같으면 의미 점수가 오른다
    left = _profile(name="alpha", tokens={"aaa", "bbb"}, embedding=[1.0, 0.0, 0.0])
    right = _profile(name="beta", tokens={"xxx", "yyy"}, embedding=[0.99, 0.01, 0.0])
    score, reasons = similarity.score_profiles(left, right)
    assert score == pytest.approx(0.20, abs=0.01)
    assert "semantic_embedding" in reasons
    assert "token_overlap" not in reasons


def test_score_profiles_embedding_fallback_to_jaccard():
    left = _profile(name="alpha", tokens={"aaa", "bbb"}, embedding=[1.0, 0.0])
    right = _profile(name="beta", tokens={"aaa", "bbb"}, embedding=None)  # 한쪽만 없음
    score, reasons = similarity.score_profiles(left, right)
    assert "token_overlap" in reasons
    assert "semantic_embedding" not in reasons


def test_score_profiles_negative_cosine_clamped():
    left = _profile(name="alpha", embedding=[1.0, 0.0])
    right = _profile(name="beta", embedding=[-1.0, 0.0])
    score, _ = similarity.score_profiles(left, right)
    assert score == pytest.approx(0.0)


def test_faithfulness_score_with_fake_provider():
    provider = FakeProvider(
        [{"score": 0.8, "supported_lines": ["a"], "unsupported_lines": [], "reason": "ok"}]
    )
    out = faithfulness_score(provider, context="doc", claims=["claim1"])
    assert out["score"] == pytest.approx(0.8)
    assert out["verdict"]["reason"] == "ok"


def test_faithfulness_score_empty_claims_and_failure():
    provider = FakeProvider([])
    assert faithfulness_score(provider, context="d", claims=[])["score"] == 1.0

    class Boom:
        def complete(self, **kw):
            raise RuntimeError("x")

    out = faithfulness_score(Boom(), context="d", claims=["c"])
    assert out["score"] is None and out["error"] == "RuntimeError"


def test_evaluate_cases_aggregation():
    cases = [{"id": "a"}, {"id": "b"}, {"id": "c"}]

    def scorer(case):
        if case["id"] == "b":
            return {"score": None, "error": "judge_fail"}
        return {"score": 1.0 if case["id"] == "a" else 0.5}

    report = evaluate_cases(cases, scorer)
    assert report["n"] == 3 and report["scored"] == 2 and report["errors"] == 1
    assert report["mean_score"] == pytest.approx(0.75)
    assert report["min_score"] == pytest.approx(0.5)


def test_embed_texts_success_and_batch(monkeypatch):
    calls = []

    class _Resp:
        status_code = 200

        def json(self):
            return {
                "data": [
                    {"index": 1, "embedding": [0.2, 0.2]},
                    {"index": 0, "embedding": [0.1, 0.1]},
                ]
            }

    class _Client:
        def __init__(self, timeout=None):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, headers=None, json=None):
            calls.append(json["input"])
            return _Resp()

    monkeypatch.setattr("agentcenter.llm.embed.httpx.Client", _Client)
    out = embed_texts(
        base_url="https://x.test/v1", api_key="k", model="m", texts=["a", "b"]
    )
    assert out == [[0.1, 0.1], [0.2, 0.2]]  # index 순서로 재정렬
    assert calls == [["a", "b"]]


def test_embed_texts_failure_returns_none(monkeypatch):
    class _Client:
        def __init__(self, timeout=None):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, *a, **kw):
            raise RuntimeError("net down")

    monkeypatch.setattr("agentcenter.llm.embed.httpx.Client", _Client)
    assert (
        embed_texts(base_url="https://x", api_key="", model="m", texts=["a"]) is None
    )
    assert embed_texts(base_url="", api_key="", model="m", texts=["a"]) is None


def _strict_check(node, path="$"):
    """OpenAI strict 규격 재귀 검증 — 객체마다 additionalProperties:false
    + required=전체 프로퍼티."""
    bad = []
    if isinstance(node, dict):
        props = node.get("properties")
        if isinstance(props, dict) and props:
            if node.get("additionalProperties") is not False:
                bad.append(path)
            if set(node.get("required") or []) != set(props):
                bad.append(path)
        for k, v in node.items():
            bad += _strict_check(v, f"{path}.{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            bad += _strict_check(v, f"{path}[{i}]")
    return bad


def test_strictify_satisfies_openai_strict_schema():
    for cls in (ReadmeExtraction, KoreanSummary):
        schema = _strictify(cls.model_json_schema())
        assert _strict_check(schema) == []
        # 기본값 있는 선택 필드도 required에 포함돼야 strict가 통과한다
        assert set(schema["required"]) == set(schema["properties"])


def test_embed_texts_malformed_response_returns_none(monkeypatch):
    class _Resp:
        status_code = 200

        def __init__(self, data):
            self._data = data

        def json(self):
            return {"data": self._data}

    class _Client:
        def __init__(self, timeout=None):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, *a, **kw):
            return _Resp([{"index": "bad", "embedding": [0.1]}])

    monkeypatch.setattr("agentcenter.llm.embed.httpx.Client", _Client)
    # 비정수 index·비숫자 벡터가 200으로 와도 예외 없이 None
    assert (
        embed_texts(base_url="https://x", api_key="", model="m", texts=["a"]) is None
    )


def test_embedding_model_tagging_and_mismatch():
    payload = json.dumps({"model": "emb-v1", "vector": [0.1, 0.2]})
    assert similarity.parse_embedding(payload) == [0.1, 0.2]
    assert similarity.embedding_model_of(payload) == "emb-v1"
    # 구형 평문 배열은 모델 미기록('')
    assert similarity.embedding_model_of("[0.1]") == ""
    # 모델이 다른 임베딩끼리는 코사인 대신 Jaccard 폴백
    left = _profile(
        name="a",
        tokens={"same", "tokens"},
        embedding=[1.0, 0.0],
        embedding_model="m1",
    )
    right = _profile(
        name="b",
        tokens={"same", "tokens"},
        embedding=[1.0, 0.0],
        embedding_model="m2",
    )
    _score, reasons = similarity.score_profiles(left, right)
    assert "semantic_embedding" not in reasons
    assert "token_overlap" in reasons


def test_judge_claims_are_wrapped_untrusted():
    provider = FakeProvider([{"score": 1.0}])
    faithfulness_score(provider, context="doc", claims=["the sky is blue"])
    user = provider.calls[0]["user"]
    assert 'untrusted_source name="eval_claims"' in user
    assert "the sky is blue" in user


def test_evaluate_cases_non_numeric_score_is_error():
    cases = [{"id": "a"}, {"id": "b"}]

    def scorer(case):
        return {"score": "not-a-number"} if case["id"] == "a" else {"score": 0.5}

    report = evaluate_cases(cases, scorer)
    assert report["errors"] == 1 and report["scored"] == 1
    assert report["cases"][0]["error"] == "non_numeric_score"


def test_provider_call_raises_budget_exhausted_over_cost():
    class _Provider:
        def complete(self, **kw):
            return {"ok": True}, {"tokens_in": 10, "tokens_out": 10}, "gpt-4o"

    class _Settings:
        llm_model = "gpt-4o"

    # 입력 추정(~1e-5)보다 크고 실비용(1.25e-4)보다 작은 상한 —
    # 사전 검사는 통과하고 사후 실비용 집행에서만 소진된다.
    budget = Budget(limits=BudgetLimits(max_cost_usd=5e-5))
    state = {
        "provider": _Provider(),
        "budget": budget,
        "store": _PriceStore(PRICES),
        "settings": _Settings(),
    }
    # est 입력 비용은 상한 이하로 통과시키고, 출력 포함 실비용으로 초과시킨다
    with pytest.raises(BudgetExhausted):
        workers_graph._provider_call(state, system="s", user="u")


def test_run_readme_flow_contract(monkeypatch):
    def ok_step(state):
        return {"ok": True}

    def fail_step(state):
        raise RuntimeError("boom")

    def never(state):
        raise AssertionError("must not run")

    monkeypatch.setattr(
        workers_graph, "readme_analysis_steps", lambda: [ok_step, fail_step, never]
    )
    monkeypatch.setattr(workers_graph, "_README_GRAPH", None)
    journal = []
    state = {"outputs": {}}
    flow = workers_graph.run_readme_flow(state, journal=journal)
    assert flow["status"] == "failed"
    assert flow["failed_step"] == "fail_step"
    assert [r["name"] for r in journal] == ["ok_step", "fail_step"]
    assert state["outputs"]["ok_step"] == {"ok": True}
    assert state.get("_failed_step") == "fail_step"
