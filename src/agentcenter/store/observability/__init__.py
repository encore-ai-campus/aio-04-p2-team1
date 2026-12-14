# mypy: disable-error-code="attr-defined"
"""ObservabilityStoreMixin — 관제·이력 도메인 저장소 (spec 005, 07_DB §7).

agents / agent_sessions / runs / events / usage_records / domain_counters
테이블의 저수준 접근. 커넥터 인증·멱등·감사는 foundation 테이블
(connectors/idempotency_records/audit_logs)을 재사용한다.

식별자·시각은 identity.py와 같은 TEXT 관례(UUID hex 문자열, ISO8601 UTC).

책임별 모듈로 분할됐다 — 메서드 본문·SQL·시그니처는 분할 전과 동일하다:
- _common.py — 상수·`_UNSET`·`_new_id` + domain_counters/connectors 조회
- agents.py — agents·client_installations
- sessions.py — agent_sessions
- runs.py — runs(투영·terminal 가드·목록/통계)
- events.py — events(적재·커서 목록·보존 purge)
- usage.py — usage_records

각 섹션 mixin의 메서드 집합은 서로 겹치지 않으므로 MRO 순서는
동작에 영향이 없다(분할 전 단일 클래스와 동일한 속성 해석).
"""

from __future__ import annotations

# 분할 전 모듈에서 import 가능했던 이름 — 외부 직접 import 호환 유지.
import uuid  # noqa: F401
from typing import Any  # noqa: F401

from ._common import (  # noqa: F401
    _UNSET,
    RUN_STATUS_CHECK,
    TERMINAL_RUN_STATUSES,
    CommonStoreMixin,
    _new_id,
)
from .agents import AgentsMixin
from .events import EventsMixin
from .runs import RunsMixin
from .sessions import SessionsMixin
from .usage import UsageMixin


class ObservabilityStoreMixin(
    RunsMixin,
    SessionsMixin,
    EventsMixin,
    AgentsMixin,
    UsageMixin,
    CommonStoreMixin,
):
    """관제·이력 도메인 mixin — Store가 상속해 메서드를 노출한다."""
