"""서버 측 비밀값 마스킹 — 대화 본문 저장 전 마지막 방어선 (1209-SV02 결정 4).

규칙은 수집기 `connector/collector_common.py`의 `_redact_secrets`와 같다.
서버 이미지는 `src`만 복사하므로 connector 패키지를 import할 수 없어
규칙을 이 모듈에 둔다. 두 구현이 어긋나지 않도록
`tests/unit/test_conversation_ingest.py`가 같은 입력에 같은 출력을 내는지 검사한다.

패턴 기반이라 문장으로 쓴 비밀번호 등은 잡지 못한다(문서화된 한계).
"""

from __future__ import annotations

import re

REDACTED = "***"

_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)
_AUTH_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\b")
_TOKEN_PREFIX_RE = re.compile(
    r"\b(?:sk|rk|pk)[-_][A-Za-z0-9][A-Za-z0-9_-]{7,}"
    r"|\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{15,}"
    r"|\bgithub_pat_[A-Za-z0-9_]{15,}"
    r"|\bglpat-[A-Za-z0-9_-]{15,}"
    r"|\bxox[baprs]-[A-Za-z0-9-]{8,}"
    r"|\bAKIA[0-9A-Z]{16}"
    r"|\bASIA[0-9A-Z]{16}"
    r"|\bAIza[0-9A-Za-z_-]{30,}"
    r"|\bya29\.[0-9A-Za-z_-]{20,}"
)
_URL_USERINFO_RE = re.compile(r"\b([a-zA-Z][a-zA-Z0-9+.-]*://)[^\s/?#@]+@")
_KV_RE = re.compile(
    r"\b([A-Za-z][A-Za-z0-9_.\-]{0,63})\"?(\s*[:=]\s*)"
    r"(\"(?:\\.|[^\"\\])*\"?|'(?:\\.|[^'\\])*'?|[^\s\"',;)\]}]+)"
)
_SECRET_NAME_RE = re.compile(
    r"(?i)(^|[_\-])(key|token|secret|password|passwd|credential|apikey|authkey)"
    r"(?![_\-]?(?:count|total|used|remaining|limit|budget|cost|price)s?\b)($|[_\-])"
)
_SECRET_NAME_CAMEL_RE = re.compile(r"[a-z](Key|Token|Secret|Password|Passwd|Credential)")


def _kv_repl(m: re.Match[str]) -> str:
    name = m.group(1)
    if _SECRET_NAME_RE.search(name) or _SECRET_NAME_CAMEL_RE.search(name):
        value = m.group(3)
        if value[:1] in ('"', "'"):
            quote = value[0]
            return f"{name}{m.group(2)}{quote}{REDACTED}{quote}"
        return f"{name}{m.group(2)}{REDACTED}"
    return m.group(0)


def redact_secrets(text: str) -> str:
    """텍스트에서 명백한 비밀값을 마스킹한다. 공백·줄바꿈은 보존한다."""
    if not text:
        return text
    out = _PEM_RE.sub(REDACTED, text)
    out = _AUTH_RE.sub(lambda m: f"{m.group(1)} {REDACTED}", out)
    out = _JWT_RE.sub(REDACTED, out)
    out = _TOKEN_PREFIX_RE.sub(REDACTED, out)
    out = _URL_USERINFO_RE.sub(lambda m: f"{m.group(1)}{REDACTED}@", out)
    return _KV_RE.sub(_kv_repl, out)
