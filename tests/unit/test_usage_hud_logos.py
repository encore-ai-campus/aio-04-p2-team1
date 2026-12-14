"""usage_hud.logos — phosphor Logos.swift 파이프라인 포팅 테스트."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from agentcenter.services.usage_hud import logos


def _png(w: int, h: int) -> bytes:
    ihdr = b"\x00\x00\x00\x0dIHDR" + struct.pack(">II", w, h) + b"\x08\x06\x00\x00\x00"
    return b"\x89PNG\r\n\x1a\n" + ihdr


# ── icon_links ──────────────────────────────────────────


def test_icon_links_prefers_largest_png() -> None:
    html = """
    <html><head>
    <link rel="icon" href="/favicon.ico" sizes="16x16">
    <link rel="apple-touch-icon" href="/apple.png" sizes="180x180">
    <link rel="icon" type="image/png" href="/icon-192.png" sizes="192x192">
    <link rel="stylesheet" href="/x.css">
    </head></html>
    """
    links = logos.icon_links(html, "https://example.com/")
    # apple-touch 보너스(+1000)가 크기 점수보다 우선 — Swift iconLinks와 동일 규칙.
    assert links[0] == "https://example.com/apple.png"
    assert links[1] == "https://example.com/icon-192.png"
    assert links[-1] == "https://example.com/favicon.ico"


def test_icon_links_relative_href() -> None:
    html = '<link rel="icon" href="assets/icon.svg">'
    assert logos.icon_links(html, "https://example.com/app/") == [
        "https://example.com/app/assets/icon.svg"
    ]


def test_icon_links_filters_cross_host() -> None:
    """페이지와 다른 호스트의 icon 링크는 CDN 허용목록만 통과 — SSRF 표면 차단."""
    html = """
    <link rel="icon" href="https://evil.example/x.png" sizes="192x192">
    <link rel="icon" href="https://cdn.trusted.net/x.png" sizes="192x192">
    <link rel="icon" href="https://www.gstatic.com/icon.png" sizes="192x192">
    <link rel="icon" href="https://notgstatic.com.evil.net/x.png" sizes="192x192">
    <link rel="icon" href="/local.png" sizes="192x192">
    """
    links = logos.icon_links(html, "https://example.com/")
    assert links == [
        "https://www.gstatic.com/icon.png",
        "https://example.com/local.png",
    ]


# ── image_kind / 크기 검증 ──────────────────────────────


def test_image_kind_png() -> None:
    assert logos.image_kind(_png(100, 100)) == ("png", "image/png")


def test_image_kind_svg() -> None:
    svg = b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"/>'
    assert logos.image_kind(svg) == ("svg", "image/svg+xml")


def test_image_kind_rejects_html() -> None:
    assert logos.image_kind(b"<!DOCTYPE html><html><body>hi</body></html>") is None


def test_acceptable_rejects_tiny_png() -> None:
    assert not logos._acceptable(_png(16, 16), "png")
    assert logos._acceptable(_png(180, 180), "png")


def test_acceptable_svg_any_size() -> None:
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"/>'
    assert logos._acceptable(svg, "svg")


def test_ico_sizes() -> None:
    # ICONDIR: reserved(2) type(2)=1 count(2)=2, entries 16B each
    data = b"\x00\x00\x01\x00" + struct.pack("<H", 2)
    data += bytes([16, 16]) + b"\x00" * 14  # 16x16
    data += bytes([0, 0]) + b"\x00" * 14   # 256x256 (0 = 256)
    sizes = logos._ico_sizes(data)
    assert sorted(sizes) == [(16, 16), (256, 256)]


# ── refresh_logos (네트워크는 _get 모킹) ─────────────────


def _fake_get(mapping: dict[str, tuple[int, bytes]]):
    def fake(url: str) -> tuple[int, bytes, str]:
        status, body = mapping.get(url, (404, b""))
        return status, body, ""

    return fake


def test_refresh_downloads_and_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    png = _png(180, 180)
    mapping = {
        "https://claude.com/icon.png": (200, png),
        "https://mistral.ai": (200, b"<html><head></head></html>"),
        "https://mistral.ai/favicon.ico": (200, b"\x00\x00\x01\x00" + b"\x00" * 100),
    }
    monkeypatch.setattr(logos, "_get", _fake_get(mapping))
    monkeypatch.setattr(logos, "SOURCES", {
        "claude": logos.LogoSource(direct="https://claude.com/icon.png"),
        "mistral": logos.LogoSource(page="https://mistral.ai"),
    })
    got = logos.refresh_logos(tmp_path)
    assert got == ["claude"]
    assert (tmp_path / "claude.png").read_bytes() == png
    # mistral: 페이지에 icon link 없음 → apple-touch 404 → favicon.ico는
    # 아이콘 디렉터리 구조가 없어 _acceptable에서 크기 파싱 실패 → 미채택.
    manifest = logos._load_manifest(tmp_path)
    assert "claude" in manifest and manifest["claude"]["ext"] == "png"


def test_refresh_skips_up_to_date(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    png = _png(180, 180)
    monkeypatch.setattr(
        logos, "_get",
        _fake_get({"https://claude.com/icon.png": (200, png)}),
    )
    monkeypatch.setattr(logos, "SOURCES", {
        "claude": logos.LogoSource(direct="https://claude.com/icon.png"),
    })
    assert logos.refresh_logos(tmp_path) == ["claude"]
    # 스로틀로 즉시 재호출은 스킵 — 스탬프 제거 후에도 manifest version이 같으면 재다운로드 안 함.
    (tmp_path / ".last-attempt").unlink()
    assert logos.refresh_logos(tmp_path) == []
    assert logos.available_icons(tmp_path) == ["claude"]
    assert logos.icon_file(tmp_path, "claude") == tmp_path / "claude.png"


def test_icon_file_rejects_unknown_and_traversal(tmp_path: Path) -> None:
    assert logos.icon_file(tmp_path, "../../etc/passwd") is None
    assert logos.icon_file(tmp_path, "nonexistent") is None


def test_refresh_throttled(tmp_path: Path) -> None:
    (tmp_path / ".last-attempt").touch()
    assert logos.refresh_logos(tmp_path) == []


# ── _public_url (SSRF 차단) ─────────────────────────────


def test_public_url_blocks_non_http_and_private_ip() -> None:
    assert not logos._public_url("file:///etc/passwd")
    assert not logos._public_url("ftp://example.com/x.png")
    assert not logos._public_url("http://127.0.0.1/x.png")
    assert not logos._public_url("http://169.254.169.254/latest/meta-data")
    assert not logos._public_url("http://10.0.0.5/x.png")
    assert not logos._public_url("http://[::1]/x.png")
    # NAT64에 내장된 사설 IPv4·IPv4-mapped 사설 주소도 차단.
    assert not logos._public_url("http://[64:ff9b::a9fe:a9fe]/x.png")
    assert not logos._public_url("http://[::ffff:127.0.0.1]/x.png")
    assert not logos._public_url("not a url")
    assert logos._public_url("https://8.8.8.8/x.png")


def test_public_url_checks_resolved_ips(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_dns(*a, **k):
        return [(None, None, None, None, ("93.184.216.34", 0))]

    monkeypatch.setattr(logos.socket, "getaddrinfo", fake_dns)
    assert logos._public_url("https://icons.example.com/x.png")

    def fake_dns_private(*a, **k):
        return [(None, None, None, None, ("10.1.2.3", 0))]

    monkeypatch.setattr(logos.socket, "getaddrinfo", fake_dns_private)
    assert not logos._public_url("https://internal.corp/x.png")


def test_get_rejects_private_url_before_request() -> None:
    status, body, _ = logos._get("http://169.254.169.254/latest")
    assert (status, body) == (0, b"")
