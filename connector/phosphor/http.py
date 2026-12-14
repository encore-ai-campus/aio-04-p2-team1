"""JSON HTTP 헬퍼 — phosphor Providers.swift의 HTTP.json 포팅.

GET은 Accept: application/json + 15초 타임아웃. 401/403 → ProviderError
.expired, 그 외 비-2xx → ProviderError.http, 비JSON/비객체 → .parse.
POST는 OAuth 갱신(authrefresh)용으로 (status, body) 원시 쌍을 반환한다.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

from connector.collector_common import _NO_REDIRECT_OPENER, MAX_RESPONSE_BYTES
from connector.phosphor.models import ProviderError

HTTP_TIMEOUT = 15.0


def request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = HTTP_TIMEOUT,
) -> tuple[int, bytes]:
    """HTTP 1회 — (status, body). 네트워크 오류는 URLError 등으로 전파."""
    hdrs = {"Accept": "application/json", "User-Agent": "phosphor-hud/0.2"}
    if headers:
        hdrs.update(headers)
    # noqa: S310 — 호출자가 지정한 프로바이더 엔드포인트(고정 URL).
    req = urllib.request.Request(url, data=body, method=method, headers=hdrs)  # noqa: S310
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=timeout) as resp:  # noqa: S310
            return resp.status, resp.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as e:
        raw = b""
        try:
            raw = e.read(MAX_RESPONSE_BYTES + 1) if e.fp else b""
        except Exception:
            raw = b""
        return e.code, raw


def json_get(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = HTTP_TIMEOUT,
) -> dict[str, Any]:
    """Swift HTTP.json(GET) — dict 본문만 반환, 오류는 ProviderError로."""
    status, raw = request("GET", url, headers=headers, timeout=timeout)
    if status in (401, 403):
        raise ProviderError.expired("login expired")
    if not 200 <= status < 300:
        raise ProviderError.http(status)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ProviderError.parse("response too large")
    try:
        obj = json.loads(raw.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ProviderError.parse("not an object") from None
    if not isinstance(obj, dict):
        raise ProviderError.parse("not an object")
    return obj
