"""외부 HTTP fetch 공용 유틸 — SSRF 가드, 크기 제한 fetch, JSON dot-path 추출.

jobMate(webutil.py)에서 foundation에 필요한 부분을 그대로 이식.
사용자 지정 URL을 서버가 대신 호출하는 경로(자산 import·OIDC 엔드포인트)에서
localhost/사설 IP 리터럴 접근을 차단한다. DNS 이름은 getaddrinfo로 해석해
결과 IP 전부가 공인인지 검사한다(localtest.me/nip.io/lvh.me 같은
공개 DNS 이름의 사설 IP 해석을 차단). DNS 해석은 OS resolver에 위임되며
getaddrinfo 자체에 타임아웃을 둘 수 없어, 해석 지연 시 호출이 OS의
resolver 타임아웃까지 블로킹될 수 있다(허용된 트레이드오프).

DNS 리바인딩(TOCTOU) 대응: 검증 시점과 실제 접속 시점의 DNS 해석이
달라지면(getaddrinfo가 매번 다른 IP를 반환하는 공격 도메인) 사설 IP로
연결될 수 있다. 이를 막기 위해 fetch_bytes/fetch_json은 검증을 통과한
호스트에 대해 **검증에 사용한 공인 IP 하나를 connect 대상에 고정**한다
(httpcore NetworkBackend 래퍼). TLS SNI와 Host 헤더는 httpcore가
origin(원래 호스트명) 기준으로 생성하므로 도메인 인증서 검증과
가상호스트 라우팅이 그대로 유지된다.
"""

from __future__ import annotations

import ipaddress
import json
import socket
import time
from typing import Any
from urllib.parse import urlparse

import httpcore
import httpx

MAX_FETCH_BYTES = 256 * 1024
DEFAULT_TIMEOUT = 8.0

# SSRF 포트 제한 — 공인 호스트라도 임의 TCP 포트(6379, 8080 등 내부/관리
# 서비스 포트)를 두드리는 것을 차단한다. 일반 웹 리소스는 80/443만 허용한다.
_ALLOWED_PORTS = frozenset({80, 443})

_BLOCKED_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "metadata.google.internal",
    "instance-data",
}
_BLOCKED_SUFFIXES = (".local", ".internal", ".localhost", ".home.arpa")


class FetchError(Exception):
    """외부 fetch 실패 — 네트워크/HTTP/파싱 오류를 하나로 묶는다."""


# NAT64 well-known prefix — 마지막 32bit에 IPv4가 내장된다.
_NAT64_WKP = ipaddress.ip_network("64:ff9b::/96")


def _ip_is_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    # IPv4-mapped IPv6(::ffff:8.8.8.8) — 내장 IPv4 기준으로 판정한다.
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv6Address):
        # 6to4/터널드에 내장된 IPv4가 사설 대역일 수 있다 — Python 3.12.0~3.12.3의
        # ipaddress 테이블은 CVE-2024-4032 수정 전이라 is_global만으로는 부족.
        if ip.sixtofour is not None or ip.teredo is not None:
            return False
        if ip in _NAT64_WKP:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
            return _ip_is_public(embedded)
    # is_global 필수 — is_private/is_loopback 등 개별 플래그만으로는
    # RFC 6598 CGNAT(100.64.0.0/10), 198.18.0.0/15, 문서용 대역 등이
    # 전부 False라 공인으로 통과한다(Tailscale/클라우드 내부망 SSRF).
    return ip.is_global and not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


# services/fetcher 등 sibling 모듈이 동일한 공인 IP 판정을 재사용하도록
# 공개 별칭 — 판정 구현이 두 곳으로 갈라지는 drift를 막는다.
ip_is_public = _ip_is_public


