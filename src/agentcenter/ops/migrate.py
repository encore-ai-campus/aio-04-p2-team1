"""migration 일회 작업 엔트리포인트 — `python -m agentcenter.ops.migrate`.

compose.yml의 `migration` 서비스가 이 모듈을 실행한다(16 §6-4).
Store 접속 시 스키마 생성 + 멱등 마이그레이션이 자동 적용되므로
(migrations.py의 _apply_schema_migrations), 이 모듈은 접속·검증·
schema revision 출력만 담당한다.

- DATABASE_URL_MIGRATE가 있으면 migration 전용 DB 역할로 접속한다
  (16 §4 — 앱 DSN과 역할 분리). 없으면 일반 DSN 해석 체인을 따른다.
- 출력은 schema revision(적용된 migration 이름 목록)과 DB 종류뿐 —
  DSN·비밀은 절대 출력하지 않는다.
- 종료 코드: 성공 0, 실패 1 — compose의 service_completed_successfully
  조건이 api/worker 기동을 게이트한다.
"""

from __future__ import annotations

import logging
import os
import sys

from ..config import Settings, database_dsn
from ..store.db import Store
from .secrets import apply_contract_env

logger = logging.getLogger("agentcenter.ops.migrate")


def resolve_migration_dsn(settings: Settings) -> str:
    """migration DSN 우선순위: DATABASE_URL_MIGRATE → DATABASE_URL →
    POSTGRES_URL → POSTGRES_PRISMA_URL → db_path."""
    for env_name in (
        "DATABASE_URL_MIGRATE",
        "DATABASE_URL",
        "POSTGRES_URL",
        "POSTGRES_PRISMA_URL",
    ):
        value = os.environ.get(env_name, "").strip()
        if value:
            return value
    dsn = database_dsn(settings)
    return dsn


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    # *_FILE 비밀 참조를 먼저 해석한다 — DATABASE_URL_MIGRATE_FILE 등.
    apply_contract_env()
    settings = Settings()  # get_settings()의 release 강제를 우회 — migration은
    # 앱 시크릿(암호화 키 등) 없이 DB 역할만으로 동작해야 한다.
    dsn = resolve_migration_dsn(settings)
    if not dsn:
        logger.error("no database DSN configured for migration")
        return 1
    kind = "postgres" if dsn.startswith(("postgres://", "postgresql://")) else "sqlite"
    try:
        store = Store(
            dsn, runtime_message_retention_days=int(settings.conversation_retention_days)
        )
    except Exception as e:
        # DSN 자체(비밀번호 포함 가능)는 로그에 남기지 않는다.
        logger.error("migration connect failed db=%s error=%s", kind, type(e).__name__)
        return 1
    try:
        revisions = store.schema_migrations()
        names = [str(r.get("name") or "") for r in revisions]
        logger.info(
            "migration complete db=%s schema_revision=%s applied=%d",
            kind,
            names[-1] if names else "base",
            len(names),
        )
        # 적용된 migration 이름 전체를 stdout에 — 배포 감사 기록의
        # schema revision 증거로 deploy.sh가 수집한다.
        print("SCHEMA_REVISION=" + (names[-1] if names else "base"))
        for name in names:
            print(f"MIGRATION={name}")
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())
