"""operations 공용 기반 — 오류·잠금 경합 판정·조직 스코프 조회·정규화 헬퍼.

단일 모듈 services/operations.py를 책임별로 분할하면서 모든 서브모듈이
공유하는 최소 기반만 모은다. 외부에서 보이는 이름은 패키지 __init__이
그대로 재수출한다."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from ...store.db import Store

logger = logging.getLogger("agentcenter.services.operations")


class OperationError(Exception):
    """operations 도메인 실패 — reason이 호출부의 오류 분류·로그 코드다.

    reason: validation_failed | not_found | invalid_state |
    version_conflict"""

    def __init__(self, reason: str, message: str = "") -> None:
        self.reason = reason
        super().__init__(message or reason)


def is_lock_contention_error(exc: BaseException) -> bool:
    """재시도 가능한 잠금 경합 예외 판정 — PG deadlock(40P01)·SQLite busy.

    멀티 인스턴스 PG에서 행 잠금 순서가 얽혀 deadlock이 나면 트랜잭션은
    전체 롤백된다 — 도메인 오류로 변환해 409(재시도 가능)로 수렴시킨다.
    sqlstate는 psycopg 예외의 속성, SQLite는 메시지로 판정한다."""
    sqlstate = getattr(exc, "sqlstate", None)
    if sqlstate == "40P01":
        return True
    text = str(exc).lower()
    return "deadlock" in text or "database is locked" in text


def get_operation_or_error(store: Store, organization_id: str, operation_id: str) -> dict[str, Any]:
    """조직 스코프 operation 조회 — 없거나 다른 조직이면 not_found."""
    op = store.get_change_operation(operation_id)
    if op is None or str(op.get("organization_id") or "") != organization_id:
        raise OperationError("not_found", "operation not found")
    return op


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _require_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise OperationError("validation_failed", f"{field} is required")
    return value.strip()