def pinned_transport_for_ip(pinned_ip: str) -> httpx.HTTPTransport:
    """검증된 공인 IP 하나로 connect를 고정하는 transport.

    fetcher처럼 자체 resolver+allowlist로 IP를 먼저 검증한 호출부가
    검증 결과 IP를 넘겨 쓰는 용도 — pinned_transport_for(url)과 달리
    DNS를 다시 해석하지 않아 검증-접속 TOCTOU가 없다."""
    return _PinnedTransport(pinned_ip)


_DNS_CACHE_TTL = 60.0
_DNS_CACHE_MAX = 512
# host -> (만료 monotonic, 공인 IP 튜플). 빈 튜플 = 검증 실패/사설 해석.
_dns_cache: dict[str, tuple[float, tuple[str, ...]]] = {}


def _resolve_public_ips(host: str) -> tuple[str, ...]:
    """DNS 이름이 공인 IP로만 해석되면 그 IP 문자열 튜플, 아니면 빈 튜플.

    getaddrinfo(host, port, proto=IPPROTO_TCP) 결과의 모든 IP가
    _ip_is_public을 만족해야 반환한다. 하나라도 사설/루프백/링크로컬/
    멀티캐스트/예약/unspecified거나 해석 실패(OSError/gaierror)면 빈
    튜플 — 검증 불가한 이름은 거부한다(명확한 일시적 DNS 장애로 인한
    false positive는 허용 범위).

    해석은 OS resolver에 위임 — getaddrinfo에 적용 가능한 타임아웃이
    없어 느린 DNS가 호출을 블로킹할 수 있다(현재 트레이드오프로 허용).
    결과는 60초 TTL 캐시로 반복 조회 비용을 줄인다.
    """
    now = time.monotonic()
    cached = _dns_cache.get(host)
    if cached is not None and cached[0] > now:
        return cached[1]
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except OSError:
        return ()
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            ips = []
            break
        try:
            ip = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            ips = []
            break
        if not _ip_is_public(ip):
            ips = []
            break
        ips.append(str(ip))
    result = tuple(sorted(set(ips)))
    if len(_dns_cache) >= _DNS_CACHE_MAX:
        _dns_cache.clear()
    _dns_cache[host] = (now + _DNS_CACHE_TTL, result)
    return result


def _host_dns_is_public(host: str) -> bool:
    return bool(_resolve_public_ips(host))


def is_safe_fetch_url(url: str) -> bool:
    """http/https + 공인 호스트만 허용.

    IP 리터럴은 직접 _ip_is_public으로 검사하고, DNS 이름은
    _host_dns_is_public으로 해석 결과 전부가 공인인지 확인한다."""
    try:
        parsed = urlparse(url if "://" in url else f"https://{url}")
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port is not None and port not in _ALLOWED_PORTS:
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    if host in _BLOCKED_HOSTNAMES or host.endswith(_BLOCKED_SUFFIXES):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return _host_dns_is_public(host)
    return _ip_is_public(ip)


def _resolves_all_loopback(host: str) -> bool:
    """DNS 해석 결과가 전부 loopback IP인지 검사 — *.localhost 전용.

    `.localhost`는 접미사만으로 loopback을 신뢰할 수 없다 — split-horizon/
    사내 DNS가 임의 IP로 해석할 수 있고, validate_outbound_url은 loopback
    호스트에 http+자격증명을 허용하므로 해석 결과를 실제로 검증한다."""
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except OSError:
        return False
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            return False
        try:
            ip = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            return False
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if not ip.is_loopback:
            return False
        ips.append(str(ip))
    return bool(ips)


