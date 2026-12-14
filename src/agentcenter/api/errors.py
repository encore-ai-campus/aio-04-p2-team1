"""API 오류 코드 상수 — 06_API_설계서 §1.1 오류 계약.

모든 오류 응답은 `{error:{code,message,request_id,details}}` 형식이며
라우터는 `ctx.err(status, code, message, request)`로 변환한다(현재
라우터는 코드 문자열을 직접 사용 — `ErrorCode` enum은 §1.1 코드 집합의
참조 정본으로 유지하며, 코드 추가·변경 시 함께 갱신한다). HTTP 상태와
코드의 대응은 아래 표를 따른다 — UI는 상태 코드와 오류 코드를 함께
처리한다(§1.1). 표의 상태는 routers/commands.py `_REASON_TO_ERROR`·
routers/operations.py의 reason→응답 매핑 등 **실제 구현 동작** 기준이다.

| HTTP | 용도 | 대표 코드 |
|---|---|---|
| 401 | 세션·토큰 부재·만료 | unauthorized |
| 403 | 금지 행동(스코프 내이나 권한 부족) | forbidden |
| 404 | 비인가·미존재 자원(존재 비공개) | not_found |
| 409 | 버전·해시·멱등 충돌, 정책·상태 차단 | conflict, version_conflict,
      idempotency_conflict, stale_fence, plan_hash_mismatch,
      approval_expired, approval_invalid, approval_missing,
      configuration_drift, incomplete_scan, shared_dependency,
      connector_revoked, unsupported_capability, invalid_state |
| 410 | 커서·SSE 보존 만료 | gone, cursor_expired |
| 422 | 형식·필수값·허용 enum 위반 | validation_failed |
| 429 | 할당량·레이트 제한 | too_many_attempts |
| 503 | 하위 장애·미설정 | service_unavailable, not_configured,
      artifact_unavailable |

참고: `connector_revoked`·`unsupported_capability`는 입력 형식 위반이
아니라 apply/authorize-write 시점의 정책·상태 충돌이므로 422가 아니라
409로 반환한다(초기 문서 표기의 401/422는 구현과 불일치 — 실제 동작
409가 계약이며 본 표를 정본으로 한다).
"""

from __future__ import annotations

from enum import StrEnum


class ErrorCode(StrEnum):
    """오류 code 문자열 — StrEnum이라 `.value`·직접 문자열 비교 모두 가능.

    계약상 새 코드 추가 시 06_API_설계서 §1.1의 세부 코드 목록과
    조율한다 — UI가 code 문자열에 의존하므로 임의 변경 금지."""

    # 401
    UNAUTHORIZED = "unauthorized"

    # 403 / 404
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"

    # 409 — 동시성·정책·상태 차단
    CONFLICT = "conflict"
    VERSION_CONFLICT = "version_conflict"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    STALE_FENCE = "stale_fence"
    PLAN_HASH_MISMATCH = "plan_hash_mismatch"
    APPROVAL_EXPIRED = "approval_expired"
    APPROVAL_INVALID = "approval_invalid"
    APPROVAL_MISSING = "approval_missing"
    INVALID_STATE = "invalid_state"
    CONFIGURATION_DRIFT = "configuration_drift"
    INCOMPLETE_SCAN = "incomplete_scan"
    SHARED_DEPENDENCY = "shared_dependency"
    CONNECTOR_REVOKED = "connector_revoked"
    UNSUPPORTED_CAPABILITY = "unsupported_capability"

    # 410 — 재동기화 필요
    GONE = "gone"
    CURSOR_EXPIRED = "cursor_expired"

    # 422 — 입력 검증
    VALIDATION = "validation_failed"

    # 429 / 503
    RATE_LIMITED = "too_many_attempts"
    UNAVAILABLE = "service_unavailable"
    NOT_CONFIGURED = "not_configured"
