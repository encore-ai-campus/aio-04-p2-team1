"""감사 로그 기록 서비스 — append-only audit_logs의 안전한 기록 경로.

FR-015/`17_운영_보안_가이드` §8: 인증·권한·등록·철회·관리자 작업은
request_id와 함께 기록하고 토큰·쿠키·Authorization·비밀 원문은 남기지
않는다. 이 모듈은 두 가지를 제공한다:

- sanitize_details: details dict를 재귀 순회하며 키 이름이
  sensitive_fields._SECRET_FIELD_RE에 매치되는 값을 "***"로 마스킹.
  값 패턴 추정(베어러 토큰 감지 등)은 하지 않는다 — 키 이름 규칙만으로
  예측 가능하게 유지한다.
- record: store.audit 래퍼 — request.state.request_id를 자동 수집하고
  details를 마스킹한 뒤 기록한다. 반환값은 audit row id.
"""

from __future__ import annotations

from typing import Any

from ..sensitive_fields import _SECRET_FIELD_RE
from ..store.db import Store

_MASK = "***"


def sanitize_details(details: dict[str, Any] | None) -> dict[str, Any]:
    """details를 재귀 마스킹한 사본 — 비밀 키의 값은 "***"로 치환.

    dict/list를 재귀 순회한다. dict의 키가 _SECRET_FIELD_RE에 매치되면
    해당 서브트리 전체를 "***"로 바꾼다(중첩 dict/list 안의 값도 노출
    방지를 위해 통째로 마스킹). list 원소에는 부모 키 힌트를 전파해
    `{"tokens": ["a","b"]}` 같은 형태도 마스킹된다."""
    if details is None:
        return {}

    def walk(value: Any, key_hint: str) -> Any:
        if isinstance(value, dict):
            out: dict[str, Any] = {}
            for k, v in value.items():
                ks = str(k)
                if _SECRET_FIELD_RE.search(ks):
                    out[ks] = _MASK
                else:
                    out[ks] = walk(v, ks)
            return out
        if isinstance(value, list):
            return [walk(v, key_hint) for v in value]
        return value

    result = walk(details, "")
    return result if isinstance(result, dict) else {}


def record(
    store: Store,
    request: Any,
    action: str,
    *,
    organization_id: str = "",
    actor_type: str = "",
    actor_id: str = "",
    decision: str = "",
    reason: str = "",
    details: dict[str, Any] | None = None,
    operation_id: str | None = None,
) -> str:
    """감사 행 기록 — request_id는 request.state.request_id에서 가져온다.

    details는 sanitize_details를 거치므로 토큰·비밀번호·api_key 등을
    키 이름으로 포함해도 원문이 audit_logs에 남지 않는다.

    반환: 생성된 audit row id. 감사 기록 실패는 호출부 책임 — 이 함수는
    store.audit의 예외를 그대로 전파한다(기록 실패를 숨기면 감사 공백이
    생기므로, 요청 차단 여부는 라우터가 결정한다)."""
    request_id = str(getattr(getattr(request, "state", None), "request_id", "") or "")
    return store.audit(
        organization_id,
        actor_type,
        actor_id,
        action,
        sanitize_details(details),
        decision=decision,
        reason=reason,
        operation_id=operation_id,
        request_id=request_id,
    )
