"""OIDC SSO 로그인 — discovery/JWKS 캐시, PKCE, ID token 검증.

jobMate(services/oidc.py) 이식 — AGENTCENTER_OIDC_* env로 설정을 읽는다
(Google OAuth과 동일한 env 직접 읽기 컨벤션 — 테스트 monkeypatch 호환).
joserfc는 서명 검증 전용 저수준 JWT 라이브러리라 exp/nbf/iss/aud 클레임
검증은 여기서 명시적으로 수행한다.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
from joserfc import jwt as joserfc_jwt
from joserfc.jwk import KeySet

from .. import webutil

logger = logging.getLogger("agentcenter.oidc")

ENV_ISSUER = "AGENTCENTER_OIDC_ISSUER"
ENV_CLIENT_ID = "AGENTCENTER_OIDC_CLIENT_ID"
ENV_CLIENT_SECRET = "AGENTCENTER_OIDC_CLIENT_SECRET"  # noqa: S105 — env 변수 "이름" 상수
ENV_REDIRECT_URI = "AGENTCENTER_OIDC_REDIRECT_URI"

CALLBACK_PATH = "/api/v1/auth/oidc/callback"
# PKCE verifier 보관 쿠키 — state는 OAUTH_STATE_COOKIE(security.py)를 재사용한다.
PKCE_COOKIE = "agentcenter_oidc_pkce"

# asymmetric 서명 알고리즘만 허용 — alg=none/HS* 대칭 혼동 공격 차단.
_ALGORITHMS = frozenset(
    {
        "RS256",
        "RS384",
        "RS512",
        "ES256",
        "ES384",
        "ES512",
        "PS256",
        "PS384",
        "PS512",
        "EdDSA",
    }
)

# 시계 오차/네트워크 지연 여유 — exp는 미래여야 하고 nbf/iat는 미래가 아니어야 한다.
_CLAIM_LEEWAY_SEC = 60
_DISCOVERY_TTL_SEC = 3600.0
_JWKS_TTL_SEC = 3600.0
_HTTP_TIMEOUT = 15.0
# discovery/JWKS/token 응답 본문 상한 — IdP가 비정상적으로 큰 문서를
# 반환해 메모리를 압박하는 것을 막는다(정상 OIDC 문서는 수십 KB 이하).
_MAX_BODY_BYTES = 1024 * 1024


class OidcError(Exception):
    """OIDC 플로우 실패 — discovery/토큰 교환/ID token 검증 공통."""


@dataclass(frozen=True)
class OidcConfig:
    issuer: str  # 정규화된 issuer(끝 '/' 제거)
    client_id: str
    client_secret: str
    redirect_uri: str  # 비어 있으면 요청 base_url에서 파생


def oidc_config() -> OidcConfig | None:
    """AGENTCENTER_OIDC_* env → 설정. issuer/client_id가 없으면 None(기능 비활성)."""
    issuer = os.environ.get(ENV_ISSUER, "").strip().rstrip("/")
    client_id = os.environ.get(ENV_CLIENT_ID, "").strip()
    if not issuer or not client_id:
        return None
    return OidcConfig(
        issuer=issuer,
        client_id=client_id,
        client_secret=os.environ.get(ENV_CLIENT_SECRET, "").strip(),
        redirect_uri=os.environ.get(ENV_REDIRECT_URI, "").strip(),
    )


def oidc_enabled() -> bool:
    return oidc_config() is not None


def redirect_uri(cfg: OidcConfig, base_url: str, public_base_url: str = "") -> str:
    """콜백 redirect_uri — env 우선, 없으면 base_url에서 파생.

    base_url은 요청 Host 헤더에서 오므로 Host 인젝션으로 IdP에 등록된
    것과 다른 redirect_uri가 만들어질 수 있다. public_base_url
    (AGENTCENTER_PUBLIC_BASE_URL 설정값)이 있으면 항상 그것을 우선한다 —
    login/callback 양쪽이 이 함수를 동일 인자로 호출해야 redirect_uri가
    정확히 일치한다(불일치 시 IdP가 redirect_uri mismatch로 거부)."""
    base = (public_base_url or base_url).rstrip("/")
    return cfg.redirect_uri or (base + CALLBACK_PATH)


def new_pkce() -> tuple[str, str]:
    """PKCE (verifier, S256 challenge) 생성 — verifier는 콜백까지 쿠키로 보관."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


# ---- discovery / JWKS 캐시 ----
# issuer·jwks_uri별로 캐시 — IdP 장애 시 매 로그인마다 외부 호출하지 않도록.
# 프로세스 내 스레드 안전을 위해 Lock으로 감싼다.
_cache_lock = threading.Lock()
_discovery_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_jwks_cache: dict[str, tuple[float, KeySet]] = {}


def clear_cache() -> None:
    """테스트/운영 리로드용 캐시 초기화."""
    with _cache_lock:
        _discovery_cache.clear()
        _jwks_cache.clear()


