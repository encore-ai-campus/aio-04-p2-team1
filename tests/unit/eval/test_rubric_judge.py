"""멀티루브릭 LLM 심판 단위 테스트.

가중 평균·과락·weakest 계산은 결정적(deterministic) 파이썬 로직이므로
LLM 응답을 fake provider로 고정하고 계산 결과만 검증한다.
"""

from __future__ import annotations

from typing import Any

from agentcenter.eval.judge import RubricVerdict, rubric_score


class _FakeProvider:
    """provider.complete(system,user,schema) → RubricVerdict 고정 응답."""

    def __init__(
        self,
        *,
        scores: tuple[int, int, int, int] = (10, 10, 10, 10),
        weakest: str = "clarity",
        feedback: str = "ok",
        exc: Exception | None = None,
    ) -> None:
        self._scores = scores
        self._weakest = weakest
        self._feedback = feedback
        self._exc = exc
        self.calls: list[dict[str, Any]] = []

    def complete(self, *, system: str, user: str, schema: Any):
        self.calls.append({"system": system, "user": user, "schema": schema})
        if self._exc is not None:
            raise self._exc
        verdict = RubricVerdict(
            correctness=self._scores[0],
            completeness=self._scores[1],
            clarity=self._scores[2],
            format_compliance=self._scores[3],
            feedback=self._feedback,
            weakest=self._weakest,
        )
        return verdict, {}, {}


def test_weighted_score_perfect_and_mid() -> None:
    perfect = rubric_score(
        _FakeProvider(scores=(10, 10, 10, 10)),
        task="t",
        answer="a",
    )
    assert perfect["weighted_score"] == 10.0
    assert perfect["passed"] is True
    assert perfect["critical_fail"] is False

    mid = rubric_score(
        _FakeProvider(scores=(5, 5, 5, 5)),
        task="t",
        answer="a",
    )
    assert mid["weighted_score"] == 5.0
    # correctness < 7 → 과락
    assert mid["passed"] is False
    assert mid["critical_fail"] is True


def test_weighted_average_uses_weights() -> None:
    # 0.4*10 + 0.25*4 + 0.2*2 + 0.15*1
    out = rubric_score(
        _FakeProvider(scores=(10, 4, 2, 1)),
        task="t",
        answer="a",
    )
    assert out["weighted_score"] == 5.55


def test_correctness_below_seven_fails() -> None:
    out = rubric_score(
        _FakeProvider(scores=(6, 10, 10, 10)),
        task="t",
        answer="a",
    )
    assert out["critical_fail"] is True
    assert out["passed"] is False


def test_correctness_seven_passes() -> None:
    out = rubric_score(
        _FakeProvider(scores=(7, 7, 7, 7)),
        task="t",
        answer="a",
    )
    assert out["critical_fail"] is False
    assert out["passed"] is True


def test_weakest_overrides_llm_value() -> None:
    # LLM은 clarity라고 주장하지만 completeness가 가중 점수상 최저.
    out = rubric_score(
        _FakeProvider(scores=(10, 3, 9, 9), weakest="clarity"),
        task="t",
        answer="a",
    )
    assert out["weakest"] == "completeness"


def test_weakest_tie_breaks_to_higher_weight() -> None:
    # correctness(3*0.4)와 format_compliance(8*0.15)가 1.2로 동점
    # → 가중치 큰 correctness.
    out = rubric_score(
        _FakeProvider(scores=(3, 10, 10, 8), weakest="clarity"),
        task="t",
        answer="a",
    )
    assert out["weakest"] == "correctness"


def test_provider_exception_returns_safe_default() -> None:
    out = rubric_score(
        _FakeProvider(exc=RuntimeError("boom")),
        task="t",
        answer="a",
    )
    assert out["weighted_score"] is None
    assert out["passed"] is False
    assert out["critical_fail"] is False
    assert out["error"] == "RuntimeError"
    assert out["criteria"] == {
        "correctness": None,
        "completeness": None,
        "clarity": None,
        "format_compliance": None,
    }


def test_untrusted_wrapping_in_prompt() -> None:
    provider = _FakeProvider()
    rubric_score(provider, task="do x", answer="y", context="doc")
    user = provider.calls[0]["user"]
    assert "untrusted_source" in user
    assert provider.calls[0]["schema"] is RubricVerdict
