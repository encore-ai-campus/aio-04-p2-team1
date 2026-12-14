"""UT-016 — fetcher SSRF·allowlist·한도 단위 테스트 (17 §6).

실제 네트워크/DNS 없이 httpx.MockTransport + 주입 resolver로 검증한다.
allow_private_networks는 어떤 테스트에서도 켜지 않는다 — 프로덕션
계약(HTTPS only + 공인 IP only)을 그대로 시험한다.
"""

from __future__ import annotations

import httpx
import pytest

from agentcenter.services.fetcher import FetchError, fetch_url

PUBLIC_IP = "93.184.216.34"


def _resolver_public(host: str, port: int) -> list[str]:
    return [PUBLIC_IP]


def _resolver_private(host: str, port: int) -> list[str]:
    return ["10.0.0.7"]


def _resolver_mixed(host: str, port: int) -> list[str]:
    # 공인+사설 혼합 — 하나라도 사설이면 차단돼야 한다.
    return [PUBLIC_IP, "192.168.0.1"]


def _transport(handler) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


def test_allowed_host_fetch_ok() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"hello", headers={"content-type": "text/plain"})

    result = fetch_url(
        "https://example.com/pkg.tar.gz",
        allowlist_hosts=["example.com"],
        transport=_transport(handler),
        resolver=_resolver_public,
    )
    assert result.data == b"hello"
    assert result.final_url == "https://example.com/pkg.tar.gz"
    assert result.content_type.startswith("text/plain")
    assert result.status_code == 200


def test_subdomain_suffix_allowed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"ok")

    result = fetch_url(
        "https://cdn.example.com/file",
        allowlist_hosts=["example.com"],
        transport=_transport(handler),
        resolver=_resolver_public,
    )
    assert result.status_code == 200


def test_suffix_does_not_match_bare_domain() -> None:
    # notexample.com은 example.com의 점 경계 접미사가 아니다.
    with pytest.raises(FetchError) as ei:
        fetch_url(
            "https://notexample.com/x",
            allowlist_hosts=["example.com"],
            transport=_transport(lambda r: httpx.Response(200, content=b"x")),
            resolver=_resolver_public,
        )
    assert ei.value.reason == "host_not_allowed"


def test_https_only() -> None:
    with pytest.raises(FetchError) as ei:
        fetch_url(
            "http://example.com/x",
            allowlist_hosts=["example.com"],
            transport=_transport(lambda r: httpx.Response(200, content=b"x")),
            resolver=_resolver_public,
        )
    assert ei.value.reason == "not_allowed_scheme"


def test_non_http_scheme_rejected() -> None:
    with pytest.raises(FetchError) as ei:
        fetch_url(
            "ftp://example.com/x",
            allowlist_hosts=["example.com"],
            transport=_transport(lambda r: httpx.Response(200, content=b"x")),
            resolver=_resolver_public,
        )
    assert ei.value.reason == "not_allowed_scheme"


def test_userinfo_credentials_rejected() -> None:
    with pytest.raises(FetchError) as ei:
        fetch_url(
            "https://user:pass@example.com/x",
            allowlist_hosts=["example.com"],
            transport=_transport(lambda r: httpx.Response(200, content=b"x")),
            resolver=_resolver_public,
        )
    assert ei.value.reason == "credentials_in_url"


def test_private_ip_literal_rejected() -> None:
    for url in ("https://127.0.0.1/x", "https://10.1.2.3/x", "https://[::1]/x"):
        with pytest.raises(FetchError) as ei:
            fetch_url(
                url,
                allowlist_hosts=["127.0.0.1", "10.1.2.3", "::1"],
                transport=_transport(lambda r: httpx.Response(200, content=b"x")),
                resolver=_resolver_public,
            )
        assert ei.value.reason == "private_address", url


def test_dns_private_resolution_rejected() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x")

    with pytest.raises(FetchError) as ei:
        fetch_url(
            "https://internal.example.com/x",
            allowlist_hosts=["example.com"],
            transport=_transport(handler),
            resolver=_resolver_private,
        )
    assert ei.value.reason == "private_address"


def test_dns_mixed_resolution_rejected() -> None:
    """A레코드 중 하나라도 사설이면 차단 — 멀티 레코드 우회 방지."""
    with pytest.raises(FetchError) as ei:
        fetch_url(
            "https://mixed.example.com/x",
            allowlist_hosts=["example.com"],
            transport=_transport(lambda r: httpx.Response(200, content=b"x")),
            resolver=_resolver_mixed,
        )
    assert ei.value.reason == "private_address"


def test_link_local_metadata_ip_rejected() -> None:
    def resolver_169(host: str, port: int) -> list[str]:
        return ["169.254.169.254"]

    with pytest.raises(FetchError) as ei:
        fetch_url(
            "https://metadata.example.com/latest",
            allowlist_hosts=["example.com"],
            transport=_transport(lambda r: httpx.Response(200, content=b"x")),
            resolver=resolver_169,
        )
    assert ei.value.reason == "private_address"


