"""환경 설정 — pydantic-settings. 비밀값은 env 이름만 참조한다.

jobMate(config.py) 패턴 이식 — AGENTCENTER_ env 접두사.
"""

from __future__ import annotations

import logging
import os
from functools import lru_cache
from pathlib import Path
from typing import Literal, Self

from dotenv import load_dotenv
from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # env_ignore_empty — .env/.환경변수의 빈 값은 '미설정'으로 본다.
    # (예: `AGENTCENTER_ALLOW_EPHEMERAL_DB=` 가 bool 파싱 오류로 api/worker 기동을 막던 문제)
    model_config = SettingsConfigDict(
        env_prefix="AGENTCENTER_", env_file=".env", extra="ignore", env_ignore_empty=True
    )

    db_path: Path = Path("data/agentcenter.db")
    # postgres(ql):// DSN — 설정 시 db_path 대신 PostgreSQL 사용 (Neon, Coolify PG 등)
    database_url: str = ""
    # release에서 DSN 없이 휘발 DB를 허용하는 명시적 opt-out.
    # 운영 실수 방지용 — 평소에는 설정하지 않는다.
    allow_ephemeral_db: bool = False
    # debug: 개발(SQLite 허용·docs 노출) / release: 운영(fail-fast·docs 차단)
    mode: Literal["debug", "release"] = "debug"
    # 환경 구분 계약 변수(16 §4 AGENTCENTER_ENV) — production|prod|ops 값은
    # release 모드를 강제한다(개발 인증 경로 차단과 동일 효과).
    env: str = "dev"

    # API 서버
    port: int = 8000
    public_base_url: str = ""  # AGENTCENTER_PUBLIC_BASE_URL — CSRF·OIDC redirect 기준
    public_hosts: str = ""  # AGENTCENTER_PUBLIC_HOSTS — CSRF 추가 허용 호스트(쉼표 구분)

    # 웹 프런트엔드(SPA) 루트 — OIDC 로그인 성공 후 리다이렉트 대상
    web_url: str = "/app/"

    # 세션 — OIDC 로그인으로 발급되는 HttpOnly 쿠키 세션
    session_ttl_days: int = 30
    session_idle_days: int = 7  # 0=유휴 만료 비활성
    max_sessions: int = 10  # 사용자당 동시 세션 상한, <=0=무제한

    # artifact blob 저장 루트 — artifact_refs.storage_key의 실제 파일 위치
    artifact_root: Path = Path("data/artifacts")

    # skillRadar — GitHub 수집 + LLM 요약 파이프라인 (radar/service.py)
    llm_base_url: str = ""  # AGENTCENTER_LLM_BASE_URL — OpenAI 호환 엔드포인트
    llm_api_key: str = ""  # AGENTCENTER_LLM_API_KEY — 로그 출력 금지
    llm_model: str = ""  # AGENTCENTER_LLM_MODEL — 요약(summarize)용 모델
    llm_timeout_seconds: float = 60.0  # AGENTCENTER_LLM_TIMEOUT_SECONDS
    # 한국어 번역/설명 생성 전용 엔드포인트 — 비우면 글로벌 llm_* 설정을 그대로 쓴다.
    korean_llm_base_url: str = ""  # AGENTCENTER_KOREAN_LLM_BASE_URL
    korean_llm_api_key: str = ""  # AGENTCENTER_KOREAN_LLM_API_KEY — 로그 출력 금지
    korean_llm_model: str = ""  # AGENTCENTER_KOREAN_LLM_MODEL
    llm_judge_model: str = ""  # AGENTCENTER_LLM_JUDGE_MODEL — 분류/검증용 (비우면 llm_model)
    # /embeddings용 모델 — 비우면 의미 유사도(임베딩) 비활성, 규칙 점수만 사용
    llm_embedding_model: str = ""  # AGENTCENTER_LLM_EMBEDDING_MODEL
    # 임베딩 전용 엔드포인트·키 — 채팅(LLM_*)과 분리한다(22번 D24). 폴백 없음.
    embedding_base_url: str = ""  # AGENTCENTER_EMBEDDING_BASE_URL
    embedding_api_key: str = ""  # AGENTCENTER_EMBEDDING_API_KEY — 로그 출력 금지
    # 대화 검색 하한(코사인 유사도, 22번 D28·D30) — 이 미만은 결과에서 뺀다.
    # 관련 여부의 최종 판정은 에이전트의 원문 확인이 맡는다.
    conversation_search_min_score: float = 0.4  # AGENTCENTER_CONVERSATION_SEARCH_MIN_SCORE
    # 원문 재정렬: 최대 20후보·최종 3건. 시간 초과 시 원문 확인이 필요한 기존 후보로 복귀.
    conversation_rerank_timeout_seconds: float = 5.0
    conversation_rerank_model: str = ""  # 비우면 llm_judge_model → llm_model
    # Enable only after chunk migration/backfill; legacy vectors remain untouched.
    conversation_chunk_search_enabled: bool = False
    conversation_chunk_rerank_enabled: bool = False
    conversation_search_target_seconds: float = 2.0
    # 1213-LG28 1단계 B — 대화 내용 질문이면 첫 AI 판단 없이 서버가 바로 검색(되돌리기용 스위치).
    assistant_presearch_enabled: bool = True
    # Build first, switch search later. Defaults never trigger a new-version backfill.
    conversation_embedding_preprocess_version: Literal["legacy", "format-v1"] = "legacy"
    conversation_search_preprocess_version: Literal["legacy", "format-v1"] = "legacy"
    # Explicit opt-in after confirming the legacy model/input provenance.
    conversation_reuse_legacy_vectors: bool = False
    # Explicitly forbid model calls in the format-v1 ingestion path.
    conversation_embedding_reuse_only: bool = False

    @model_validator(mode="after")
    def validate_embedding_reuse_only(self) -> Self:
        if self.conversation_embedding_reuse_only and (
            self.conversation_embedding_preprocess_version != "format-v1"
            or not self.conversation_reuse_legacy_vectors
        ):
            raise ValueError("reuse-only requires format-v1 and legacy vector reuse")
        return self

    # 실행 진행 안내 SSE(SV06-S1-a) — DB 조회 주기와 연결 유지 한도(초)
    runtime_stream_poll_seconds: float = 0.4  # AGENTCENTER_RUNTIME_STREAM_POLL_SECONDS
    runtime_stream_max_seconds: float = 900.0  # AGENTCENTER_RUNTIME_STREAM_MAX_SECONDS
    runtime_router_timeout_seconds: float = 8.0  # AGENTCENTER_RUNTIME_ROUTER_TIMEOUT_SECONDS
    runtime_router_model: str = ""  # AGENTCENTER_RUNTIME_ROUTER_MODEL (비면 LLM 모델→에이전트 모델)
    # 1213-LG21 검증 LLM 생략 — 주장이 모두 값·인용이고 규칙표 대조를 통과하면 검증 LLM을 건너뛴다.
    # 처음엔 끈 채 두 판정을 함께 기록해 비교했고(생략 가능 3건 모두 검증 LLM도 통과), 1213-LG25
    # 사용자 결정으로 켠다. 생략 여부는 verify_rules 이벤트(would_skip)에 계속 남는다.
    # AGENTCENTER_RUNTIME_VERIFY_SKIP_ENABLED=false 로 끌 수 있다.
    runtime_verify_skip_enabled: bool = True
    # 대화 도우미의 DB 전용 조회 도구(모니터·대화 원문) 한 번의 쿼리 시간 제한. 0이면 끈다.
    # AGENTCENTER_RUNTIME_TOOL_QUERY_TIMEOUT_SECONDS
    runtime_tool_query_timeout_seconds: float = 10.0
    github_token: str = ""  # AGENTCENTER_GITHUB_TOKEN — GitHub API 인증 (로그 출력 금지)
    radar_platforms: str = "claude,chatgpt,gemini"  # 쉼표 구분 수집 플랫폼
    radar_per_query: int = 10  # GitHub search 쿼리당 결과 수
    radar_max_repos: int = 30  # dedupe 후 LLM 처리 상한(TOP_K와 min)
    radar_max_llm_calls: int = 60  # 파이프라인 1회 실행의 LLM 호출 상한(예산 가드)
    mymemory_translate: bool = True  # ko 요약 번역 폴백(MyMemory 외부 API) — 0이면 비활성

    # OIDC SSO 로그인 — issuer/client_id가 비어 있으면 /api/v1/auth/oidc/* 비활성.
    # 실제 인증 경로는 services.oidc가 os.environ을 직접 읽는다
    # (테스트 monkeypatch 호환 — jobMate와 동일 컨벤션).
    oidc_issuer: str = ""  # AGENTCENTER_OIDC_ISSUER — discovery는 {issuer}/.well-known/...
    oidc_client_id: str = ""  # AGENTCENTER_OIDC_CLIENT_ID
    oidc_client_secret: str = ""  # AGENTCENTER_OIDC_CLIENT_SECRET (repr=False)
    oidc_redirect_uri: str = ""  # AGENTCENTER_OIDC_REDIRECT_URI — 비우면 요청 base_url 파생

    # 저장 데이터 암호화 키 교체 — security.py가 os.environ을 직접 읽는다
    # (테스트 monkeypatch 호환). AGENTCENTER_ENCRYPTION_KEYS는 쉼표 구분 목록으로
    # 첫 키=암호화(현재) 키, 나머지=복호화 전용 구 키. 미설정 시
    # AGENTCENTER_ENCRYPTION_KEY → AGENTCENTER_API_KEY → CRON_SECRET 순 폴백.
    encryption_keys: str = ""

    # 자산 import fetch — 허용 출처 외 fetch 금지(SSRF 방어는
    # services/fetcher.py). 추가 허용 호스트는 쉼표 구분.
    asset_fetch_max_bytes: int = 50 * 1024 * 1024  # AGENTCENTER_ASSET_FETCH_MAX_BYTES
    asset_fetch_timeout_seconds: float = 30.0
    asset_allowed_hosts: str = ""  # AGENTCENTER_ASSET_ALLOWED_HOSTS (쉼표 구분)

    # 분석 예산 (M2.5) — 작업 접수(check_admission)와 모델 호출 직전
    # (before_llm_call) 두 지점에서 강제. 수치는 파일럿 전 잠정 기본값.
    analysis_max_doc_bytes: int = 4 * 1024 * 1024
    analysis_max_files: int = 2000
    analysis_max_seconds: float = 300.0
    analysis_max_llm_calls: int = 20
    analysis_max_cost_usd: float = 1.0

    # 한국어 설명·사용법 생성(korean-content-v2). 레이더는 공개 README라 서버 전역
    # 하루 상한, 로컬 스킬(비공개 가능)은 기본 꺼짐 — "allow"일 때만 요청별 동의로 전송.
    korean_radar_daily_cap: int = 50  # AGENTCENTER_KOREAN_RADAR_DAILY_CAP
    korean_private_skills: str = ""  # AGENTCENTER_KOREAN_PRIVATE_SKILLS=allow
    korean_private_daily_cap: int = 20  # AGENTCENTER_KOREAN_PRIVATE_DAILY_CAP (조직별)
    korean_skill_daily_cap: int = 100  # AGENTCENTER_KOREAN_SKILL_DAILY_CAP (서버 전역)
    # radar-install-v1: 기기 소유자 본인의 개인 스킬 설치(관리자 승인 없음). 기본 꺼짐,
    # 팀 승인·Freebuff 검증 후에만 운영에서 켠다(R4).
    personal_skill_install: bool = False  # AGENTCENTER_PERSONAL_SKILL_INSTALL=1
    # 어시스턴트 실행의 단계별 상태(초안·검증 판정)를 기록용 체크포인트로 남긴다 — 재개에는
    # 쓰지 않는다. 기본 꺼짐(켜면 실행마다 DB 쓰기가 늘어난다). 보관 일수가 지나면 워커가 지운다.
    assistant_checkpoint: bool = False  # AGENTCENTER_ASSISTANT_CHECKPOINT=1
    assistant_checkpoint_days: int = 7  # AGENTCENTER_ASSISTANT_CHECKPOINT_DAYS

    # 가입/로그인 허용 이메일 allowlist — 비어 있으면 전체 허용
    # (services.oidc가 아니라 security.email_allowed가 os.environ을 읽는다)
    allowed_emails: str = ""  # AGENTCENTER_ALLOWED_EMAILS

    # 변경·복구 원장 (spec 003) — 승인 TTL·명령 lease·복구 세대.
    # recovery_epoch는 DB 백업과 독립된 운영 설정 — DB 복원으로 과거
    # 세대의 승인·명령·write_grant가 부활하지 않게 한다(FR-013).
    recovery_epoch: int = 1  # AGENTCENTER_RECOVERY_EPOCH
    # 복구 세대 외부 제어 저장소 경로(15 §7, FR-OPS-009) — 설정 시
    # recovery_epoch 정수 대신 이 파일이 epoch의 원천이 된다
    # (ops/recovery_epoch.py). DB와 다른 볼륨/시크릿 경로여야 한다.
    recovery_epoch_file: str = ""  # AGENTCENTER_RECOVERY_EPOCH_FILE
    write_grant_ttl_seconds: int = 300  # authorize-write grant 유효 시간
    approval_ttl_hours: int = 24  # 승인 pending 만료 (07 §6 기본안)
    command_lease_seconds: int = 120  # commands claim lease

    # 관제·이력 (spec 005, 16 §8) — heartbeat 주기·stale/offline 판정은
    # 서버 수신 시각 기준. 30초는 커넥터가 따라야 할 권장 heartbeat 주기이며
    # 연결 상태 판정 경계는 stale/offline 두 값이다(online < stale < offline).
    # UT-025 경계(89→online, 90→stale, 299→stale, 300→offline)와 정합.
    observed_heartbeat_seconds: int = 30  # 권장 heartbeat 주기(정보용)
    conn_stale_after_seconds: int = 90  # 이 시간 이상 미수신 → stale
    conn_offline_after_seconds: int = 300  # 이 시간 이상 미수신 → offline
    observability_batch_max_events: int = 200  # /events/batch 단일 요청 상한
    observability_batch_per_minute: int = 600  # 커넥터당 batch 요청/분 상한
    observability_event_payload_max_bytes: int = 32768  # 이벤트 payload 상한
    observability_event_retention_days: int = 30  # 정규화 이벤트 보존(07 §10)
    conversation_retention_days: int = 30  # 대화 턴 보존(마지막 갱신 기준, 1209-SV02)
    conversation_batch_max_turns: int = 50  # /conversations/turns 단일 요청 턴 상한
    conversation_text_max_chars: int = 100000  # 턴 본문 필드 하나의 글자 수 상한
    sse_poll_seconds: float = 1.0  # /events/stream 폴링 간격
    sse_keepalive_seconds: float = 15.0  # SSE keep-alive 주석 간격


