"""macOS Keychain + 환경변수 API 키 조회 — phosphor Registry.swift의 APIKeys 포팅.

`security find-generic-password`만 사용한다 — `security dump-keychain` 같은
전체 스캔은 절대 하지 않는다(프롬프트 유발·과다 접근). 비-macOS에서는
모든 조회가 None을 반환한다 — env 폴백만 동작한다.
"""

from __future__ import annotations

import os
import platform

from connector.phosphor import shell
from connector.phosphor.catalog import ProviderSpec

_IS_MACOS = platform.system() == "Darwin"
_SECURITY = "/usr/bin/security"


def find_generic_password(
    service: str, *, account: str | None = None, timeout: float = 5.0
) -> str | None:
    """`security find-generic-password -s <service> [-a <account>] -w` → 비밀번호.

    -w 없이 호출하면 속성만 출력해 존재 확인에 쓸 수 있다 — 이 함수는
    항상 -w를 붙여 실제 값을 반환한다(호출부 책임)."""
    if not _IS_MACOS:
        return None
    args = ["find-generic-password", "-s", service]
    if account:
        args += ["-a", account]
    args.append("-w")
    try:
        out = shell.run(_SECURITY, args, timeout=timeout)
    except Exception:
        return None
    return out or None


def exists(service: str) -> bool:
    """키체인 항목 존재 여부 — -w 없이 속성만 조회(비밀값을 읽지 않는다)."""
    if not _IS_MACOS:
        return False
    try:
        shell.run(_SECURITY, ["find-generic-password", "-s", service], timeout=5.0)
    except Exception:
        return False
    return True


def claude_credentials(service: str = "Claude Code-credentials") -> dict | None:
    """Claude Code 로그인 blob — Keychain 항목의 JSON 비밀번호."""
    raw = find_generic_password(service)
    if not raw:
        return None
    import json

    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def api_key(spec: ProviderSpec) -> str | None:
    """APIKeys.key 포팅 — env(apiKeyEnv) 우선, 없으면 `Phosphor: <id>` 키체인."""
    if spec.api_key_env:
        v = os.environ.get(spec.api_key_env, "").strip()
        if v:
            return v
    return find_generic_password(spec.keychain_service)


def api_key_exists(spec: ProviderSpec) -> bool:
    """APIKeys.exists 포팅 — env 또는 키체인 존재(env 값은 출력하지 않는다)."""
    if spec.api_key_env and os.environ.get(spec.api_key_env, "").strip():
        return True
    return exists(spec.keychain_service)


def how_to(spec: ProviderSpec) -> str:
    """APIKeys.howTo 포팅 — 안내 문구(키 값 자체는 절대 포함하지 않는다)."""
    env_part = f"${spec.api_key_env} or " if spec.api_key_env else ""
    return f'Set {env_part}Keychain item "{spec.keychain_service}"'