def is_loopback_hostname(host: str) -> bool:
    """loopback 호스트 판정 — localhost, loopback IP 리터럴, *.localhost.

    `*.localhost`는 실제 DNS 해석 결과가 전부 loopback일 때만 인정한다
    (사내 DNS가 임의 IP로 해석하는 경우 fail-closed)."""
    h = (host or "").strip().lower().rstrip(".")
    if not h:
        return False
    if h == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return h.endswith(".localhost") and _resolves_all_loopback(h)
    # IPv4-mapped IPv6(::ffff:127.0.0.1) 언래핑 — security.is_loopback_host와
    # 동일 판정을 유지한다.
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def validate_outbound_url(url: str, *, what: str = "url") -> str:
    """자격증명이 실리는 아웃바운드 URL 정책 — 정규화된 URL을 반환한다.

    - scheme은 http/https만, userinfo(내장 credential) 금지.
    - **http는 loopback 전용** — 평문 채널로 공인 호스트에 자격증명을
      보내는 것을 금지한다.
    - 비-loopback 호스트는 is_safe_fetch_url(SSRF 가드) 통과 필수.
    위반 시 FetchError(에러 메시지에 URL 원문/자격증명 미포함)."""
    raw = (url or "").strip()
    if not raw:
        raise FetchError(f"{what}_empty")
    if "://" not in raw:
        raw = f"https://{raw}"
    try:
        parsed = urlparse(raw)
    except ValueError as e:
        raise FetchError(f"{what}_invalid") from e
    if parsed.scheme not in ("http", "https"):
        raise FetchError(f"{what}_scheme")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise FetchError(f"{what}_no_host")
    if parsed.username or parsed.password:
        raise FetchError(f"{what}_credentials")
    loopback = is_loopback_hostname(host)
    if parsed.scheme == "http" and not loopback:
        raise FetchError(f"{what}_https_required")
    if not loopback and not is_safe_fetch_url(raw):
        raise FetchError(f"{what}_not_allowed")
    return raw.rstrip("/")


def pinned_transport_for(url: str) -> httpx.HTTPTransport | None:
    """공인 호스트 URL용 DNS-pinned transport를 반환한다.

    loopback·검증 불가 호스트는 None — 호출자가 일반 transport를 쓰면
    된다(루프백은 리바인딩 대상이 아니고, 검증 불가 호스트는
    validate_outbound_url이 이미 거부했어야 한다)."""
    pinned = _pinned_ip_for(url)
    if pinned is None:
        return None
    return _PinnedTransport(pinned)


def assert_safe_fetch_url(url: str) -> None:
    """SSRF 가드 — 안전하지 않으면 FetchError."""
    if not is_safe_fetch_url(url):
        raise FetchError("url_not_allowed")


class _PinnedSyncBackend(httpcore.SyncBackend):
    """connect_tcp의 대상을 검증된 공인 IP로 고정하는 NetworkBackend.

    httpcore는 TLS SNI(server_hostname)와 Host 헤더를 origin(원래 URL의
    호스트명)에서 가져오므로, 여기서 connect 주소만 IP로 바꿔도
    인증서 검증·가상호스트는 원래 도메인 기준으로 동작한다.
    DNS 리바인딩(검증 후 재해석)이 차단된다.
    """

    def __init__(self, pinned_ip: str) -> None:
        self._pinned_ip = pinned_ip

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        return super().connect_tcp(
            self._pinned_ip,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )


class _PinnedTransport(httpx.HTTPTransport):
    """pinned IP로만 연결하는 httpx transport — fetch 1회 = origin 1개."""

    def __init__(self, pinned_ip: str) -> None:
        super().__init__()
        # super().__init__이 만든 기본 pool을 pinned backend pool로 교체.
        # ssl_context는 httpx 기본 생성 결과(verify=True)를 그대로 재사용.
        old_pool = self._pool
        self._pool = httpcore.ConnectionPool(
            ssl_context=old_pool._ssl_context,  # noqa: SLF001 - httpcore 내부 속성
            network_backend=_PinnedSyncBackend(pinned_ip),
        )
        old_pool.close()