def configure_logging(settings: Settings) -> None:
    """mode별 로깅 레벨. debug=DEBUG, release=INFO (DEBUG 출력 숨김).
    토큰/비밀값은 어느 레벨에서도 로깅하지 않는다(호출부 책임)."""
    level = logging.DEBUG if settings.mode == "debug" else logging.INFO
    logger = logging.getLogger("agentcenter")
    logger.setLevel(level)
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logger.addHandler(handler)
    logger.propagate = False


def database_dsn(settings: Settings) -> str:
    """Store에 넘길 DSN/경로. Postgres 호스팅의 POSTGRES_URL도 인식.

    DATABASE_URL은 16 §4 계약의 앱 DB 비밀 참조(DATABASE_URL_FILE →
    DATABASE_URL)가 해석된 값 — ops/secrets.py 별칭표 경유."""
    dsn = (
        settings.database_url
        or os.environ.get("DATABASE_URL", "")
        or os.environ.get("POSTGRES_URL", "")
        or os.environ.get("POSTGRES_PRISMA_URL", "")
    )
    if dsn:
        return dsn
    return str(settings.db_path)


def has_pg_dsn(settings: Settings) -> bool:
    """Store가 PostgreSQL을 쓰는지 — DSN 4종 우선순위와 동일."""
    return bool(
        settings.database_url
        or os.environ.get("DATABASE_URL", "")
        or os.environ.get("POSTGRES_URL", "")
        or os.environ.get("POSTGRES_PRISMA_URL", "")
    )


