"""CSRF/Origin 검증 — 세션 쿠키 인증 상태변경 요청의 Origin/Referer 검사.

세션 쿠키(`agentcenter_session`)는 SameSite=Lax에 의존할 뿐 자체 CSRF 토큰이
없다. 브라우저가 cross-site POST에 쿠키를 붙이는 경우(Lax 완화·구형
브라우저·중간 프록시)를 막기 위해, unsafe 메서드 요청의 Origin(없으면
Referer)이 요청 Host 또는 신뢰 호스트 목록과 일치하는지 검증한다.

면제:
- GET/HEAD/OPTIONS 등 safe 메서드, /api/ 밖 경로
- Authorization/X-API-Key 헤더가 있는 요청 — 커넥터/머신 bearer 인증이므로
  쿠키 CSRF 대상이 아니다(브라우저는 cross-origin에서 이 헤더를
  임의로 붙일 수 없다)
- /api/v1/connectors/enroll — 등록 토큰 자체가 bearer credential(세션 쿠키
  미사용 경로)

판정은 세션 사용자가 확인된 요청에만 적용한다 — app.py의
security_middleware가 `ctx._session_user(request)` 결과를 넘긴다.

허용 호스트: 요청 Host 헤더, settings.public_base_url의 호스트,
AGENTCENTER_PUBLIC_HOSTS(쉼표 구분)의 호스트.

Origin/Referer 헤더가 아예 없는 요청: 브라우저 same-origin POST는
Origin을 내므로 비브라우저(세션 쿠키를 재사용하는 스크립트 등)로
간주한다. 프로덕션(AGENTCENTER_MODE=release 또는 settings.mode=
release)에서는 fail-closed로 거부하고, 개발 모드에서만 허용한다.
명시적 Origin/Referer가 있지만 불일치하는 경우는 모드와 무관하게 거부.
"""

from __future__ import annotations

import logging
import os
from typing import Any
from urllib.parse import urlparse

from ..security import production_mode

logger = logging.getLogger("agentcenter.api.csrf")

UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# 커넥터 등록 — 일회용 등록 토큰이 곧 인증 수단(세션 쿠키를 쓰지 않는다).
_EXEMPT_EXACT: frozenset[str] = frozenset({"/api/v1/connectors/enroll"})
_EXEMPT_PREFIXES: tuple[str, ...] = ()


def csrf_candidate(request: Any) -> bool:
    """Origin 검사가 필요한 요청인지 — 메서드/경로/머신 인증 헤더만 본다.

    세션 사용자 확인은 호출부(ctx._session_user)에서 수행한다."""
    if request.method not in UNSAFE_METHODS:
        return False
    path = request.url.path
    if not path.startswith("/api/"):
        return False
    if path in _EXEMPT_EXACT or any(path.startswith(p) for p in _EXEMPT_PREFIXES):
        return False
    headers = request.headers
    # 머신/bearer 인증 요청 — 쿠키 CSRF 대상이 아니다.
    if headers.get("authorization") or headers.get("x-api-key"):
        return False
    return True


def _source_host(source: str) -> str:
    """Origin/Referer 값에서 hostname 추출 — "null"·파싱 실패 시 ""."""
    try:
        return (urlparse(source.strip()).hostname or "").lower()
    except Exception:
        return ""


def _bare_host(value: str) -> str:
    """ "example.com[:port]"/URL 형태에서 hostname만 추출."""
    v = value.strip()
    if not v:
        return ""
    if "://" not in v:
        v = f"https://{v}"
    return _source_host(v)


def _allowed_hosts(request: Any, settings: Any) -> set[str]:
    """Origin hostname으로 허용되는 호스트 집합.

    요청 Host(프록시 뒤 canonical host) + public_base_url 호스트 +
    AGENTCENTER_PUBLIC_HOSTS 항목."""
    hosts: set[str] = set()
    req_host = (getattr(request.url, "hostname", "") or "").lower()
    if req_host:
        hosts.add(req_host)
    base_host = _bare_host(getattr(settings, "public_base_url", "") or "")
    if base_host:
        hosts.add(base_host)
    raw = getattr(settings, "public_hosts", "") or os.environ.get("AGENTCENTER_PUBLIC_HOSTS", "")
    for entry in raw.split(","):
        host = _bare_host(entry)
        if host:
            hosts.add(host)
    return hosts


def origin_allowed(request: Any, settings: Any) -> bool:
    """세션 인증 unsafe 요청의 Origin/Referer 허용 여부.

    - Origin 우선, 없으면 Referer. hostname이 허용 집합에 있으면 True.
    - 헤더가 아예 없으면 비브라우저로 간주: 프로덕션 fail-closed(False),
      개발 모드만 True.
    - 명시적 불일치는 모드 무관하게 False."""
    source = request.headers.get("origin") or request.headers.get("referer") or ""
    host = _source_host(source)
    if host:
        return host in _allowed_hosts(request, settings)
    if source:
        # "null" 등 파싱 불가 값 — 명시적이지만 신뢰 불가 출처.
        return False
    # 헤더 부재 — 브라우저 same-origin POST는 Origin을 내므로 비브라우저.
    prod = production_mode() or getattr(settings, "mode", "") == "release"
    if prod:
        logger.warning(
            "csrf origin header missing on %s %s — rejected (production fail-closed)",
            request.method,
            request.url.path,
        )
    return not prod
