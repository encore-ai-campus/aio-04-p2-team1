"""안전한 출처 fetch — 허용 출처 allowlist + SSRF 방어 (17 §6, UT-016).

계약:
- HTTPS 전용(http는 allow_private_networks=True일 때만 — 테스트 전용).
- sources 테이블 allowed=1 행의 호스트 접미사 + 설정 추가 allowlist만 허용.
- URL 내 자격증명(userinfo) 거부, 비http(s) 스킴 거부.
- 매 요청·리다이렉트 홉마다 DNS 재해석 후 resolved IP 전부가 공인 주소인지
  검사 — 사설/loopback/link-local/multicast/reserved/메타데이터 대역과
  IPv4-mapped IPv6 변형을 차단한다(webutil.ip_is_public 단일 판정,
  is_global 필수로 CGNAT/NAT64/6to4/터널 우회도 차단).
- 검증에 사용한 공인 IP로 connect를 고정(_PinnedTransport)해 DNS
  리바인딩 TOCTOU를 차단 — 매 홉마다 새 client+transport를 만든다.
- 리다이렉트는 수동 추적(최대 5회), 각 Location을 새 URL로 재검증.
- 본문은 스트리밍으로 읽어 max_bytes 초과 시 즉시 중단(압축 해제 후
  크기는 httpx가 content-encoding을 자동 해제한 결과 기준).
- transport/resolver는 주입 가능 — 테스트는 httpx.MockTransport와 가짜
  resolver로 실제 네트워크·DNS 없이 검증한다. 프로덕션 호출부는 주입하지
  않는다.

이 모듈은 네트워크 경계다 — 호출부(services/catalog.py import 오케스트레이션)는
반환된 bytes를 extractor로 넘기고, 이 모듈은 내용을 해석·실행하지 않는다.
"""

from __future__ import annotations

import ipaddress
import logging
import socket
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from ..webutil import _ALLOWED_PORTS, ip_is_public, pinned_transport_for_ip

logger = logging.getLogger("agentcenter.services.fetcher")

# 리다이렉트 수동 추적 상한 — 무한 루프·우회 체인 차단.
_MAX_REDIRECTS = 5
# hop 사이에 허용되는 3xx 외 오류는 fetch_failed로 분류한다.
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}

Resolver = Callable[[str, int], list[str]]
"""host,port → IP 문자열 목록. 기본 구현은 getaddrinfo."""


class FetchError(Exception):
    """fetch 실패 — reason이 호출부의 오류 분류·로그 코드다.

    reason: not_allowed_scheme | host_not_allowed | credentials_in_url |
    private_address | too_many_redirects | too_large | fetch_failed"""

    def __init__(self, reason: str, message: str = "") -> None:
        self.reason = reason
        super().__init__(message or reason)


@dataclass(frozen=True)
class FetchResult:
    """fetch 결과 — 본문 bytes + 최종 URL(리다이렉트 후) + content_type."""

    data: bytes
    final_url: str
    content_type: str
    status_code: int


def _default_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return sorted({str(info[4][0]) for info in infos})


def _normalize_allowlist_entries(entries: Iterable[str]) -> set[str]:
    """allowlist 항목 정규화 — 호스트 소문자, 스킴/경로/포트 제거, 선행 와일드카드
    표기(`*.example.com`)는 접미사 매칭과 동일 의미로 펼친다."""
    hosts: set[str] = set()
    for raw in entries:
        entry = str(raw or "").strip().lower()
        if not entry:
            continue
        if "://" in entry:
            entry = urlsplit(entry).hostname or ""
        elif entry.startswith("[") and entry.endswith("]"):
            entry = entry[1:-1]  # [::1] 형태 IPv6 리터럴
        elif entry.count(":") == 1:
            # host:port 형태 — 포트는 매칭에서 제외한다(스킴 기본 포트만
            # 허용하는 정책은 호출부 책임). 콜론이 여러 개면 IPv6 리터럴.
            entry = entry.split(":", 1)[0]
        else:
            entry = entry.split("/", 1)[0]
        entry = entry.lstrip("*.").rstrip(".")
        if entry:
            hosts.add(entry)
    return hosts