def _pinned_ip_for(url: str) -> str | None:
    """검증 통과 URL의 connect 대상이 될 공인 IP 1개를 반환.

    is_safe_fetch_url과 동일한 검증을 거치되, DNS 이름은 검증에 사용한
    해석 결과(캐시된 공인 IP 목록) 중 첫 번째를 고정한다. IP 리터럴은
    그 자체를 반환. 검증 불가/사설이면 None."""
    try:
        parsed = urlparse(url if "://" in url else f"https://{url}")
    except ValueError:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is not None and port not in _ALLOWED_PORTS:
        return None
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return None
    if host in _BLOCKED_HOSTNAMES or host.endswith(_BLOCKED_SUFFIXES):
        return None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ips = _resolve_public_ips(host)
        return ips[0] if ips else None
    return str(ip) if _ip_is_public(ip) else None


def _read_limited(resp: httpx.Response, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    for chunk in resp.iter_bytes(8192):
        chunks.append(chunk)
        total += len(chunk)
        if total >= max_bytes:
            break
    return b"".join(chunks)[:max_bytes]


def fetch_bytes(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    max_bytes: int = MAX_FETCH_BYTES,
) -> bytes:
    """GET → 본문 bytes (max_bytes에서 절단). 리다이렉트는 따라가지 않는다
    (리다이렉트 대상이 가드를 우회할 수 있으므로).

    DNS 이름은 검증에 사용한 공인 IP로 connect를 고정해 DNS 리바인딩을
    차단한다(_PinnedTransport). 고정에 실패하면 FetchError."""
    assert_safe_fetch_url(url)
    pinned = _pinned_ip_for(url)
    if pinned is None:
        raise FetchError("url_not_allowed")
    try:
        with (
            _PinnedTransport(pinned) as transport,
            httpx.Client(transport=transport, timeout=timeout) as client,
            client.stream("GET", url, headers=headers or {}, follow_redirects=False) as resp,
        ):
            if resp.status_code >= 400:
                raise FetchError(f"http_{resp.status_code}")
            return _read_limited(resp, max_bytes)
    except FetchError:
        raise
    except httpx.HTTPError as e:
        raise FetchError(type(e).__name__) from e


def fetch_json(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    max_bytes: int = MAX_FETCH_BYTES,
) -> Any:
    """GET → JSON 파싱 결과. 파싱 실패 시 FetchError."""
    body = fetch_bytes(url, headers=headers, timeout=timeout, max_bytes=max_bytes)
    try:
        return json.loads(body.decode("utf-8", errors="replace"))
    except (ValueError, UnicodeDecodeError) as e:
        raise FetchError("invalid_json") from e


def dig_path(data: Any, path: str) -> Any:
    """dot-path 탐색 — dict 키와 list 인덱스("items.0.name") 지원.
    path가 비어 있으면 data 그대로."""
    cur = data
    if not path:
        return cur
    for part in str(path).split("."):
        if part == "":
            continue
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit():
            idx = int(part)
            cur = cur[idx] if idx < len(cur) else None
        else:
            return None
        if cur is None:
            return None
    return cur


def extract_json_path(data: Any, path: str) -> Any:
    """json_path 추출 — 빈 path는 본문 전체."""
    return dig_path(data, path)


def find_item_list(data: Any, path: str = "") -> list[Any]:
    """응답에서 아이템 리스트 탐색 — path 지정 시 해당 위치, 아니면
    첫 번째 list 값을 가진 흔한 키(items/results/data/issues/value)를 찾는다."""
    if path:
        v = dig_path(data, path)
        return v if isinstance(v, list) else []
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("items", "results", "data", "issues", "value", "nodes"):
            v = data.get(key)
            if isinstance(v, list):
                return v
        for v in data.values():
            if isinstance(v, list):
                return v
    return []


def host_of(url: str) -> str:
    """로깅용 호스트 추출 — 실패 시 빈 문자열."""
    try:
        return (urlparse(url).hostname or "")[:80]
    except ValueError:
        return ""


def resolve_host(host: str) -> str:
    """테스트/진단용 DNS 해석 — 실패 시 원문 반환."""
    try:
        return socket.gethostbyname(host)
    except OSError:
        return host
