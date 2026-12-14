"""`_FILE` 비밀 참조 로더 + 16 §4 설정 계약 이름 매핑 (FR-OPS-002, T009).

계약:
- `*_FILE` env는 "비밀 원문이 아니라 파일 경로"다. 로더는 파일을 읽어
  논리 이름( `_FILE` 제거)의 값으로 해석하고, 계약 이름 → 앱 env 이름
  별칭표(_ALIASES)에 따라 os.environ에 주입한다.
- 비밀 원문은 반환값 dict에만 존재한다 — 로그·예외 메시지에는 파일
  경로와 논리 이름만 남기고 내용은 절대 포함하지 않는다(17 §8).
- 파일 내용은 끝의 개행 1개만 제거한다 — 내부 공백·개행은 값의 일부다
  (DER 키·JSON 비밀 대비).
- 일반(비밀 아님) 계약 변수도 같은 별칭표로 매핑한다 — compose.yml이
  OIDC_ISSUER_URL·ANALYSIS_* 같은 계약 이름을 그대로 주입할 수 있게
  하기 위함이다. 이미 AGENTCENTER_* 이름으로 설정된 값은 덮어쓰지
  않는다(명시 설정 우선).
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from pathlib import Path

logger = logging.getLogger("agentcenter.ops.secrets")


class SecretFileError(Exception):
    """비밀 파일 읽기 실패 — 메시지에 파일 "내용"은 절대 포함하지 않는다."""


# 계약 논리 이름 → 주입할 앱 env 이름들 (16 §4 표).
# 파일 참조(`X_FILE`)와 일반 변수(`X`) 모두 이 표를 공유한다.
_ALIASES: dict[str, tuple[str, ...]] = {
    # 앱 DB DSN — database_dsn() 해석 체인(database_url → POSTGRES_URL →
    # POSTGRES_PRISMA_URL → db_path)에 DATABASE_URL을 추가로 연결한다.
    "DATABASE_URL": ("DATABASE_URL", "AGENTCENTER_DATABASE_URL", "POSTGRES_URL"),
    # migration 전용 DB 역할 — compose migration 서비스가 별도 파일을 주입.
    "DATABASE_URL_MIGRATE": ("DATABASE_URL_MIGRATE",),
    "OIDC_ISSUER_URL": ("AGENTCENTER_OIDC_ISSUER",),
    "OIDC_CLIENT_ID": ("AGENTCENTER_OIDC_CLIENT_ID", "OIDC_CLIENT_ID"),
    "OIDC_CLIENT_SECRET": ("AGENTCENTER_OIDC_CLIENT_SECRET",),
    "SESSION_SIGNING_KEY": ("AGENTCENTER_SESSION_SIGNING_KEY",),
    # 암호화 키 "저장소 참조" — 실제 키 값이 아니라 참조 식별자다(15 §3).
    "SECRET_KEY_REFERENCE": ("SECRET_KEY_REFERENCE", "AGENTCENTER_SECRET_KEY_REFERENCE"),
    # recovery_epoch — 숫자 epoch. 파일이 제어 저장소 역할을 한다(15 §7).
    "RECOVERY_EPOCH": ("AGENTCENTER_RECOVERY_EPOCH", "RECOVERY_EPOCH"),
    # 자산 fetch 허용 출처 — services/fetcher의 allowlist와 연결.
    "ALLOWED_SOURCE_HOSTS": ("AGENTCENTER_ASSET_ALLOWED_HOSTS", "ALLOWED_SOURCE_HOSTS"),
    "PUBLIC_BASE_URL": ("AGENTCENTER_PUBLIC_BASE_URL", "PUBLIC_BASE_URL"),
    # 분석 모델 자격 — llm 계층은 AGENTCENTER_LLM_API_KEY를 읽는다.
    "MODEL_API_KEY": ("AGENTCENTER_LLM_API_KEY", "AGENTCENTER_MODEL_API_KEY"),
    # 분석 한도 (16 §4) — 기존 analysis_* 설정 필드로 매핑.
    # ANALYSIS_MAX_BYTES는 문서 단위 바이트 상한(analysis_max_doc_bytes)에 대응.
    "ANALYSIS_MAX_BYTES": ("AGENTCENTER_ANALYSIS_MAX_DOC_BYTES", "ANALYSIS_MAX_BYTES"),
    "ANALYSIS_MAX_FILES": ("AGENTCENTER_ANALYSIS_MAX_FILES", "ANALYSIS_MAX_FILES"),
    "ANALYSIS_TIMEOUT_SECONDS": ("AGENTCENTER_ANALYSIS_MAX_SECONDS", "ANALYSIS_TIMEOUT_SECONDS"),
    "MODEL_CALL_LIMIT": ("AGENTCENTER_ANALYSIS_MAX_LLM_CALLS", "MODEL_CALL_LIMIT"),
    "MODEL_COST_BUDGET": ("AGENTCENTER_ANALYSIS_MAX_COST_USD", "MODEL_COST_BUDGET"),
    # 프로덕션 암호화 키·머신 키·cron 비밀 — security.py의 키 체인이
    # 읽는 AGENTCENTER_* env로 매핑한다(enforce_production_secrets 계약).
    # 파일 참조가 없으면 해당 기능만 비활성 — AGENTCENTER_API_KEY·
    # CRON_SECRET은 선택 폴백이라 _OPTIONAL_FILE_LOGICALS에 둔다.
    "ENCRYPTION_KEY": ("AGENTCENTER_ENCRYPTION_KEY",),
    "ENCRYPTION_KEYS": ("AGENTCENTER_ENCRYPTION_KEYS",),
    # AGENTCENTER_ 접두 계약 이름으로도 같은 별칭을 허용한다 —
    # compose가 AGENTCENTER_ENCRYPTION_KEY_FILE 형태로 주입할 때를 대비.
    "AGENTCENTER_ENCRYPTION_KEY": ("AGENTCENTER_ENCRYPTION_KEY",),
    "AGENTCENTER_ENCRYPTION_KEYS": ("AGENTCENTER_ENCRYPTION_KEYS",),
    "AGENTCENTER_API_KEY": ("AGENTCENTER_API_KEY",),
    "CRON_SECRET": ("CRON_SECRET", "AGENTCENTER_CRON_SECRET"),
    # 백업 집합 암호화 키 — ops/backup.py가 AGENTCENTER_BACKUP_ENCRYPTION_KEY
    # 를 읽는다. --encrypt를 쓰는 ops 서비스에서만 필요(선택).
    "BACKUP_ENCRYPTION_KEY": ("AGENTCENTER_BACKUP_ENCRYPTION_KEY",),
}

# 선택 비밀 — *_FILE 참조가 "설정됐지만" 파일이 없거나 비어 있으면
# fail-closed 대신 미설정으로 건너뛴다(해당 기능 비활성).
# 필수 비밀은 이 집합에 넣지 않는다 — 파일 누락은 SecretFileError로
# 기동을 막는다.
_OPTIONAL_FILE_LOGICALS = frozenset(
    {
        "MODEL_API_KEY",
        "AGENTCENTER_API_KEY",
        "CRON_SECRET",
        "ENCRYPTION_KEYS",
        "AGENTCENTER_ENCRYPTION_KEYS",
        "BACKUP_ENCRYPTION_KEY",
    }
)


def mask_secret(value: str) -> str:
    """로그·오류 메시지용 마스킹 — 원문은 절대 반환하지 않는다."""
    return "***" if value else ""


def _targets(logical: str) -> tuple[str, ...]:
    return _ALIASES.get(logical, (logical,))


def read_secret_file(path: str | os.PathLike[str]) -> str:
    """비밀 파일 1개 읽기 — 경로는 있어야 하고 읽을 수 있어야 한다.

    반환값은 파일 내용(끝 개행만 제거). 예외 메시지에는 경로만 넣고
    내용은 절대 넣지 않는다."""
    p = Path(path)
    try:
        raw = p.read_text(encoding="utf-8")
    except OSError as e:
        raise SecretFileError(f"secret file unreadable: {p} ({type(e).__name__})") from e
    if not raw.strip():
        raise SecretFileError(f"secret file is empty: {p}")
    # 끝의 개행/공백만 제거 — 파일 끝 \n은 편집기 산물일 뿐 값이 아니다.
    return raw.rstrip("\r\n")


def secret_file_refs(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """env에서 `*_FILE` 참조를 수집 — {env 이름: 파일 경로}.

    논리 이름( `_FILE` 제거)이 _ALIASES의 계약 이름일 때만 수집한다 —
    다른 도구가 주입한 임의의 `*_FILE` 변수(터미널·에이전트 인증 토큰
    파일 등)를 비밀 참조로 오인해 읽지 않기 위함이다."""
    src = os.environ if env is None else env
    refs: dict[str, str] = {}
    for name, value in src.items():
        if not (name.endswith("_FILE") and value.strip()):
            continue
        logical = name[: -len("_FILE")]
        if logical in _ALIASES:
            refs[name] = value.strip()
    return refs


def apply_contract_env(
    env: Mapping[str, str] | None = None, *, export: bool = True
) -> dict[str, str]:
    """16 §4 계약 env 이름을 앱 env 이름으로 매핑해 적용한다.

    - `X_FILE` 변수: 파일을 읽어 논리 이름 X의 값으로 해석.
    - 일반 `X` 변수: 논리 이름 X의 값으로 간주(비밀 아닌 공개 설정용).
    - 대상 env가 이미 설정돼 있으면 덮어쓰지 않는다(직접 설정 우선).

    반환: {논리 이름: 값} — 호출부·테스트용. 값은 비밀을 포함할 수
    있으므로 로깅 금지."""
    src = os.environ if env is None else env
    resolved: dict[str, str] = {}

    # 1) *_FILE 참조 — 파일 내용이 논리 이름의 값.
    for env_name, path in secret_file_refs(src).items():
        logical = env_name[: -len("_FILE")]
        try:
            resolved[logical] = read_secret_file(path)
        except SecretFileError:
            if logical in _OPTIONAL_FILE_LOGICALS:
                # 선택 비밀 — 파일 부재·빈 파일은 "미설정"으로 취급한다.
                # MODEL_API_KEY 없이 분석을 끄거나, 머신 API 키 없이
                # OIDC 전용 운영하는 구성이 유효하기 때문이다. 값은
                # 절대 로깅하지 않고 논리 이름만 남긴다.
                logger.info(
                    "optional secret file unavailable logical=%s — treated as unset",
                    logical,
                )
                continue
            # 비밀 파일 실패는 기동을 막아야 한다 — 조용히 빈 값으로
            # 진행하면 무키/평문 경로가 열릴 수 있다(fail-closed).
            raise
        if export:
            for target in _targets(logical):
                if not src.get(target):
                    os.environ[target] = resolved[logical]
            logger.info("secret file loaded logical=%s targets=%s", logical, _targets(logical))

    # 2) 일반 계약 변수 — _FILE로 이미 해석된 논리 이름은 건너뛴다.
    for name, value in src.items():
        if name.endswith("_FILE") or not value.strip():
            continue
        if name in resolved or name not in _ALIASES:
            continue
        resolved[name] = value.strip()
        if export:
            for target in _targets(name):
                if not src.get(target):
                    os.environ[target] = resolved[name]

    return resolved


def load_secret_files(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """apply_contract_env의 별칭 — 기존 호출부 호환용."""
    return apply_contract_env(env)