def _check_endpoint_url(url: str, *, what: str) -> str:
    """OIDC 엔드포인트 SSRF 가드 — discovery/JWKS/토큰 URL은 https +
    공인 호스트만 허용한다.

    discovery 문서는 IdP가 제공하므로 악성/탈취된 IdP가 jwks_uri·
    token_endpoint를 loopback·링크로컬·사설 IP로 돌려 서버가 내부
    서비스에 GET/POST하는 SSRF가 가능하다. webutil.is_safe_fetch_url의
    공인 IP 정책(DNS 해석 결과 전부 공인, 차단 호스트/접미사)을 그대로
    재사용하되 scheme은 https로 고정한다. 포트는 webutil 정책상
    80/443만 허용 — 비표준 포트의 사내 IdP는 env issuer 단계에서
    이미 운영자 신뢰 경계 밖이므로 허용하지 않는다."""
    raw = (url or "").strip()
    try:
        scheme = urlparse(raw).scheme.lower()
    except ValueError:
        scheme = ""
    if scheme != "https":
        raise OidcError(f"oidc {what}: https scheme required")
    if not webutil.is_safe_fetch_url(raw):
        raise OidcError(f"oidc {what}: host not allowed")
    return raw


def _pinned_client(checked: str) -> httpx.Client:
    """검증된 엔드포인트용 httpx.Client — transport는 반드시 DNS-pinned.

    pinned_transport_for가 None을 반환하는 경우(DNS 재해석 실패·검증
    레이스)는 일반 transport로 폴백하면 안 된다 — httpx 기본 transport가
    DNS를 다시 해석해 앞선 is_safe_fetch_url 검증을 우회하는 SSRF
    리바인딩이 가능하다. OIDC 엔드포인트는 항상 pinned여야 하므로
    fail-closed로 OidcError를 던진다."""
    transport = webutil.pinned_transport_for(checked)
    if transport is None:
        raise OidcError("oidc endpoint: pinned transport unavailable")
    return httpx.Client(
        transport=transport,
        timeout=_HTTP_TIMEOUT,
        follow_redirects=False,
    )


def _read_body_capped(resp: httpx.Response) -> bytes:
    """스트리밍 본문을 _MAX_BODY_BYTES까지 읽는다 — 초과 시 즉시 거부.

    resp.json()/content는 무제한 버퍼링이므로 상한을 두려면 iter_bytes로
    직접 읽어야 한다."""
    chunks: list[bytes] = []
    total = 0
    for chunk in resp.iter_bytes(65536):
        total += len(chunk)
        if total > _MAX_BODY_BYTES:
            raise OidcError("oidc response too large")
        chunks.append(chunk)
    return b"".join(chunks)


def _fetch_json(url: str) -> Any:
    """검증된 OIDC 엔드포인트 GET → JSON. 리다이렉트 미추종,
    DNS-pinned transport로 검증-접속 사이 DNS 리바인딩을 차단한다.
    HTTP 200만 허용하고 본문은 _MAX_BODY_BYTES로 제한한다."""
    checked = _check_endpoint_url(url, what="endpoint")
    try:
        with _pinned_client(checked) as client:
            with client.stream("GET", checked) as resp:
                # raise_for_status는 3xx를 통과시킬 수 있으므로 명시 검사.
                if resp.status_code != 200:
                    raise OidcError(f"oidc fetch failed: http_{resp.status_code}")
                body = _read_body_capped(resp)
        return json.loads(body.decode("utf-8", errors="replace"))
    except OidcError:
        raise
    except Exception as e:
        raise OidcError(f"oidc fetch failed: {str(e)[:200]}") from e


def _post_form(url: str, data: dict[str, str]) -> dict[str, Any]:
    """검증된 OIDC 엔드포인트 POST(form) → JSON dict.
    HTTP 200만 허용하고 본문은 _MAX_BODY_BYTES로 제한한다."""
    checked = _check_endpoint_url(url, what="token_endpoint")
    try:
        with _pinned_client(checked) as client:
            with client.stream("POST", checked, data=data) as resp:
                if resp.status_code != 200:
                    raise OidcError(f"oidc token exchange failed: http_{resp.status_code}")
                body_bytes = _read_body_capped(resp)
        body = json.loads(body_bytes.decode("utf-8", errors="replace"))
    except OidcError:
        raise
    except Exception as e:
        raise OidcError(f"oidc token exchange failed: {str(e)[:200]}") from e
    if not isinstance(body, dict):
        raise OidcError("oidc token response invalid")
    return body


def _discovery_url(issuer: str) -> str:
    return issuer + "/.well-known/openid-configuration"