def _host_allowed(host: str, allowlist: set[str]) -> bool:
    """정확 일치 또는 점 경계 접미사 일치 — `notexample.com`은
    `example.com`에 매칭되지 않는다."""
    host = host.lower().rstrip(".")
    for allowed in allowlist:
        if host == allowed or host.endswith("." + allowed):
            return True
    return False


def _check_resolved_ips(ips: list[str]) -> None:
    """resolve된 IP 전부가 공인인지 — 하나라도 사설이면 차단(재바인딩·
    다중 A 레코드 우회 방지). 판정은 webutil.ip_is_public 단일 구현
    (is_global 필수 — CGNAT/NAT64/6to4 터널 내장 사설 IP까지 차단)."""
    for raw in ips:
        try:
            ip = ipaddress.ip_address(raw)
        except ValueError:
            raise FetchError("private_address", f"unparseable resolved ip: {raw!r}") from None
        if not ip_is_public(ip):
            raise FetchError("private_address", f"resolved address is not public: {raw}")


def _validate_url(
    url: str,
    *,
    allowlist: set[str],
    resolver: Resolver,
    allow_private_networks: bool,
) -> tuple[str, int, str | None]:
    """URL 1건 검증 — (hostname, port, pinned_ip) 반환. 실패 시 FetchError.

    pinned_ip는 connect를 고정할 검증 통과 공인 IP — 도메인은 resolver가
    반환한 첫 IP, IP 리터럴은 그 자체, allow_private_networks(테스트
    전용)는 None. 호출부는 이 IP로만 접속해 DNS 리바인딩 TOCTOU를
    차단한다(_PinnedTransport)."""
    try:
        parts = urlsplit(url)
    except ValueError as e:
        raise FetchError("not_allowed_scheme", f"invalid url: {e}") from e
    scheme = parts.scheme.lower()
    if scheme != "https" and not (allow_private_networks and scheme == "http"):
        raise FetchError("not_allowed_scheme", f"scheme not allowed: {scheme or '(none)'}")
    if parts.username is not None or parts.password is not None:
        raise FetchError("credentials_in_url", "userinfo credentials are not allowed")
    host = parts.hostname
    if not host:
        raise FetchError("host_not_allowed", "url has no host")
    host = host.lower().rstrip(".")
    if not _host_allowed(host, allowlist):
        raise FetchError("host_not_allowed", f"host not in allowlist: {host}")
    try:
        port = parts.port if parts.port is not None else (443 if scheme == "https" else 80)
    except ValueError as e:
        raise FetchError("host_not_allowed", f"invalid port: {e}") from e

    if allow_private_networks:
        # 테스트 전용 우회 — 사설망 fetch를 명시적으로 허용한다. 운영
        # 호출부는 이 플래그를 절대 켜지 않는다.
        return host, port, None
    # 공개 경로는 webutil.is_safe_fetch_url과 같은 포트 정책 — 허용된
    # 호스트라도 임의 포트(:22, :6379 등 다른 서비스)로의 연결을 막는다.
    if port not in _ALLOWED_PORTS:
        raise FetchError("port_not_allowed", f"port not allowed: {port}")

    # IP 리터럴은 resolver 없이 직접 판정, 도메인은 resolver로 전부 조회.
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not ip_is_public(literal):
            raise FetchError("private_address", f"ip literal is not public: {host}")
        return host, port, host
    try:
        ips = resolver(host, port)
    except FetchError:
        raise
    except Exception as e:
        raise FetchError("fetch_failed", f"dns resolution failed for {host}: {e}") from e
    if not ips:
        raise FetchError("fetch_failed", f"dns resolution returned no addresses: {host}")
    _check_resolved_ips(ips)
    # 검증에 사용한 첫 공인 IP로 connect를 고정 — 재해석 리바인딩 차단.
    return host, port, ips[0]


