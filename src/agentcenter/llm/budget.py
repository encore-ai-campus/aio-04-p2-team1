"""분석 예산 — 문서 크기·파일 수·시간·모델 호출·비용 상한 (04 §5·§6, M2.5).

계약:
- 예산은 job 단위 — check_admission이 작업 접수 시점에 1회 생성하고,
  워커는 같은 Budget 인스턴스를 step 간에 공유한다(영속화 없음).
- 두 검사 지점: ① 작업 접수 check_admission(doc_bytes, file_count) —
  입력 크기 한도. ② 모델 호출 직전 before_llm_call — 호출 수·경과
  시간·비용 한도. 한도 소진은 BudgetExhausted로 올라가 job을
  failed/미완료로 보존한다(UT-032 — 조용한 절단 금지).
- 비용은 추정치다 — 호출 전 예약(est_cost)으로 상한을 지키고, 실제
  비용은 record_llm_usage로 누적한다. 가격표는 호출부 책임.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any


class BudgetExhausted(Exception):
    """예산 한도 소진 — reason: doc_bytes | files | seconds | llm_calls |
    cost. 호출부는 job을 미완료로 기록하고 추가 모델 호출을 중단한다."""

    def __init__(self, reason: str, message: str = "") -> None:
        self.reason = reason
        super().__init__(message or reason)


@dataclass(frozen=True)
class BudgetLimits:
    """분석 한도 — config(Settings)에서 채운다. 기본값은 파일럿 전
    잠정치(T056에서 운영 설정화·문서화)."""

    max_doc_bytes: int = 4 * 1024 * 1024
    max_files: int = 2000
    max_seconds: float = 300.0
    max_llm_calls: int = 20
    max_cost_usd: float = 1.0


@dataclass
class Budget:
    """job 1건의 분석 예산 — limits + 누적 사용량.

    started_at은 monotonic 시계 — 프로세스 재시작 시 초기화되지만
    job lease/재시도마다 새 Budget을 만들므로 job 간 누수는 없다."""

    limits: BudgetLimits
    doc_bytes: int = 0
    file_count: int = 0
    llm_calls: int = 0
    cost_usd: float = 0.0
    started_at: float = field(default_factory=time.monotonic)

    @property
    def elapsed_seconds(self) -> float:
        return time.monotonic() - self.started_at


def budget_from_settings(settings: Any) -> Budget:
    """Settings의 analysis_* 필드로 Budget 생성 — 필드가 없으면 기본값."""
    return Budget(
        limits=BudgetLimits(
            max_doc_bytes=int(getattr(settings, "analysis_max_doc_bytes", 4 * 1024 * 1024)),
            max_files=int(getattr(settings, "analysis_max_files", 2000)),
            max_seconds=float(getattr(settings, "analysis_max_seconds", 300.0)),
            max_llm_calls=int(getattr(settings, "analysis_max_llm_calls", 20)),
            max_cost_usd=float(getattr(settings, "analysis_max_cost_usd", 1.0)),
        )
    )


def check_admission(budget: Budget, *, doc_bytes: int, file_count: int) -> None:
    """작업 접수 시점 검사 — 입력 크기·파일 수가 상한을 넘으면
    BudgetExhausted. 통과 시 예산에 사용량을 기록한다(이후 step이
    같은 인스턴스로 누적을 본다)."""
    if doc_bytes > budget.limits.max_doc_bytes:
        raise BudgetExhausted(
            "doc_bytes", f"document bytes {doc_bytes} > {budget.limits.max_doc_bytes}"
        )
    if file_count > budget.limits.max_files:
        raise BudgetExhausted("files", f"file count {file_count} > {budget.limits.max_files}")
    _check_time_and_cost(budget)
    budget.doc_bytes = doc_bytes
    budget.file_count = file_count


def before_llm_call(budget: Budget, *, est_cost_usd: float = 0.0) -> None:
    """모델 호출 직전 검사 — 호출 수·경과 시간·예상 비용 포함 상한을
    확인하고 통과 시 llm_calls를 +1한다(실패해도 카운트 — 재시도 폭주
    방지). est_cost_usd는 호출 후 record_llm_usage와 별도로 사전 추정."""
    if budget.llm_calls >= budget.limits.max_llm_calls:
        raise BudgetExhausted(
            "llm_calls",
            f"llm call limit {budget.limits.max_llm_calls} reached",
        )
    _check_time_and_cost(budget, est_cost_usd=est_cost_usd)
    budget.llm_calls += 1


def record_llm_usage(budget: Budget, *, cost_usd: float) -> None:
    """호출 완료 후 실제(추정) 비용 누적 — 상한 초과는 다음
    before_llm_call에서 BudgetExhausted로 표면화된다."""
    budget.cost_usd += max(0.0, float(cost_usd))


def _check_time_and_cost(budget: Budget, *, est_cost_usd: float = 0.0) -> None:
    if budget.elapsed_seconds > budget.limits.max_seconds:
        raise BudgetExhausted("seconds", f"analysis exceeded {budget.limits.max_seconds}s")
    if budget.cost_usd + est_cost_usd > budget.limits.max_cost_usd:
        raise BudgetExhausted(
            "cost",
            f"estimated cost exceeds ${budget.limits.max_cost_usd}",
        )