def discover(cfg: OidcConfig) -> dict[str, Any]:
    """{issuer}/.well-known/openid-configuration 조회(캐시).

    discovery 문서의 issuer가 설정 issuer와 다르면 mix-up 공격 가능성이
    있으므로 거부한다(끝 '/' 차이는 정규화해 비교)."""
    now = time.monotonic()
    with _cache_lock:
        hit = _discovery_cache.get(cfg.issuer)
        if hit is not None and now - hit[0] < _DISCOVERY_TTL_SEC:
            return hit[1]
    doc = _fetch_json(_discovery_url(cfg.issuer))
    if not isinstance(doc, dict):
        raise OidcError("oidc discovery: invalid document")
    disco_issuer = str(doc.get("issuer") or "").strip().rstrip("/")
    if disco_issuer != cfg.issuer:
        raise OidcError("oidc discovery: issuer mismatch")
    for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        if not doc.get(key):
            raise OidcError(f"oidc discovery: missing {key}")
    # discovery가 제공하는 모든 엔드포인트를 서버가 fetch하기 전에 검증 —
    # 악성 IdP가 사설/루프백 URL을 심는 SSRF를 차단한다(jwks/token은
    # _fetch_json/_post_form에서도 재검증 — 캐시 우회 경로 대비).
    # end_session_endpoint는 미사용이지만 제공 시 동일 정책을 적용한다.
    for key in (
        "authorization_endpoint",
        "token_endpoint",
        "jwks_uri",
        "end_session_endpoint",
    ):
        val = doc.get(key)
        if val:
            _check_endpoint_url(str(val), what=key)
    with _cache_lock:
        _discovery_cache[cfg.issuer] = (now, doc)
    return doc


def jwks(cfg: OidcConfig, disco: dict[str, Any]) -> KeySet:
    """jwks_uri의 키 세트 조회(캐시) — kid 기반 키 선택은 joserfc가 수행."""
    uri = str(disco["jwks_uri"])
    now = time.monotonic()
    with _cache_lock:
        hit = _jwks_cache.get(uri)
        if hit is not None and now - hit[0] < _JWKS_TTL_SEC:
            return hit[1]
    doc = _fetch_json(uri)
    try:
        key_set = KeySet.import_key_set(doc)
    except Exception as e:
        raise OidcError(f"oidc jwks: invalid key set ({e})") from e
    with _cache_lock:
        _jwks_cache[uri] = (now, key_set)
    return key_set


def build_authorization_url(
    cfg: OidcConfig, disco: dict[str, Any], redirect: str, state: str, challenge: str
) -> str:
    """인증 요청 URL — scope는 openid email profile 고정(OIDC 표준 클레임)."""
    return (
        str(disco["authorization_endpoint"])
        + "?"
        + urlencode(
            {
                "response_type": "code",
                "client_id": cfg.client_id,
                "redirect_uri": redirect,
                "scope": "openid email profile",
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
    )


def exchange_code(
    cfg: OidcConfig,
    disco: dict[str, Any],
    redirect: str,
    code: str,
    code_verifier: str,
) -> str:
    """authorization code → token 엔드포인트 교환. 반환: id_token 원문."""
    body = _post_form(
        str(disco["token_endpoint"]),
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect,
            "client_id": cfg.client_id,
            "client_secret": cfg.client_secret,
            "code_verifier": code_verifier,
        },
    )
    id_token = str(body.get("id_token") or "")
    if not id_token:
        raise OidcError("oidc token response missing id_token")
    return id_token


def validate_id_token(cfg: OidcConfig, id_token: str, key_set: KeySet) -> dict[str, Any]:
    """ID token 서명·클레임 검증. 반환: claims dict.

    joserfc jwt.decode는 서명만 검증하므로 iss/aud/exp/nbf는 여기서 확인한다."""
    try:
        token = joserfc_jwt.decode(id_token, key_set, algorithms=_ALGORITHMS)
    except Exception as e:
        raise OidcError(f"oidc id_token invalid: {str(e)[:200]}") from e
    claims = dict(token.claims)
    now = time.time()

    iss = str(claims.get("iss") or "").strip().rstrip("/")
    if iss != cfg.issuer:
        raise OidcError("oidc id_token issuer mismatch")

    aud_raw = claims.get("aud")
    aud_list = aud_raw if isinstance(aud_raw, list) else [aud_raw]
    if cfg.client_id not in [str(a) for a in aud_list]:
        raise OidcError("oidc id_token audience mismatch")
    # 복수 audience면 azp가 client_id와 일치해야 한다(OIDC Core 3.1.3.7).
    if len(aud_list) > 1 and str(claims.get("azp") or "") != cfg.client_id:
        raise OidcError("oidc id_token azp mismatch")

    exp = claims.get("exp")
    try:
        exp_ts = float(exp)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise OidcError("oidc id_token missing exp") from None
    if exp_ts <= now - _CLAIM_LEEWAY_SEC:
        raise OidcError("oidc id_token expired")

    for claim in ("nbf", "iat"):
        raw = claims.get(claim)
        if raw is None:
            continue
        try:
            ts = float(raw)
        except (TypeError, ValueError):
            raise OidcError(f"oidc id_token invalid {claim}") from None
        if ts > now + _CLAIM_LEEWAY_SEC:
            raise OidcError(f"oidc id_token {claim} in future")

    if not str(claims.get("sub") or "").strip():
        raise OidcError("oidc id_token missing sub")
    return claims