def fetch_url(
    url: str,
    *,
    allowlist_hosts: Iterable[str],
    transport: httpx.BaseTransport | None = None,
    resolver: Resolver | None = None,
    max_bytes: int = 50 * 1024 * 1024,
    timeout: float = 30.0,
    allow_private_networks: bool = False,
) -> FetchResult:
    """허용 출처 URL을 안전하게 fetch한다.

    - allowlist_hosts: sources.allowed=1 행의 호스트 + env 추가 목록 등
      호출부가 합쳐서 넘기는 최종 허용 집합.
    - transport/resolver: 테스트 주입용. 운영은 None(실제 httpx/DNS).
    - allow_private_networks: 테스트 전용 — True면 http 스킴과 사설 IP를
      허용한다. 운영 경로에서 사용 금지.
    """
    allowlist = _normalize_allowlist_entries(allowlist_hosts)
    resolve: Resolver = resolver or _default_resolver
    current = url
    for _hop in range(_MAX_REDIRECTS + 1):
        _host, _port, pinned_ip = _validate_url(
            current,
            allowlist=allowlist,
            resolver=resolve,
            allow_private_networks=allow_private_networks,
        )
        # DNS 리바인딩 방지 — 검증에 사용한 공인 IP로 connect를 고정한다.
        # transport 주입(테스트 MockTransport)·pinned_ip=None
        # (allow_private_networks 테스트 경로)은 pinning 없이 쓴다.
        hop_transport = transport
        if hop_transport is None and pinned_ip is not None:
            hop_transport = pinned_transport_for_ip(pinned_ip)
        client = httpx.Client(
            transport=hop_transport,
            timeout=timeout,
            follow_redirects=False,
        )
        try:
            with client.stream("GET", current) as resp:
                status = resp.status_code
                if status in _REDIRECT_STATUSES:
                    location = resp.headers.get("location", "")
                    if not location:
                        raise FetchError("fetch_failed", "redirect without location")
                    current = urljoin(current, location)
                    continue
                if status < 200 or status >= 300:
                    raise FetchError("fetch_failed", f"http status {status}")
                # 본문 스트리밍 — max_bytes 초과 시 즉시 중단.
                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise FetchError("too_large", f"body exceeds {max_bytes} bytes")
                    chunks.append(chunk)
                return FetchResult(
                    data=b"".join(chunks),
                    final_url=str(resp.url),
                    content_type=resp.headers.get("content-type", ""),
                    status_code=status,
                )
        except FetchError:
            raise
        except httpx.HTTPError as e:
            raise FetchError("fetch_failed", f"http error: {type(e).__name__}") from e
        finally:
            client.close()
    raise FetchError("too_many_redirects", f"exceeded {_MAX_REDIRECTS} redirects")


def collect_allowlist_hosts(
    store: Any,
    organization_id: str,
    *,
    extra_hosts: Iterable[str] = (),
) -> set[str]:
    """sources 테이블 allowed=1 행의 호스트 + 추가 호스트를 합친 허용 집합.

    fetch_url의 allowlist_hosts 인자로 그대로 쓸 수 있는 정규화된 집합을
    반환한다 — URL에서 hostname만 추출해 담는다(스킴/경로는 무시)."""
    hosts: set[str] = set()
    try:
        rows = store.list_sources(organization_id, include_public=True, allowed_only=True)
    except Exception:
        # sources 테이블이 없는 구 스키마에서는 빈 allowlist — fetch는
        # host_not_allowed로 실패한다(fail-closed).
        logger.warning("sources lookup failed — empty asset allowlist", exc_info=True)
        rows = []
    for row in rows:
        try:
            host = urlsplit(str(row.get("source_url") or "")).hostname
        except ValueError:
            host = None
        if host:
            hosts.add(host.lower())
    hosts |= _normalize_allowlist_entries(extra_hosts)
    return hosts
