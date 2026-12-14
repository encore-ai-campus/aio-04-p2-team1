"""Provider logo fetcher — phosphor-hud Logos.swift 포팅 (spec 011 후속).

phosphor-hud는 각 서비스 웹사이트에서 파비콘을 내려받아 ~/.config/phosphor/icons에
저장한다. 웹 HUD에는 로컬 파일시스템이 없으므로 서버가 같은 파이프라인을 돌려
`<artifact_root>/../usage-icons/<id>.<ext>`에 저장하고
`GET /usage/hud/icons/{id}`로 서빙한다. 실패 시 웹은 모노그램으로 폴백한다.

원본과 동일한 규칙:
- 소스는 Logos.swift sources 테이블 + 카탈로그 전체 id 커버.
- direct URL 우선, 없으면 페이지 HTML의 <link rel=icon> 후보를 점수순으로 시도,
  apple-touch-icon → /favicon.ico 순 폴백(원본에 없던 favicon.ico 폴백 추가 —
  mistral.ai처럼 icon link가 없는 사이트 대응).
- 래스터 이미지는 한 변 ≥64px만 채택(favicon 16px는 흐려 보임), SVG는 그대로.
- manifest(.downloaded.json)의 version이 소스 version과 같으면 재다운로드 안 함.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import socket
import struct
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("agentcenter.usage_hud.logos")

_FETCH_TIMEOUT = 15.0
_MAX_BYTES = 512 * 1024
_MIN_DIM = 64
_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Safari/605.1.15"
)
_REFRESH_INTERVAL_SECONDS = 3600.0


@dataclass(frozen=True)
class LogoSource:
    page: str | None = None
    direct: str | None = None
    version: int = 1


# phosphor-hud Logos.swift sources 이식 + 나머지 카탈로그 id 확장.
# page가 있으면 <link rel=icon>을 긁고, direct가 있으면 그 URL을 먼저 시도한다.
SOURCES: dict[str, LogoSource] = {
    "claude": LogoSource(direct="https://claude.com/icon.png"),
    "codex": LogoSource(page="https://chatgpt.com"),
    "gemini": LogoSource(page="https://gemini.google.com"),
    "antigravity": LogoSource(
        page="https://antigravity.google",
        direct="https://antigravity.google/assets/image/antigravity-logo.png",
        version=2,
    ),
    "grok": LogoSource(page="https://grok.com"),
    "grokbot": LogoSource(page="https://grok.com"),
    "copilot": LogoSource(
        direct="https://raw.githubusercontent.com/primer/octicons/main/icons/copilot-48.svg",
        version=2,
    ),
    "muse": LogoSource(page="https://dev.meta.ai/products/muse-code", version=2),
    "cursor": LogoSource(page="https://cursor.com"),
    # perplexity.ai는 urllib을 403으로 차단 — DDG 파비콘 서비스의 192px PNG 사용.
    "perplexity": LogoSource(
        page="https://www.perplexity.ai",
        direct="https://icons.duckduckgo.com/ip3/perplexity.ai.ico",
    ),
    "openrouter": LogoSource(page="https://openrouter.ai"),
    "mistral": LogoSource(page="https://mistral.ai"),
    "deepseek": LogoSource(page="https://www.deepseek.com"),
    # 카탈로그 확장분
    "warp": LogoSource(page="https://warp.dev"),
    "jetbrains": LogoSource(page="https://www.jetbrains.com"),
    "zed": LogoSource(page="https://zed.dev"),
    "amp": LogoSource(page="https://ampcode.com"),
    "kimi": LogoSource(page="https://www.kimi.com"),
    "droid": LogoSource(page="https://factory.ai"),
    "opencode": LogoSource(page="https://opencode.ai"),
    # aider.chat에는 파비콘이 없음 — GitHub org 아바타(384px) 사용.
    "aider": LogoSource(direct="https://github.com/Aider-AI.png"),
    "gemini-app": LogoSource(page="https://gemini.google.com/app"),
    "google-ai-credits": LogoSource(
        direct="https://fonts.gstatic.com/s/i/productlogos/googleg/v6/24px.svg"
    ),
    "gemini-api": LogoSource(page="https://aistudio.google.com"),
    "vertex": LogoSource(page="https://cloud.google.com/vertex-ai"),
    "cline": LogoSource(page="https://cline.bot"),
    # roocode.com은 방치돼 roomote.dev로 리다이렉트 — open-vsx 확장 아이콘 사용.
    "roo": LogoSource(
        direct="https://open-vsx.org/api/RooVeterinaryInc/roo-cline/3.54.0/file/icon.png"
    ),
    "openai-api": LogoSource(page="https://openai.com"),
    "anthropic-api": LogoSource(page="https://anthropic.com"),
    "lmstudio": LogoSource(page="https://lmstudio.ai"),
    "devin": LogoSource(page="https://devin.ai"),
    "z.ai": LogoSource(page="https://z.ai"),
    "minimax": LogoSource(page="https://www.minimax.io"),
}

# GET 응답의 Content-Type/확장자 → 서빙 MIME.
_MEDIA_TYPES = {
    "png": "image/png",
    "svg": "image/svg+xml",
    "ico": "image/x-icon",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
}

_TAG_RE = re.compile(r"<link\b[^>]*>", re.IGNORECASE)
_ATTR_RE = {
    name: re.compile(rf"\b{name}\s*=\s*[\"']([^\"']*)[\"']", re.IGNORECASE)
    for name in ("rel", "href", "sizes")
}


def icons_dir(settings: Any) -> Path:
    """아이콘 저장 루트 — artifact blob 루트의 형제 디렉터리.

    Docker에서는 /data/artifacts → /data/usage-icons (persistent volume).
    """
    return Path(settings.artifact_root).parent / "usage-icons"


def _manifest_path(directory: Path) -> Path:
    return directory / ".downloaded.json"


def _load_manifest(directory: Path) -> dict[str, Any]:
    try:
        data = json.loads(_manifest_path(directory).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_manifest(directory: Path, manifest: dict[str, Any]) -> None:
    tmp = _manifest_path(directory).with_suffix(".tmp")
    tmp.write_text(json.dumps(manifest, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(_manifest_path(directory))


# 페이지 <link rel=icon>이 가리킬 수 있는 추가 호스트 — 실측상 유일한 크로스 도메인
# 아이콘 CDN. 이들 외의 외부 호스트는 same-host 원칙에 걸려 아이콘 후보에서 제외된다
# (favicon.ico same-host 폴백이 남아 graceful degrade). 공격자가 페이지 HTML을
# 장악해도 임의 호스트로의 요청·DNS rebinding을 유도할 수 없다.
_EXTRA_ICON_HOSTS = ("gstatic.com", "googleapis.com", "chatglm.cn", "duckduckgo.com")


def _host_allowed(page_host: str, url_host: str) -> bool:
    """icon 링크 호스트 허용 — 페이지 호스트/서브도메인 또는 알려진 아이콘 CDN."""
    if url_host == page_host or url_host.endswith("." + page_host):
        return True
    return any(
        url_host == d or url_host.endswith("." + d) for d in _EXTRA_ICON_HOSTS
    )


def _ip_global(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """공인 여부 — IPv4-mapped/NAT64에 내장된 사설 IPv4까지 검사."""
    mapped = ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) else None
    if mapped is not None:
        return mapped.is_global
    if isinstance(ip, ipaddress.IPv6Address) and ip in ipaddress.IPv6Network("64:ff9b::/96"):
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF).is_global
    return ip.is_global


def _public_url(url: str) -> bool:
    """http(s) + 공인 IP로만 해석되는 호스트만 허용 — SSRF 차단.

    페이지의 <link rel=icon>은 외부 HTML에서 오므로 임의 호스트를 가리킬 수
    있다. IP 리터럴과 DNS 해석 결과가 모두 공인일 때만 통과시킨다.
    """
    try:
        p = urllib.parse.urlparse(url)
    except ValueError:
        return False
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    host = p.hostname
    try:
        return _ip_global(ipaddress.ip_address(host))
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    addrs = {i[4][0] for i in infos}
    if not addrs:
        return False
    for addr in addrs:
        try:
            if not _ip_global(ipaddress.ip_address(str(addr).split("%", 1)[0])):
                return False
        except ValueError:
            return False
    return True


class _PublicRedirect(urllib.request.HTTPRedirectHandler):
    """리다이렉트 매 홉을 _public_url로 검증 — file:// 등 스킴 전환 차단."""

    def redirect_request(
        self, req: urllib.request.Request, fp: Any, code: int, msg: str,
        headers: Any, newurl: str,
    ) -> urllib.request.Request | None:
        if not _public_url(newurl):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_PublicRedirect)


