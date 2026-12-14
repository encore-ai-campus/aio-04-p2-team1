"""recovery 공용 기반 — RecoveryError·공유 헬퍼.

단일 모듈 services/recovery.py를 책임별로 분할하면서 모든 서브모듈이
공유하는 최소 기반만 모은다. 외부에서 보이는 이름은 패키지 __init__이
그대로 재수출한다."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from ..operations import is_restore_target_row

logger = logging.getLogger("agentcenter.services.recovery")


class RecoveryError(Exception):
    """recovery 도메인 실패 — reason이 라우터의 오류 분류·로그 코드다.

    reason: validation_failed | not_found | invalid_state |
    version_conflict | approval_missing | approval_invalid |
    approval_expired | approval_decided | plan_hash_mismatch |
    restore_impossible | recovery_epoch_mismatch | scope_changed |
    unsupported_capability | connector_revoked | artifact_unavailable"""

    def __init__(
        self, reason: str, message: str = "", *, details: dict[str, Any] | None = None
    ) -> None:
        self.reason = reason
        self.details = details or {}
        super().__init__(message or reason)


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _parse_epoch(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 1


def _is_restore_target_row(target: dict[str, Any]) -> bool:
    """복원 단계에서 execute가 만든 operation_targets 행 판별 — result
    JSON의 kind='rollback_target' 마커. 원 apply target과 구분해 계획
    대조·결과 분류가 복원 행만 보게 한다. 판정 본체는
    services.operations.is_restore_target_row."""
    return is_restore_target_row(target)