def test_redirect_to_disallowed_host_rejected() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "a.example.com":
            return httpx.Response(302, headers={"location": "https://evil.example.org/x"})
        return httpx.Response(200, content=b"x")

    with pytest.raises(FetchError) as ei:
        fetch_url(
            "https://a.example.com/start",
            allowlist_hosts=["example.com"],
            transport=_transport(handler),
            resolver=_resolver_public,
        )
    assert ei.value.reason == "host_not_allowed"


def test_redirect_chain_revalidated_each_hop() -> None:
    """a→b(허용)→c(DNS 사설) — 마지막 홉도 재검증돼야 한다."""

    def resolver(host: str, port: int) -> list[str]:
        if host == "c.example.com":
            return ["10.9.9.9"]
        return [PUBLIC_IP]

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "a.example.com":
            return httpx.Response(301, headers={"location": "https://b.example.com/step2"})
        if host == "b.example.com":
            return httpx.Response(302, headers={"location": "https://c.example.com/step3"})
        return httpx.Response(200, content=b"x")

    with pytest.raises(FetchError) as ei:
        fetch_url(
            "https://a.example.com/start",
            allowlist_hosts=["example.com"],
            transport=_transport(handler),
            resolver=resolver,
        )
    assert ei.value.reason == "private_address"


def test_too_many_redirects() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "https://example.com/loop"})

    with pytest.raises(FetchError) as ei:
        fetch_url(
            "https://example.com/start",
            allowlist_hosts=["example.com"],
            transport=_transport(handler),
            resolver=_resolver_public,
        )
    assert ei.value.reason == "too_many_redirects"


def test_too_large_enforced() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 100)

    with pytest.raises(FetchError) as ei:
        fetch_url(
            "https://example.com/big",
            allowlist_hosts=["example.com"],
            transport=_transport(handler),
            resolver=_resolver_public,
            max_bytes=10,
        )
    assert ei.value.reason == "too_large"


def test_http_error_is_fetch_failed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, content=b"nope")

    with pytest.raises(FetchError) as ei:
        fetch_url(
            "https://example.com/missing",
            allowlist_hosts=["example.com"],
            transport=_transport(handler),
            resolver=_resolver_public,
        )
    assert ei.value.reason == "fetch_failed"


def test_empty_allowlist_denies_all() -> None:
    with pytest.raises(FetchError) as ei:
        fetch_url(
            "https://example.com/x",
            allowlist_hosts=[],
            transport=_transport(lambda r: httpx.Response(200, content=b"x")),
            resolver=_resolver_public,
        )
    assert ei.value.reason == "host_not_allowed"


def test_disallowed_ports_rejected() -> None:
    """공개 경로는 80/443만 허용 — 허용 호스트라도 임의 포트 연결 차단."""
    for url in (
        "https://example.com:6379/x",
        "https://example.com:22/x",
        "https://example.com:8443/x",
    ):
        with pytest.raises(FetchError) as ei:
            fetch_url(
                url,
                allowlist_hosts=["example.com"],
                transport=_transport(lambda r: httpx.Response(200, content=b"x")),
                resolver=_resolver_public,
            )
        assert ei.value.reason == "port_not_allowed", url


def test_cgnat_and_transition_ranges_rejected() -> None:
    """RFC 6598 CGNAT(100.64/10)·198.18/15 등 is_global=False 대역은
    is_private 계열 플래그가 False여도 공인이 아니다 — webutil 단일
    판정으로 차단되는지 회귀 검증."""
    for ip in ("100.64.0.1", "100.127.255.254", "198.18.0.1", "198.19.255.1"):

        def resolver(host: str, port: int, _ip: str = ip) -> list[str]:
            return [_ip]

        with pytest.raises(FetchError) as ei:
            fetch_url(
                "https://example.com/x",
                allowlist_hosts=["example.com"],
                transport=_transport(lambda r: httpx.Response(200, content=b"x")),
                resolver=resolver,
            )
        assert ei.value.reason == "private_address", ip


def test_nat64_embedded_private_rejected() -> None:
    """NAT64 WKP(64:ff9b::/96) 내부 IPv4가 사설이면 차단."""
    with pytest.raises(FetchError) as ei:
        fetch_url(
            "https://example.com/x",
            allowlist_hosts=["example.com"],
            transport=_transport(lambda r: httpx.Response(200, content=b"x")),
            resolver=lambda h, p: ["64:ff9b::a00:1"],  # 10.0.0.1 내장
        )
    assert ei.value.reason == "private_address"


def test_pinned_transport_uses_validated_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    """DNS 리바인딩 회귀 — transport 미주입 시 검증에 사용한 resolver의
    공인 IP로 pinned transport가 생성돼야 한다."""
    from agentcenter.services import fetcher

    calls: list[str] = []

    def _fake_pinned(ip: str) -> httpx.MockTransport:
        calls.append(ip)
        return httpx.MockTransport(lambda r: httpx.Response(200, content=b"ok"))

    monkeypatch.setattr(fetcher, "pinned_transport_for_ip", _fake_pinned)

    # transport 미주입 + resolver 공인 IP → pinned transport가 검증된
    # IP로 생성되고, 그 transport로 실제 요청이 수행돼야 한다.
    result = fetch_url(
        "https://example.com/x",
        allowlist_hosts=["example.com"],
        resolver=_resolver_public,
    )
    assert result.data == b"ok"
    assert calls == [PUBLIC_IP]
