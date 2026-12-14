"""보안 유틸 — API 키/커넥터 credential 인증 헬퍼 + Fernet 기반 저장 데이터 암호화.

jobMate(security.py)에서 foundation에 필요한 부분만 이식.
비밀번호/TOTP/MFA/pwned는 OIDC 전용 인증 모델이라 제외한다.

암호화 키 우선순위:
1. AGENTCENTER_ENCRYPTION_KEYS (쉼표 구분 다중 키 — 첫 키=암호화용, 나머지=복호화 전용)
2. AGENTCENTER_ENCRYPTION_KEY (단일 키 — 다중 키 미설정 시와 동일하게 동작)
3. AGENTCENTER_API_KEY / CRON_SECRET / AGENTCENTER_CRON_SECRET (파생 재료)
다중 키는 MultiFernet으로 묶인다 — 암호화는 항상 첫 키로 하고 복호화는
등록된 모든 키를 순서대로 시도하므로, 키 교체 시 구 키를 목록에 남겨두면
기존 암호문을 재암호화 없이 계속 읽을 수 있다(키 순환 경로).
키 자료가 없으면 암호화 없이 평문 저장(접두사 없음) — 로컬 개발 호환.
암호화된 값은 "enc:v1:" 접두사로 표시해 복호화 여부를 구분한다.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import logging
import os
from typing import Any

logger = logging.getLogger("agentcenter.security")

PREFIX = "enc:v1:"
ENCRYPTION_KEY_ENV = "AGENTCENTER_ENCRYPTION_KEY"
ENCRYPTION_KEYS_ENV = "AGENTCENTER_ENCRYPTION_KEYS"  # 쉼표 구분 다중 키(키 교체용)
API_KEY_ENV = "AGENTCENTER_API_KEY"
_CRON_SECRET_ENVS = ("CRON_SECRET", "AGENTCENTER_CRON_SECRET")

# 인증 비활성 "로컬 개발 모드"의 범위 — 요청 출처가 loopback일 때만 연다.
# 무키 상태로 외부에 노출된 배포에서 admin API까지 열리는 것을 막는다.
# "testclient"/"testserver"는 Starlette TestClient의 기본 client host / Host 헤더다.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient", "testserver"})


def is_loopback_host(host: str | None) -> bool:
    h = (host or "").strip().lower().rstrip(".")
    if h in _LOOPBACK_HOSTS:
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    # IPv4-mapped IPv6(::ffff:127.0.0.1) — uvicorn이 :: 듀얼스택으로 바인드할 때
    # client.host가 이 형태로 올 수 있다.
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def is_loopback_request(request: Any) -> bool:
    # 같은 호스트의 리버스 프록시(Nginx/Caddy/cloudflared 등) 뒤에 있으면
    # 모든 외부 클라이언트가 127.0.0.1로 보인다 — 프록시가 붙이는
    # X-Forwarded-For/Forwarded가 있으면 loopback으로 신뢰하지 않는다
    # (직접 연결한 공격자가 헤더를 넣어도 비-loopback 판정 → fail-closed).
    # X-Real-IP(Nginx 기본)·CF-Connecting-IP·True-Client-IP만 붙이는
    # 리버스 프록시 뒤에서도 client.host가 127.0.0.1로 보이므로 함께 검사한다.
    headers = getattr(request, "headers", None)
    if headers is not None and any(
        # 헤더 "존재"로 판정 — 값이 비어 있어도 프록시가 붙인 흔적으로 본다
        # (fail-closed 방향: 직접 연결한 공격자가 헤더를 넣어도 비-loopback).
        h in headers
        for h in (
            "x-forwarded-for",
            "forwarded",
            "x-real-ip",
            "cf-connecting-ip",
            "true-client-ip",
            "via",
            "x-original-forwarded-for",
            "fastly-client-ip",
            "x-cluster-client-ip",
            "x-forwarded-host",
        )
    ):
        return False
    client = getattr(request, "client", None)
    return is_loopback_host(getattr(client, "host", None))


def _key_material() -> str:
    return (
        os.environ.get(ENCRYPTION_KEY_ENV, "")
        or os.environ.get(API_KEY_ENV, "")
        or os.environ.get(_CRON_SECRET_ENVS[0], "")
        or os.environ.get(_CRON_SECRET_ENVS[1], "")
    )


def _key_materials() -> list[str]:
    """암호화 키 자료 목록 — 첫 항목이 암호화(현재) 키, 나머지는 복호화 전용.

    AGENTCENTER_ENCRYPTION_KEYS(쉼표 구분)가 설정되면 그 목록을 쓰고, 아니면
    기존 단일 키 체인(ENCRYPTION_KEY → API_KEY → CRON_SECRET)에서
    최대 1개를 얻는다. 각 항목은 Fernet 키 또는 임의 문자열(SHA256 파생).
    """
    raw = os.environ.get(ENCRYPTION_KEYS_ENV, "")
    keys = [k.strip() for k in raw.split(",") if k.strip()]
    if keys:
        return keys
    single = _key_material()
    return [single] if single else []


def _fernet() -> Any | None:
    """설정된 키로 Fernet 생성. 유효한 Fernet 키면 그대로, 아니면 SHA256 파생.

    다중 키(AGENTCENTER_ENCRYPTION_KEYS)는 MultiFernet으로 묶어 암호화는 첫 키로,
    복호화는 등록된 모든 키를 시도한다 — 키 교체 시 구 키를 끝에 남겨두면
    기존 암호문을 그대로 읽을 수 있다. 단일 키는 기존과 동일한 Fernet.
    """
    materials = _key_materials()
    if not materials:
        return None
    from cryptography.fernet import Fernet, MultiFernet

    ferns = []
    for material in materials:
        try:
            ferns.append(Fernet(material.encode()))
        except Exception:
            derived = base64.urlsafe_b64encode(hashlib.sha256(material.encode()).digest())
            ferns.append(Fernet(derived))
    if len(ferns) == 1:
        return ferns[0]
    return MultiFernet(ferns)


def production_mode() -> bool:
    """AGENTCENTER_MODE=release — 프로덕션 fail-fast 판정.

    Settings.mode는 AGENTCENTER_MODE env로 설정된다. config.py를 import하지 않고
    env를 직접 읽어 순환 import를 피한다.
    """
    return os.environ.get("AGENTCENTER_MODE", "") == "release"


def enforce_production_secrets() -> None:
    """프로덕션 모드에서 암호화 키 부재 시 RuntimeError — 기동 시점 검증용.

    키 없이 encrypt_str이 평문을 저장하면 connector credential·시크릿이 DB에
    그대로 남는다. 로컬 debug 모드는 기존 동작(평문 허용)을 유지한다.
    """
    if not production_mode():
        return
    if not _key_materials():
        raise RuntimeError(
            "AGENTCENTER_ENCRYPTION_KEYS/AGENTCENTER_ENCRYPTION_KEY"
            "(또는 AGENTCENTER_API_KEY/CRON_SECRET)가 설정되지 않았습니다. "
            "프로덕션 모드에서는 저장 데이터 암호화 키가 필수이며, "
            "키 없이 기동하면 민감값이 평문으로 DB에 저장됩니다."
        )


def encrypt_str(value: str) -> str:
    """평문 → "enc:v1:" + Fernet 토큰. 키 없으면 평문 그대로.

    프로덕션 모드에서 키가 없으면 평문 저장 대신 raise — 기동 검증
    (enforce_production_secrets)을 우회한 경로에서도 시크릿 평문 저장을
    막는 방어선이다.
    """
    if not value:
        return value
    f = _fernet()
    if f is None:
        if production_mode():
            raise RuntimeError(
                "암호화 키가 설정되지 않은 상태에서 encrypt_str이 호출되었습니다. "
                "AGENTCENTER_ENCRYPTION_KEY를 설정하세요."
            )
        return value
    return PREFIX + f.encrypt(value.encode()).decode()


def decrypt_str(value: str) -> str:
    """ "enc:v1:" 접두사 값만 복호화. 평문/키 없음/복호화 실패 시 원문 반환."""
    if not value or not value.startswith(PREFIX):
        return value
    f = _fernet()
    if f is None:
        logger.warning("encrypted value found but no key material configured")
        return value
    try:
        from cryptography.fernet import InvalidToken

        return f.decrypt(value[len(PREFIX) :].encode()).decode()
    except InvalidToken:
        logger.warning("failed to decrypt value (wrong key?)")
        return value
    except Exception as e:
        logger.warning("decrypt error: %s", e)
        return value


def api_key() -> str:
    """설정된 API 키. 비어 있으면 머신 인증 비활성(로컬 개발)."""
    return os.environ.get(API_KEY_ENV, "")


def authorized(request: Any) -> bool:
    """Authorization: Bearer <key>, X-API-Key 헤더 검증.

    커넥터 Bearer credential은 connectors 테이블의 해시로 검증하므로
    여기서는 env 머신 키(관리/로컬 개발 보조)만 다룬다 — 커넥터 자격증명
    판정은 appctx._connector_credential이 store 조회로 수행한다."""
    key = api_key()
    if not key:
        # 인증 비활성 모드 — loopback 요청만 허용한다. 무키 배포가 외부에
        # 노출되면 모든 API가 공개되던 문제를 막는다.
        # release 모드에서 API 키·허용 이메일 모두 없으면 무키 open 모드를
        # 아예 열지 않는다 — 같은 호스트 프록시가 forwarding 헤더 없이
        # client.host=127.0.0.1로 보이게 하는 배포에서 전체 머신 API가
        # 무방비로 노출되는 것을 막는다(fail-closed).
        if production_mode() and not allowed_emails():
            return False
        return not allowed_emails() and is_loopback_request(request)
    auth = request.headers.get("authorization", "")
    provided = request.headers.get("x-api-key", "")
    if auth.lower().startswith("bearer "):
        provided = auth[7:].strip() or provided
    if not provided:
        return False
    return hmac.compare_digest(provided.encode(), key.encode())


# ---------- 계정 인증 (OIDC 세션 쿠키) ----------

SESSION_COOKIE = "agentcenter_session"
OAUTH_STATE_COOKIE = "agentcenter_oauth_state"
SESSION_TTL_DAYS = 30


def new_session_token() -> str:
    """세션 토큰 — URL-safe 랜덤 256bit."""
    import secrets

    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """세션 토큰/자격증명의 저장용 SHA-256 — DB 유출 시 토큰 원문 복구 불가."""
    return hashlib.sha256(token.encode()).hexdigest()


def new_api_key() -> tuple[str, str, str]:
    """API 키 발급 — (원문, prefix, 해시) 반환.

    원문은 발급 응답에 1회만 포함하고 DB에는 SHA-256 해시와 앞 8자
    prefix만 저장한다. 커넥터 등록 credential도 동일 패턴을 쓴다."""
    import secrets

    raw = "ac_" + secrets.token_urlsafe(32)
    return raw, raw[:8], hash_token(raw)


def allowed_emails() -> set[str]:
    """AGENTCENTER_ALLOWED_EMAILS(쉼표 구분)가 설정되면 해당 이메일만 로그인 허용."""
    raw = os.environ.get("AGENTCENTER_ALLOWED_EMAILS", "")
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


def email_allowed(email: str) -> bool:
    allowed = allowed_emails()
    return not allowed or email.strip().lower() in allowed