def _get(url: str) -> tuple[int, bytes, str]:
    """GET 1회 — 공인 URL만, 리다이렉트 홉마다 재검증. (status, body, content_type)."""
    if not _public_url(url):
        return 0, b"", ""
    req = urllib.request.Request(url, headers={"User-Agent": _UA})  # noqa: S310
    try:
        with _OPENER.open(req, timeout=_FETCH_TIMEOUT) as resp:  # noqa: S310
            return resp.status, resp.read(_MAX_BYTES + 1), resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        return e.code, b"", ""
    except (urllib.error.URLError, OSError, ValueError):
        return 0, b"", ""


def _attr(tag: str, name: str) -> str | None:
    m = _ATTR_RE[name].search(tag)
    return m.group(1) if m else None


def icon_links(html: str, base: str) -> list[str]:
    """페이지 HTML의 <link rel=icon> 후보 — PNG·apple-touch 우선, 크기 큰 순."""
    found: list[tuple[int, str]] = []
    for m in _TAG_RE.finditer(html):
        tag = m.group(0)
        rel = (_attr(tag, "rel") or "").lower()
        if "icon" not in rel:
            continue
        href = _attr(tag, "href")
        if not href:
            continue
        url = urllib.parse.urljoin(base, href)
        # 크로스 호스트 아이콘은 허용목록 CDN만 — 임의 호스트로의 요청 차단.
        page_host = urllib.parse.urlparse(base).hostname or ""
        link_host = urllib.parse.urlparse(url).hostname or ""
        if link_host != page_host and not _host_allowed(page_host, link_host):
            continue
        ext = urllib.parse.urlparse(url).path.rsplit(".", 1)[-1].lower() if "." in url else ""
        try:
            size = int((_attr(tag, "sizes") or "0x0").split("x")[0])
        except ValueError:
            size = 0
        score = (10_000 if ext == "png" else 0) + (1_000 if "apple-touch" in rel else 0) + size
        found.append((score, url))
    return [u for _, u in sorted(found, key=lambda t: -t[0])]


