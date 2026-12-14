"""출처 정책 — 허용 호스트 집합 계산·enqueue/실행 시점 URL 검사.

분할 전 services/catalog.py의 "출처 정책" 섹션."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from ...store.db import Store
from ..fetcher import collect_allowlist_hosts
from .common import logger
from .errors import AssetImportError


def _extra_allowed_hosts(settings: Any) -> list[str]:
    raw = str(getattr(settings, "asset_allowed_hosts", "") or "")
    return [h.strip() for h in raw.split(",") if h.strip()]


def allowed_hosts(store: Store, settings: Any, organization_id: str) -> set[str]:
    """이 조직이 import할 수 있는 호스트 집합 — sources.allowed=1
    (org+공개) + AGENTCENTER_ASSET_ALLOWED_HOSTS 추가분.

    collect_allowlist_hosts(fetcher)는 list_sources 기본 limit=200에
    묶여 있다 — 승인 출처가 200건을 넘으면 뒤쪽 호스트가 누락되므로
    같은 규칙으로 상위 limit을 재조회해 합친다(fetcher.py는 수정 범위
    밖이라 여기서 보완)."""
    hosts = collect_allowlist_hosts(
        store, organization_id, extra_hosts=_extra_allowed_hosts(settings)
    )
    try:
        rows = store.list_sources(
            organization_id, include_public=True, allowed_only=True, limit=1000
        )
    except Exception:
        logger.warning("sources re-list failed — keeping base allowlist", exc_info=True)
        rows = []
    for row in rows:
        try:
            host = (urlsplit(str(row.get("source_url") or "")).hostname or "").lower()
        except ValueError:
            continue
        if host:
            hosts.add(host.rstrip("."))
    return hosts


def _host_in_allowlist(host: str, hosts: set[str]) -> bool:
    """fetcher._host_allowed와 동일 규칙 — 정확 일치 또는 점 경계 접미사."""
    host = host.lower().rstrip(".")
    return any(host == h or host.endswith("." + h) for h in hosts)


def _check_source_url(store: Store, settings: Any, organization_id: str, source_url: str) -> str:
    """enqueue 시점 경량 정책 검사 — (host) 반환, 위반 시 AssetImportError.

    DNS 재해석·사설 IP·리다이렉트 재검사는 fetcher가 job 실행 시 수행한다
    — 여기서는 스킴·자격증명·allowlist 호스트만 본다(fail-fast 4xx용)."""
    url = source_url.strip()
    try:
        parts = urlsplit(url)
    except ValueError as e:
        raise AssetImportError("invalid_url", f"invalid source_url: {e}") from e
    scheme = parts.scheme.lower()
    if scheme != "https":
        # http는 allow_private_networks(테스트 전용)에서만 fetcher가 허용 —
        # import API는 운영 경로이므로 https만 받는다.
        raise AssetImportError("not_allowed_scheme", "source_url must use https")
    if parts.username is not None or parts.password is not None:
        raise AssetImportError("credentials_in_url", "userinfo credentials are not allowed")
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        raise AssetImportError("invalid_url", "source_url has no host")
    hosts = allowed_hosts(store, settings, organization_id)
    if not _host_in_allowlist(host, hosts):
        raise AssetImportError("host_not_allowed", f"host is not an allowed asset source: {host}")
    return host


def _matching_source(store: Store, organization_id: str, host: str) -> dict[str, Any] | None:
    """요청 호스트를 커버하는 allowed source 행 — source_id·policy_version
    기록용. 복수 매칭 시 가장 긴(구체적인) 호스트의 출처를 고른다."""
    best: dict[str, Any] | None = None
    best_len = -1
    for row in store.list_sources(
        organization_id, include_public=True, allowed_only=True, limit=1000
    ):
        try:
            src_host = (urlsplit(str(row.get("source_url") or "")).hostname or "").lower()
        except ValueError:
            continue
        src_host = src_host.rstrip(".")
        if not src_host:
            continue
        matched = host == src_host or host.endswith("." + src_host)
        if matched and len(src_host) > best_len:
            best = dict(row)
            best_len = len(src_host)
    return best
