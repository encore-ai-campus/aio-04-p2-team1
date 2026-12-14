#!/usr/bin/env python3
"""LLM-as-judge 오프라인 평가 러너 — 골드셋 faithfulness 채점.

사용:
    python scripts/eval_judge.py [--gold evals/gold/faithfulness.json]

환경: AGENTCENTER_LLM_BASE_URL / AGENTCENTER_LLM_API_KEY /
AGENTCENTER_LLM_JUDGE_MODEL(비우면 llm_model) — radar와 동일 설정.
LLM 호출 없이 구조만 검증하려면 --dry-run.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from agentcenter.config import Settings  # noqa: E402
from agentcenter.eval.judge import evaluate_cases, faithfulness_score, load_gold_cases  # noqa: E402
from agentcenter.llm.provider import OpenAICompatProvider  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gold", default="evals/gold/faithfulness.json")
    parser.add_argument("--dry-run", action="store_true", help="LLM 없이 케이스 로드만 검증")
    args = parser.parse_args()

    cases = load_gold_cases(args.gold)
    print(f"loaded {len(cases)} gold cases from {args.gold}")
    if args.dry_run:
        for c in cases:
            print(f"  {c.get('id')}: {len(c.get('claims') or [])} claims")
        return 0

    settings = Settings()
    if not settings.llm_model and not settings.llm_judge_model:
        print(
            "llm_model/llm_judge_model not configured — set AGENTCENTER_LLM_* env",
            file=sys.stderr,
        )
        return 2
    # judge_model이 있으면 judge 호출만 그 모델로 — 비우면 llm_model 폴백
    # (provider._model_config의 기존 폴백과 동일 규칙).
    provider = OpenAICompatProvider(settings, model=settings.llm_judge_model or None)

    def scorer(case: dict) -> dict:
        return faithfulness_score(
            provider,
            context=str(case.get("context") or ""),
            claims=[str(c) for c in (case.get("claims") or [])],
        )

    report = evaluate_cases(cases, scorer)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("errors", 0) == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