def _png_size(data: bytes) -> tuple[int, int] | None:
    if len(data) > 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        return struct.unpack(">II", data[16:24])
    return None


def _gif_size(data: bytes) -> tuple[int, int] | None:
    if len(data) > 10 and data[:6] in (b"GIF87a", b"GIF89a"):
        return struct.unpack("<HH", data[6:10])
    return None


def _bmp_size(data: bytes) -> tuple[int, int] | None:
    if len(data) > 26 and data[:2] == b"BM":
        w, h = struct.unpack("<ii", data[18:26])
        return abs(w), abs(h)
    return None


def _ico_sizes(data: bytes) -> list[tuple[int, int]]:
    """ICO 디렉터리의 이미지별 (w,h) — 0은 256px."""
    if len(data) < 6 or data[:4] != b"\x00\x00\x01\x00":
        return []
    count = struct.unpack("<H", data[4:6])[0]
    out = []
    for i in range(count):
        off = 6 + i * 16
        if off + 8 > len(data):
            break
        w, h = data[off] or 256, data[off + 1] or 256
        out.append((w, h))
    return out


def _webp_size(data: bytes) -> tuple[int, int] | None:
    if len(data) < 30 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    fourcc = data[12:16]
    if fourcc == b"VP8X" and len(data) >= 30:
        return 1 + int.from_bytes(data[24:27], "little"), 1 + int.from_bytes(data[27:30], "little")
    if fourcc == b"VP8 " and data[23:26] == b"\x9d\x01\x2a" and len(data) >= 30:
        w = struct.unpack("<H", data[26:28])[0] & 0x3FFF
        h = struct.unpack("<H", data[28:30])[0] & 0x3FFF
        return w, h
    if fourcc == b"VP8L" and data[20] == 0x2F and len(data) >= 25:
        b = data[21:25]
        w = 1 + (((b[1] & 0x3F) << 8) | b[0])
        h = 1 + (((b[3] & 0xF) << 10) | (b[2] << 2) | ((b[1] & 0xC0) >> 6))
        return w, h
    return None


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    """JPEG SOF 마커에서 (w,h) — 실패 시 None."""
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            h, w = struct.unpack(">HH", data[i + 5 : i + 9])
            return w, h
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        seg = struct.unpack(">H", data[i + 2 : i + 4])[0]
        i += 2 + max(seg, 2)
    return None


