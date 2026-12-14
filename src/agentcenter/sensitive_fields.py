"""민감 필드 처리 — config/기타 dict의 비밀값 암호화·복호화.

jobMate의 connector config 암호화 부분의 connector config 암호화 부분을
범용으로 이식. API 응답/audit에 원문을 남기지 않기 위한 필드 단위
보호 로직을 한 곳에 모은다.
"""

from __future__ import annotations

import re
from typing import Any

# token/secret/password/api_key/credential/authorization을 포함하는
# 필드명을 비밀로 취급한다. grant 계열은 write_grant·grant_token 등
# grant '원문'만 마스킹한다 — grant_id·grant_state·grant_expires_at 같은
# 비밀이 아닌 연결·상태 필드는 FR-017(grant_id·수행 시각의 결과·감사
# 연결 요구) 때문에 마스킹하면 안 되므로 식별자 접미사를 제외한다.
_SECRET_FIELD_RE = re.compile(
    r"(?i)(token|secret|password|api[_-]?key|private[_-]?key|credential|authorization"
    r"|write[_-]?grant"
    r"|grant[_-]?(?:token|secret|key|value|jwt|bearer|code)"
    r"|(?<![a-z])grants?$)"
)


def config_has_secret(config: dict[str, Any]) -> bool:
    """config에 비밀로 취급할 비어있지 않은 문자열 필드가 있는지."""

    def walk(v: Any, key_hint: str = "") -> bool:
        if isinstance(v, dict):
            return any(walk(x, str(k)) for k, x in v.items())
        if isinstance(v, list):
            return any(walk(x, key_hint) for x in v)
        return isinstance(v, str) and bool(v) and bool(_SECRET_FIELD_RE.search(key_hint))

    return walk(config)


def encrypt_config_secrets(config: dict[str, Any]) -> dict[str, Any]:
    """비밀 필드(token/secret/password/api_key 등) 값만 Fernet 암호화한 config 사본."""
    from .security import encrypt_str

    def walk(v: Any, key_hint: str = "") -> Any:
        if isinstance(v, dict):
            return {k: walk(x, str(k)) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x, key_hint) for x in v]
        if (
            isinstance(v, str)
            and v
            and _SECRET_FIELD_RE.search(key_hint)
            and not v.startswith("enc:v1:")
        ):
            return encrypt_str(v)
        return v

    return walk(config)


def decrypt_config_secrets(config: dict[str, Any]) -> dict[str, Any]:
    """저장된 config의 enc:v1: 값을 복호화한 사본 — 사용 직전 호출."""
    from .security import decrypt_str

    def walk(v: Any) -> Any:
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x) for x in v]
        if isinstance(v, str) and v.startswith("enc:v1:"):
            return decrypt_str(v)
        return v

    return walk(config)
