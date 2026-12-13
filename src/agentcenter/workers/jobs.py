"""kind 핸들러 레지스트리 — dispatcher의 job kind → 서비스 핸들러 매핑.

계약:
- 스토리 단계(US1~US5)가 services.*의 handle_*_job 함수를
  register_handler(kind, fn)로 등록한다. fn 시그니처는
  fn(store, settings, job) -> None — job dict는 claim된 jobs 행.
- 미등록 kind의 job은 절대 등록하지 않는다 — 구현 전 kind를
  completed로 소각하면 실제 작업이 손실된다. dispatcher는 등록된
  kind만 claim하므로 미등록 job은 queued로 남는다(dispatcher 계약,
  02 §7).
- 핸들러는 실패 시 예외를 던진다 — 재시도/failed 전이는
  run_dispatch_cycle의 fencing token 계약이 처리한다.
- 순환 import 방지: 이 모듈은 services를 import하지 않는다 —
  등록은 각 서비스 모듈이 자기 핸들러를 모듈 하단에서
  register_handler로 자기등록한다. ensure_domain_handlers_registered가
  알려진 도메인 모듈을 lazy import해 등록을 유도한다(API/워커 어느
  쪽에서 default_handlers를 호출해도 동일하게 동작).
"""

from __future__ import annotations

import importlib
import logging
from collections.abc import Callable
from typing import Any

from ..store.db import Store

logger = logging.getLogger("agentcenter.workers.jobs")

JobHandler = Callable[[Store, Any, dict[str, Any]], None]
"""핸들러 시그니처 — (store, settings, claimed job row) -> None."""

_REGISTRY: dict[str, JobHandler] = {}


def register_handler(kind: str, fn: JobHandler) -> None:
    """kind 핸들러 등록 — 같은 kind 재등록은 덮어쓴다(명시적 교체)."""
    if not kind:
        raise ValueError("job kind must not be empty")
    _REGISTRY[kind] = fn


def registered_kinds() -> list[str]:
    """현재 등록된 kind 목록 — dispatcher가 claim 대상을 결정하는 데 사용."""
    return sorted(_REGISTRY)


# 도메인 서비스 모듈 — 각 모듈은 import 시점에 자기 JOB_KIND를
# register_handler로 등록한다. 모듈이 없거나 핸들러 미구현이면
# 조용히 건너뛴다(kind는 queued로 남는다).
_DOMAIN_MODULES = (
    "agentcenter.services.catalog",
    "agentcenter.services.inventory",
    "agentcenter.services.readme_analysis",
    "agentcenter.services.korean_generation",
    "agentcenter.services.radar_install",
    "agentcenter.services.radar_prepare",
    "agentcenter.services.scanner",
    "agentcenter.services.skill_upstream",
    "agentcenter.services.operations",
    "agentcenter.services.conflict_check",
    "agentcenter.services.merge_proposals",
    "agentcenter.runtime.worker",
)

_ensured = False


def is_final_attempt(job: dict[str, Any]) -> bool:
    """claimed job이 dispatcher 재시도 상한의 마지막 시도인지.

    run_dispatch_cycle은 claim한 행에 이 사이클의 실제 상한을
    job["max_attempts"]로 주입한다 — 핸들러와 dispatcher가 같은 기준을
    본다. 직접 핸들러를 호출하는 경로(테스트 등)처럼 키가 없으면
    dispatcher._MAX_ATTEMPTS(기본 3)로 되돌아간다. claim이 attempts를
    +1하므로 attempts >= max_attempts가 마지막 시도. 도메인 행을 조기
    failed로 표시해도 다음 시도가 running으로 되돌리므로 자기치유된다."""
    limit = int(job.get("max_attempts") or 0)
    if limit <= 0:
        from .dispatcher import _MAX_ATTEMPTS

        limit = _MAX_ATTEMPTS
    return int(job.get("attempts") or 0) >= limit


def ensure_domain_handlers_registered() -> None:
    """도메인 서비스 모듈을 lazy import해 자기등록을 유도 — 멱등."""
    global _ensured
    if _ensured:
        return
    _ensured = True
    for name in _DOMAIN_MODULES:
        try:
            importlib.import_module(name)
        except Exception:
            logger.debug("domain handler module unavailable: %s", name, exc_info=True)


def registered_handlers(store: Store, settings: Any) -> dict[str, Callable[[dict[str, Any]], None]]:
    """dispatcher.default_handlers에 병합할 {kind: handler(job)} 맵.

    각 핸들러는 등록 시그니처 (store, settings, job)를 디스패처의
    단일 인자 계약으로 바인딩한다."""
    handlers: dict[str, Callable[[dict[str, Any]], None]] = {}
    for kind, fn in _REGISTRY.items():

        def _bound(job: dict[str, Any], _fn: JobHandler = fn) -> None:
            _fn(store, settings, job)

        handlers[kind] = _bound
    return handlers