def _enforce_production_db(settings: Settings) -> None:
    """release에서 PG DSN 미설정 시 기동을 중단한다 (fail-fast).

    이전에는 휘발 가능한 로컬 DB로 조용히 기동되어 세션/원장이
    유실될 수 있었다. 로컬 debug 모드는 기존 동작(경고 후 SQLite)을 유지한다.
    """
    if settings.allow_ephemeral_db:
        return
    if settings.mode != "release":
        return
    if has_pg_dsn(settings):
        return
    raise RuntimeError(
        "AGENTCENTER_MODE=release 환경에서는 PostgreSQL DSN이 필수입니다. "
        "AGENTCENTER_DATABASE_URL, POSTGRES_URL, POSTGRES_PRISMA_URL 중 하나를 설정하세요. "
        "DSN 없이 기동하면 로컬 SQLite에 데이터가 남아 배포 간 유실됩니다. "
        "일회성 로컬 검증이 필요하면 AGENTCENTER_ALLOW_EPHEMERAL_DB=1로 명시적으로 "
        "opt-out 할 수 있습니다."
    )


def _enforce_production_env(settings: Settings) -> None:
    """AGENTCENTER_ENV=production|prod|ops 인데 mode!=release면 기동 중단.

    16 §4: 운영 환경에서 개발 인증 경로(무키 loopback 오픈·docs 노출)를
    차단한다 — release 모드 강제와 같은 판정의 다른 이름이다."""
    if settings.env.strip().lower() in {"production", "prod", "ops"}:
        if settings.mode != "release":
            raise RuntimeError(
                "AGENTCENTER_ENV가 운영 값인데 AGENTCENTER_MODE가 release가 "
                "아닙니다. 운영 배포는 AGENTCENTER_MODE=release가 필수입니다."
            )


@lru_cache
def get_settings() -> Settings:
    # .env를 os.environ에 로드 — OIDC/암호화 키 등 비밀값은 Settings 필드가
    # 아니라 os.environ에서 직접 읽으므로 반드시 필요.
    load_dotenv()
    # 16 §4 계약 env 이름(OIDC_ISSUER_URL·*_FILE 비밀 참조 등)을 앱 env
    # 이름으로 매핑 — ops/secrets.py. 파일 누락·빈 비밀은 여기서
    # SecretFileError로 fail-closed 된다.
    from .ops.secrets import apply_contract_env

    apply_contract_env()
    settings = Settings()
    _enforce_production_db(settings)
    _enforce_production_env(settings)
    # 프로덕션에서 암호화 키 없이 평문 시크릿이 저장되는 것을 기동 시점에 차단
    from .security import enforce_production_secrets

    enforce_production_secrets()
    return settings