def image_kind(data: bytes) -> tuple[str, str] | None:
    """매직 바이트 → (ext, content_type). SVG는 텍스트 판별."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png", _MEDIA_TYPES["png"]
    if data[:3] == b"\xff\xd8\xff":
        return "jpg", _MEDIA_TYPES["jpg"]
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif", _MEDIA_TYPES["gif"]
    if len(data) > 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", _MEDIA_TYPES["webp"]
    if data[:4] == b"\x00\x00\x01\x00":
        return "ico", _MEDIA_TYPES["ico"]
    if data[:2] == b"BM":
        return "bmp", "image/bmp"
    head = data[:512].lstrip().lower()
    if (head.startswith(b"<svg") or head.startswith(b"<?xml")) and b"<svg" in head:
        return "svg", _MEDIA_TYPES["svg"]
    return None


def _raster_size(data: bytes, ext: str) -> tuple[int, int] | None:
    if ext == "png":
        return _png_size(data)
    if ext == "gif":
        return _gif_size(data)
    if ext == "bmp":
        return _bmp_size(data)
    if ext == "webp":
        return _webp_size(data)
    if ext == "jpg":
        return _jpeg_size(data)
    if ext == "ico":
        sizes = _ico_sizes(data)
        # 빈 디렉터리는 (0,0) — None은 svg 전용 "크기 무제한" 의미라 구분한다.
        return max(sizes) if sizes else (0, 0)
    return None  # svg — 벡터는 크기 제한 없음


def _acceptable(data: bytes, ext: str) -> bool:
    kind = image_kind(data)
    if kind is None or kind[0] != ext:
        return False
    size = _raster_size(data, ext)
    return size is None or max(size) >= _MIN_DIM or ext == "svg"


def _fetch_image(url: str) -> tuple[bytes, str] | None:
    status, body, _ctype = _get(url)
    if status != 200 or not body or len(body) > _MAX_BYTES:
        return None
    kind = image_kind(body)
    if kind is None:
        return None
    ext, _mt = kind
    if not _acceptable(body, ext):
        return None
    return body, ext


def _candidates(src: LogoSource) -> list[str]:
    out: list[str] = []
    if src.direct:
        out.append(src.direct)
    if src.page:
        status, body, _ = _get(src.page)
        if status == 200:
            try:
                html = body.decode("utf-8", errors="replace")
            except Exception:
                html = ""
            out += icon_links(html, src.page)
            out.append(src.page.rstrip("/") + "/apple-touch-icon.png")
        out.append(src.page.rstrip("/") + "/favicon.ico")
    return out


def _icon_file(directory: Path, provider_id: str) -> Path | None:
    """매니페스트 기준 아이콘 경로 — `<id>.<ext>`."""
    entry = _load_manifest(directory).get(provider_id)
    if not isinstance(entry, dict):
        return None
    ext = str(entry.get("ext") or "")
    if ext not in _MEDIA_TYPES:
        return None
    path = directory / f"{provider_id}.{ext}"
    return path if path.is_file() else None


def available_icons(directory: Path) -> list[str]:
    """서빙 가능한 아이콘 id 목록(정렬)."""
    manifest = _load_manifest(directory)
    return sorted(
        pid for pid in manifest if _icon_file(directory, str(pid)) is not None
    )


def icon_file(directory: Path, provider_id: str) -> Path | None:
    return _icon_file(directory, provider_id)


def media_type_for(path: Path) -> str:
    return _MEDIA_TYPES.get(path.suffix.lstrip("."), "application/octet-stream")


def _stamp_path(directory: Path) -> Path:
    return directory / ".last-attempt"


def _throttled(directory: Path) -> bool:
    try:
        age = datetime.now(UTC).timestamp() - _stamp_path(directory).stat().st_mtime
    except OSError:
        return False
    return age < _REFRESH_INTERVAL_SECONDS


def refresh_logos(directory: Path, *, only: set[str] | None = None) -> list[str]:
    """누락·구버전 아이콘 다운로드 — 새로 받은 id 목록 반환.

    시간 스로틀(1h) — 폴링 루프에서 매 주기 호출돼도 네트워크는 드물게 탄다.
    """
    directory.mkdir(parents=True, exist_ok=True)
    if _throttled(directory):
        return []
    try:
        _stamp_path(directory).touch()
    except OSError:
        pass

    manifest = _load_manifest(directory)
    got: list[str] = []
    for pid, src in SOURCES.items():
        if only is not None and pid not in only:
            continue
        entry = manifest.get(pid)
        try:
            have = isinstance(entry, dict) and int(entry.get("v") or 0) >= src.version
        except (TypeError, ValueError):
            have = False
        if have and _icon_file(directory, pid) is not None:
            continue
        for url in _candidates(src):
            got_img = _fetch_image(url)
            if got_img is None:
                continue
            body, ext = got_img
            target = directory / f"{pid}.{ext}"
            # mkstemp 고유 tmp에 쓰고 rename — 동시 호출·쓰기 실패 시 기존
            # 아이콘·manifest가 그대로 남는다.
            fd, tmpname = tempfile.mkstemp(dir=directory, prefix=f"{pid}.", suffix=".tmp")
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(body)
                Path(tmpname).replace(target)
            except OSError:
                try:
                    os.unlink(tmpname)
                except OSError:
                    pass
                break
            manifest[pid] = {"v": src.version, "ext": ext}
            try:
                _save_manifest(directory, manifest)
            except OSError:
                # manifest 저장 실패 — 구 확장자 파일을 지우지 않아 이전 아이콘 유지.
                got.append(pid)
                break
            # 이전 확장자 파일 정리(png→svg 교체 등) — manifest 반영 성공 후에만.
            for old in directory.glob(f"{pid}.*"):
                if old != target and old.suffix in _MEDIA_TYPES:
                    try:
                        old.unlink()
                    except OSError:
                        pass
            got.append(pid)
            break
    return sorted(got)
