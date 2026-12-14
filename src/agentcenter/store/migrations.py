# mypy: disable-error-code="attr-defined"
"""Store 스키마 마이그레이션 — jobMate migrations.py의 프레임워크만 이식.

기존 DB에 나중에 추가된 컬럼/인덱스를 ALTER로 보강한다.
신규 스키마 변경은 SCHEMA/SCHEMA_PG에 넣고, 기존 DB 호환 보강만 여기 둔다.
domain 마이그레이션은 기능 구현 단계에서 추가한다.
"""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from typing import Any

from .util import _dt, _iso, _now

logger = logging.getLogger("agentcenter.store.migrations")


class MigrationStoreMixin:
    def _ensure_columns(self, table: str, wanted: dict[str, str]) -> bool:
        """CREATE TABLE IF NOT EXISTS는 기존 테이블을 변경하지 않으므로
        나중에 추가된 컬럼은 ALTER로 보강한다.
        wanted: {컬럼명: 컬럼 DDL} — 테이블/컬럼명은 내부 상수만 사용.
        반환: 모든 wanted 컬럼이 존재하면 True — 컬럼 확인·ALTER 실패 시
        False(호출부가 '적용됨'으로 기록하지 않게 재시도 가능하게)."""
        try:
            if self._pg:
                rows = self._conn.execute(
                    "SELECT column_name FROM information_schema.columns"
                    " WHERE table_name=? AND table_schema = current_schema()",
                    (table,),
                ).fetchall()
                have = {r["column_name"] for r in rows}
            else:
                rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
                have = {r["name"] for r in rows}
        except Exception as e:
            logger.warning("%s column check failed: %s", table, e)
            return False
        ok = True
        for col, ddl in sorted(wanted.items()):
            if col in have:
                continue
            try:
                if self._pg:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {ddl}")
                else:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
                logger.info("%s column added: %s", table, col)
            except Exception as e:
                logger.warning("%s add column %s failed: %s", table, col, e)
                ok = False
        return ok

    def _existing_tables(self) -> set[str]:
        """현재 스키마의 테이블 이름 집합 — 존재하지 않는 테이블을
        ALTER하려다 경고를 남기지 않게 한 번에 조회한다."""
        try:
            if self._pg:
                rows = self._conn.execute(
                    "SELECT table_name FROM information_schema.tables"
                    " WHERE table_schema = current_schema()"
                ).fetchall()
                return {str(r["table_name"]) for r in rows}
            rows = self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
            return {str(r["name"]) for r in rows}
        except Exception as e:
            # 빈 집합을 반환하면 뒤의 ensure가 전부 스킵된 채 SCHEMA가
            # "no such column"으로 실패해 원인 파악이 어렵다 — 즉시 전파.
            logger.error("existing tables check failed: %s", e)
            raise

    def _ensure_pre_schema_columns(self) -> None:
        """SCHEMA executescript 이전에 런타임 필수 컬럼을 기존 테이블에 보강.

        신규 DB는 대상 테이블이 아직 없어 건너뛴다 — SCHEMA의 CREATE TABLE이
        전체 컬럼을 만든다. 기존 DB에서 런타임 경로가 곧바로 읽는 컬럼은
        schema_migrations 기록과 무관하게 여기서 먼저 보강한다."""
        tables = self._existing_tables()
        if "machines" in tables:
            # machine-identity-v1 tombstone — live 조회 SQL이 기동 직후부터
            # retired_at을 읽으므로 schema_migrations보다 먼저 보강한다.
            self._ensure_columns(
                "machines",
                {
                    "retired_at": "TEXT",
                    "retirement_reason": "TEXT NOT NULL DEFAULT ''",
                    "replaced_by_machine_id": "TEXT NOT NULL DEFAULT ''",
                },
            )
        if "runtime_messages" in tables:
            # runtime retention — SCHEMA가 expires_at 인덱스를 만들므로
            # 기존 DB에서는 schema_migrations보다 먼저 컬럼을 보강한다.
            self._ensure_columns("runtime_messages", {"expires_at": "TEXT"})
        if "connectors" in tables:
            # install key enroll 추적 컬럼 — spec 도입 이전 DB 보강.
            # create_connector INSERT가 이 컬럼을 항상 쓰므로 ALTER 없이는
            # 모든 커넥터 생성이 실패한다. reported_fingerprint도 enroll의
            # 레거시 dedup 조회가 항상 읽으므로 같은 선행 보강이 필요하다.
            self._ensure_columns(
                "connectors",
                {
                    "install_key_id": "TEXT NOT NULL DEFAULT ''",
                    "reported_fingerprint": "TEXT NOT NULL DEFAULT ''",
                },
            )
        if "operation_targets" in tables:
            # spec 003 fix-diff R1 — 기존 DB의 operation_targets에
            # rollback_source_target_id 컬럼을 보강한다. SCHEMA의 부분 UNIQUE
            # 인덱스(idx_operation_targets_rollback_source)가 이 컬럼을
            # 참조하므로, 컬럼 추가는 반드시 스키마 스크립트보다 먼저다 —
            # 아니면 인덱스 생성이 'no such column'으로 실패해 부팅이 멈춘다.
            self._ensure_columns(
                "operation_targets",
                {"rollback_source_target_id": "TEXT NOT NULL DEFAULT ''"},
            )
            self._backfill_rollback_source_targets()
        if "change_operations" in tables:
            # spec 004 — 기존 DB의 change_operations에 merge_proposal_id
            # 컬럼을 보강한다. action='merge_apply'의 proposal 결합 참조로
            # create_change_operation INSERT가 이 컬럼을 항상 쓰므로,
            # spec 002/003 시절 DB에는 ALTER 없이는 모든 생성이 실패한다.
            # 신규 DB는 대상 테이블이 아직 없어 건너뛰고 SCHEMA가 전체
            # 컬럼을 만든다.
            self._ensure_columns(
                "change_operations",
                {"merge_proposal_id": "TEXT NOT NULL DEFAULT ''"},
            )
        if "device_enrollments" in tables:
            # 디바이스 코드 승인 소비 시 생성한 connector_id를 행에 남긴다 —
            # 응답 유실 후 같은 credential로 재폴링해 ids를 복구하는 근거.
            # 신규 DB는 SCHEMA가 전체 컬럼을 만든다.
            self._ensure_columns("device_enrollments", {"connector_id": "TEXT"})
        if "scan_reports" in tables:
            # 검사 일치화 — finding_count는 cap 이전 전체 개수, findings는
            # 상한으로 잘린 목록이다(로컬 수집기 inspection JSON과 같은 의미).
            # 신규 DB는 SCHEMA가 전체 컬럼을 만든다.
            self._ensure_columns(
                "scan_reports",
                {
                    "finding_count": "INTEGER NOT NULL DEFAULT 0",
                    "findings_truncated": "INTEGER NOT NULL DEFAULT 0",
                },
            )

    def _backfill_rollback_source_targets(self) -> None:
        """기존 복원 target 행의 result JSON에서 source_target_id를 새 컬럼으로
        백필한다 — 부분 UNIQUE 인덱스가 과거 execute가 만든 행도 포착하게
        한다.

        같은 (operation_id, source_target_id)에 복수의 kind='rollback_target'
        행이 이미 존재하면(과거 동시 execute 경합의 산물) UNIQUE 인덱스 생성이
        실패하므로, list_operation_targets와 같은 created_at,id ASC 순서의
        마지막 행만 canonical로 삼고 나머지는 컬럼을 비워 둔다(인덱스 대상
        제외 — 재사용 판독은 result JSON 마커가 계속 담당한다). JSON 파싱은
        Python에서 수행해 비JSON result 행이 마이그레이션을 깨지 않게 한다."""
        try:
            rows = self._conn.execute(
                "SELECT id, operation_id, result FROM operation_targets"
                " ORDER BY created_at ASC, id ASC"
            ).fetchall()
        except Exception as e:
            logger.warning("rollback_source_target_id backfill scan failed: %s", e)
            return
        best: dict[tuple[str, str], tuple[str, str]] = {}
        for row in rows:
            raw = row["result"]
            try:
                res = json.loads(str(raw or "") or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(res, dict) or res.get("kind") != "rollback_target":
                continue
            source = str(res.get("source_target_id") or "")
            if not source:
                continue
            key = (str(row["operation_id"] or ""), source)
            # 뒤에 오는 행이 덮어쓴다 — dict 대입으로 마지막 행이 남는다.
            best[key] = (str(row["id"]), source)
        if not best:
            return
        try:
            with self.tx() as c:
                for target_id, source in best.values():
                    c.execute(
                        "UPDATE operation_targets SET rollback_source_target_id=?"
                        " WHERE id=? AND rollback_source_target_id=''",
                        (source, target_id),
                    )
            logger.info("rollback_source_target_id backfilled rows=%d", len(best))
        except Exception as e:
            logger.warning("rollback_source_target_id backfill failed: %s", e)

    def _migrate_observability_sequence_bigint(self) -> bool:
        """events.source_sequence·runs.last_source_sequence를 PG int8로 넓힌다.

        초기 스키마는 INTEGER(int4)였으나 epoch-ms/snowflake류 시퀀스가
        현실적이라 int4 오버플로(DataError)가 배치 전체를 깨뜨렸다.
        SQLite INTEGER는 이미 64비트라 PG에서만 ALTER한다. 이미 bigint면
        건너뛴다 — information_schema 조회가 실패하면 다음 기동에 재시도."""
        if not self._pg:
            return True
        tables = self._existing_tables()
        try:
            for table, col in (
                ("events", "source_sequence"),
                ("runs", "last_source_sequence"),
            ):
                if table not in tables:
                    continue
                row = self._conn.execute(
                    "SELECT data_type FROM information_schema.columns"
                    " WHERE table_name=? AND column_name=?"
                    " AND table_schema = current_schema()",
                    (table, col),
                ).fetchone()
                if row is None or str(row["data_type"]).lower() == "bigint":
                    continue
                self._conn.execute(
                    f"ALTER TABLE {table} ALTER COLUMN {col} TYPE BIGINT"  # noqa: S608 — 고정 식별자
                )
                logger.info("%s.%s widened to BIGINT", table, col)
        except Exception as e:
            logger.warning("observability bigint migration failed: %s", e)
            return False
        return True

    def _migrate_skill_actions_queue_guards(self) -> bool:
        """skill_actions에 claim_token/params_json 컬럼을 보강하고
        (org,machine,repo,action) 활성 중복 방지 부분 UNIQUE 인덱스를 만든다.

        dedupe 키는 실행 대상 단위인 machine_id — 같은 머신에 커넥터가
        재등록돼 connector_id가 바뀌어도 동일 (repo,action)의 병렬 실행을
        막는다. 인덱스를 SCHEMA가 아니라 여기서 만드는 이유: 기존 DB에
        이미 활성 중복 행이 있으면 CREATE UNIQUE INDEX가 실패하는데,
        SCHEMA executescript 안에서는 문장 단위로 격리할 수 없어 부팅이
        통째로 멈춘다. 여기서는 실패를 경고로 남기고 False를 반환해 다음
        기동에 재시도한다(중복 행이 정리되면 자동 적용)."""
        tables = self._existing_tables()
        if "skill_actions" not in tables:
            return True
        self._ensure_columns(
            "skill_actions",
            {
                "claim_token": "TEXT",
                "params_json": "TEXT NOT NULL DEFAULT '{}'",
            },
        )
        try:
            self._conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_skill_actions_active_dedupe"
                " ON skill_actions(organization_id, machine_id, repo_full_name, action)"
                " WHERE status IN ('queued','running')"
            )
        except Exception as e:
            logger.warning("skill_actions active dedupe index failed: %s", e)
            return False
        return True

    def _migrate_collector_foundation(self) -> bool:
        """spec 009 — connectors 상태 컬럼 3종 + enrollments.machine_id NULL 허용.

        connectors.agent_version/collector_status/collector_status_at은
        _ensure_columns로 보강한다(신규 DB는 SCHEMA가 전체 컬럼을 만든다).

        connector_enrollments.machine_id의 NOT NULL 완화는 방언별로 다르다:
        - PostgreSQL은 ALTER COLUMN ... DROP NOT NULL 한 문장으로 충분하다.
        - SQLite는 컬럼 nullability를 ALTER할 수 없어 테이블 리빌드
          (신규 테이블 생성 → 복사 → 구 테이블 drop → rename → 인덱스 재생성)가
          필요하다. 단일 tx로 묶어 중간 실패 시 롤백되게 하고, notnull 플래그가
          이미 0이면 재실행하지 않는다(멱등)."""
        tables = self._existing_tables()
        if "connectors" in tables:
            self._ensure_columns(
                "connectors",
                {
                    "agent_version": "TEXT",
                    "collector_status": "TEXT",
                    "collector_status_at": "TEXT",
                },
            )
        if "connector_enrollments" not in tables:
            return True
        if self._pg:
            try:
                row = self._conn.execute(
                    "SELECT is_nullable FROM information_schema.columns"
                    " WHERE table_name='connector_enrollments'"
                    " AND column_name='machine_id'"
                    " AND table_schema = current_schema()",
                ).fetchone()
            except Exception as e:
                logger.warning("enrollments machine_id nullability check failed: %s", e)
                return False
            if row is None or str(row["is_nullable"]).upper() == "YES":
                return True
            try:
                self._conn.execute(
                    "ALTER TABLE connector_enrollments ALTER COLUMN machine_id DROP NOT NULL"
                )
                logger.info("connector_enrollments.machine_id set nullable (pg)")
            except Exception as e:
                logger.warning("enrollments machine_id DROP NOT NULL failed: %s", e)
                return False
            return True
        # SQLite — PRAGMA table_info의 notnull 플래그로 완화 필요 여부를 판정.
        try:
            info = self._conn.execute("PRAGMA table_info(connector_enrollments)").fetchall()
        except Exception as e:
            logger.warning("enrollments table_info failed: %s", e)
            return False
        col = next((r for r in info if r["name"] == "machine_id"), None)
        if col is None or not col["notnull"]:
            return True
        try:
            with self.tx() as c:
                # 리빌드 대상 컬럼 순서는 SCHEMA의 connector_enrollments와
                # 동일하게 유지한다 — machine_id만 NULL 허용으로 바뀐다.
                c.execute(
                    "CREATE TABLE connector_enrollments_new ("
                    "id TEXT PRIMARY KEY,"
                    "organization_id TEXT NOT NULL,"
                    "machine_id TEXT,"
                    "token_hash TEXT NOT NULL,"
                    "expires_at TEXT NOT NULL,"
                    "consumed_at TEXT,"
                    "created_by TEXT NOT NULL DEFAULT '',"
                    "created_at TEXT NOT NULL)"
                )
                c.execute(
                    "INSERT INTO connector_enrollments_new"
                    "(id,organization_id,machine_id,token_hash,expires_at,"
                    "consumed_at,created_by,created_at)"
                    " SELECT id,organization_id,machine_id,token_hash,expires_at,"
                    "consumed_at,created_by,created_at"
                    " FROM connector_enrollments"
                )
                # 구 테이블 drop이 부속 인덱스(idx_connector_enrollments_*)도
                # 함께 지우므로, rename 후 동일 이름으로 재생성한다.
                c.execute("DROP TABLE connector_enrollments")
                c.execute("ALTER TABLE connector_enrollments_new RENAME TO connector_enrollments")
                c.execute(
                    "CREATE UNIQUE INDEX idx_connector_enrollments_token"
                    " ON connector_enrollments(token_hash)"
                )
                c.execute(
                    "CREATE INDEX idx_connector_enrollments_machine"
                    " ON connector_enrollments(machine_id)"
                )
            logger.info("connector_enrollments.machine_id set nullable (sqlite rebuild)")
        except Exception as e:
            logger.warning("enrollments machine_id rebuild failed: %s", e)
            return False
        return True

    # spec 010 — skill_sources/skills/skill_ops 테이블 DDL. SCHEMA/
    # SCHEMA_PG의 CREATE TABLE IF NOT EXISTS와 동일 정의를 방언 공통
    # 문장으로 둔다(TEXT/INTEGER는 양쪽에서 그대로 동작). 스키마 스크립트가
    # 이미 테이블을 만들지만, 이 스텝은 "테이블 생성이 실제로 적용됐는지"
    # 를 schema_migrations에 기록하는 bookkeeping 겸 안전망이다 —
    # CREATE IF NOT EXISTS라 재실행해도 무해하다.
    _SKILL_INVENTORY_DDL: tuple[str, ...] = (
        """CREATE TABLE IF NOT EXISTS skill_sources (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  machine_id TEXT NOT NULL DEFAULT '',
  connector_id TEXT NOT NULL DEFAULT '',
  source_id TEXT NOT NULL,
  path TEXT NOT NULL DEFAULT '',
  reachable INTEGER NOT NULL DEFAULT 1,
  synced_at TEXT,
  UNIQUE(organization_id, machine_id, source_id)
)""",
        "CREATE INDEX IF NOT EXISTS idx_skill_sources_org ON skill_sources(organization_id)",
        "CREATE INDEX IF NOT EXISTS idx_skill_sources_machine"
        " ON skill_sources(organization_id, machine_id)",
        """CREATE TABLE IF NOT EXISTS skills (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  machine_id TEXT NOT NULL DEFAULT '',
  source_id TEXT NOT NULL,
  name TEXT NOT NULL,
  relpath TEXT NOT NULL DEFAULT '',
  enabled INTEGER NOT NULL DEFAULT 1,
  description TEXT NOT NULL DEFAULT '',
  version TEXT NOT NULL DEFAULT '',
  allowed_tools_json TEXT NOT NULL DEFAULT '[]',
  frontmatter_json TEXT NOT NULL DEFAULT '{}',
  file_count INTEGER NOT NULL DEFAULT 0,
  size_bytes INTEGER NOT NULL DEFAULT 0,
  mtime TEXT,
  has_skill_md INTEGER NOT NULL DEFAULT 0,
  parse_error TEXT NOT NULL DEFAULT '',
  package_sha256 TEXT NOT NULL DEFAULT '',
  inspection_json TEXT NOT NULL DEFAULT '',
  inspected_at TEXT,
  synced_at TEXT,
  UNIQUE(organization_id, machine_id, source_id, name)
)""",
        "CREATE INDEX IF NOT EXISTS idx_skills_org ON skills(organization_id)",
        "CREATE INDEX IF NOT EXISTS idx_skills_source"
        " ON skills(organization_id, machine_id, source_id)",
        "CREATE INDEX IF NOT EXISTS idx_skills_name ON skills(organization_id, name)",
        """CREATE TABLE IF NOT EXISTS skill_ops (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  machine_id TEXT NOT NULL DEFAULT '',
  connector_id TEXT NOT NULL DEFAULT '',
  op TEXT NOT NULL,
  payload_json TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'queued',
  result_json TEXT NOT NULL DEFAULT '{}',
  error TEXT NOT NULL DEFAULT '',
  created_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  claimed_at TEXT,
  claim_token TEXT NOT NULL DEFAULT '',
  finished_at TEXT
)""",
        "CREATE INDEX IF NOT EXISTS idx_skill_ops_pending"
        " ON skill_ops(organization_id, status, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_skill_ops_machine"
        " ON skill_ops(organization_id, machine_id, status)",
    )

    def _migrate_skill_inventory(self) -> bool:
        """spec 010 — 로컬 스킬 인벤토리 3종 테이블 보장.

        SCHEMA가 이미 CREATE IF NOT EXISTS로 만들지만, 기존 DB에서
        스키마 스크립트 이전에 다른 경로로 부팅된 경우를 대비해 동일
        DDL을 여기서도 멱등 실행한다. 실패 시 False — 다음 기동 재시도."""
        try:
            for stmt in self._SKILL_INVENTORY_DDL:
                self._conn.execute(stmt)
            # CREATE IF NOT EXISTS는 기존 테이블에 컬럼을 추가하지
            # 않는다 — claim fencing용 claim_token을 별도 보강한다.
            self._ensure_columns("skill_ops", {"claim_token": "TEXT NOT NULL DEFAULT ''"})
        except Exception as e:
            logger.warning("skill_inventory tables ensure failed: %s", e)
            return False
        return True

    # spec 011 — 토큰 사용량 HUD 11종 테이블 DDL. SCHEMA/SCHEMA_PG의
    # CREATE TABLE IF NOT EXISTS와 동일 정의를 방언 공통 문장으로 둔다
    # (TEXT/INTEGER/REAL·DESC 인덱스는 양쪽에서 그대로 동작). 스키마
    # 스크립트가 이미 테이블을 만들지만, 이 스텝은 "테이블 생성이 실제로
    # 적용됐는지"를 schema_migrations에 기록하는 bookkeeping 겸 안전망이다
    # — CREATE IF NOT EXISTS라 재실행해도 무해하다.
    _USAGE_HUD_DDL: tuple[str, ...] = (
        """CREATE TABLE IF NOT EXISTS usage_provider_snapshots (
  organization_id TEXT NOT NULL,
  connector_id TEXT NOT NULL,
  machine_id TEXT NOT NULL DEFAULT '',
  provider_instance TEXT NOT NULL,
  provider_id TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'loading',
  state_message TEXT NOT NULL DEFAULT '',
  plan TEXT,
  windows_json TEXT NOT NULL DEFAULT '[]',
  detected_evidence TEXT NOT NULL DEFAULT '',
  enabled_override INTEGER,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (organization_id, connector_id, provider_instance)
)""",
        "CREATE INDEX IF NOT EXISTS idx_usage_snapshots_org"
        " ON usage_provider_snapshots(organization_id)",
        """CREATE TABLE IF NOT EXISTS usage_quota_samples (
  organization_id TEXT NOT NULL,
  connector_id TEXT NOT NULL,
  provider_instance TEXT NOT NULL,
  window_label TEXT NOT NULL,
  sampled_at TEXT NOT NULL,
  used_percent REAL NOT NULL DEFAULT 0,
  resets_at TEXT,
  window_seconds REAL,
  PRIMARY KEY (organization_id, connector_id, provider_instance,
               window_label, sampled_at)
)""",
        "CREATE INDEX IF NOT EXISTS idx_usage_quota_samples_lookup"
        " ON usage_quota_samples(organization_id, provider_instance,"
        " window_label, sampled_at DESC)",
        """CREATE TABLE IF NOT EXISTS usage_token_daily (
  organization_id TEXT NOT NULL,
  connector_id TEXT NOT NULL,
  day TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT '',
  model TEXT NOT NULL DEFAULT '',
  input_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  cache_read_tokens INTEGER NOT NULL DEFAULT 0,
  cache_write_tokens INTEGER NOT NULL DEFAULT 0,
  logged_cost TEXT,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (organization_id, connector_id, day, source, model)
)""",
        "CREATE INDEX IF NOT EXISTS idx_usage_token_daily_org"
        " ON usage_token_daily(organization_id, day)",
        """CREATE TABLE IF NOT EXISTS usage_accounts (
  organization_id TEXT NOT NULL,
  connector_id TEXT NOT NULL,
  provider_instance TEXT NOT NULL,
  account_json TEXT NOT NULL DEFAULT '{}',
  updated_at TEXT NOT NULL,
  PRIMARY KEY (organization_id, connector_id, provider_instance)
)""",
        "CREATE INDEX IF NOT EXISTS idx_usage_accounts_org ON usage_accounts(organization_id)",
        """CREATE TABLE IF NOT EXISTS usage_billing_screens (
  organization_id TEXT NOT NULL,
  connector_id TEXT NOT NULL,
  provider_id TEXT NOT NULL,
  reading_json TEXT NOT NULL DEFAULT '{}',
  updated_at TEXT NOT NULL,
  PRIMARY KEY (organization_id, connector_id, provider_id)
)""",
        """CREATE TABLE IF NOT EXISTS usage_devstats (
  organization_id TEXT NOT NULL,
  connector_id TEXT NOT NULL,
  devstats_json TEXT NOT NULL DEFAULT '{}',
  fx_json TEXT NOT NULL DEFAULT '{}',
  problem TEXT NOT NULL DEFAULT '',
  fetched_at TEXT,
  PRIMARY KEY (organization_id, connector_id)
)""",
        """CREATE TABLE IF NOT EXISTS usage_alerts (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  connector_id TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL DEFAULT '',
  provider_instance TEXT NOT NULL DEFAULT '',
  window_label TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL DEFAULT '',
  body TEXT NOT NULL DEFAULT '',
  fired_at TEXT NOT NULL
)""",
        "CREATE INDEX IF NOT EXISTS idx_usage_alerts_org"
        " ON usage_alerts(organization_id, fired_at DESC)",
        """CREATE TABLE IF NOT EXISTS usage_alert_memory (
  organization_id TEXT NOT NULL,
  connector_id TEXT NOT NULL,
  memory_json TEXT NOT NULL DEFAULT '{}',
  updated_at TEXT NOT NULL,
  PRIMARY KEY (organization_id, connector_id)
)""",
        """CREATE TABLE IF NOT EXISTS usage_prefs (
  organization_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  row_order_json TEXT NOT NULL DEFAULT '[]',
  hidden_json TEXT NOT NULL DEFAULT '[]',
  collapsed_groups_json TEXT NOT NULL DEFAULT '[]',
  provider_overrides_json TEXT NOT NULL DEFAULT '{}',
  alert_settings_json TEXT NOT NULL DEFAULT '{}',
  show_unavailable INTEGER NOT NULL DEFAULT 0,
  show_devstats INTEGER NOT NULL DEFAULT 0,
  chart_cost INTEGER NOT NULL DEFAULT 1,
  claude_reset_credits INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (organization_id, user_id)
)""",
        """CREATE TABLE IF NOT EXISTS usage_price_table (
  key TEXT PRIMARY KEY,
  prices_json TEXT NOT NULL DEFAULT '{}',
  fetched_at TEXT,
  source_url TEXT NOT NULL DEFAULT ''
)""",
        """CREATE TABLE IF NOT EXISTS usage_service_health (
  feed TEXT PRIMARY KEY,
  feed_status_json TEXT NOT NULL DEFAULT '{}',
  fetched_at TEXT,
  error TEXT NOT NULL DEFAULT ''
)""",
    )

    def _migrate_skill_license(self) -> bool:
        """스킬 frontmatter license — 추가 컬럼만. 기존 행은 다음 sync까지 ''."""
        return self._ensure_columns("skills", {"license": "TEXT NOT NULL DEFAULT ''"})

    _SKILL_LICENSE_LOOKUP_DDL = """CREATE TABLE IF NOT EXISTS skill_license_lookup (
  name TEXT PRIMARY KEY,
  repo TEXT NOT NULL DEFAULT '',
  license TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL,
  fetched_at TEXT NOT NULL
)"""

    def _migrate_skill_license_lookup(self) -> bool:
        """스킬명→GitHub 라이선스 조회 캐시 — 라이선스 미선언 스킬의 실시간 GitHub 검색 결과.

        Additive만. 레포 사실은 공개 정보라 org 무관하게 전역 캐시한다."""
        try:
            self._conn.execute(self._SKILL_LICENSE_LOOKUP_DDL)
        except Exception as e:
            logger.warning("skill_license_lookup ddl failed: %s", e)
            return False
        return True

    def _migrate_skill_package_identity(self) -> bool:
        """Local Skill package identity (skill-package-content-v1) for exact Asset matching.

        Additive column only; existing rows stay '' (unavailable) until the next sync.
        No backfill or inference from names."""
        return self._ensure_columns("skills", {"package_sha256": "TEXT NOT NULL DEFAULT ''"})

    _SKILL_INSPECTION_DDL: tuple[str, ...] = (
        """CREATE TABLE IF NOT EXISTS skill_inspection_decisions (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  machine_id TEXT NOT NULL,
  source_id TEXT NOT NULL,
  name TEXT NOT NULL,
  package_sha256 TEXT NOT NULL,
  rule_set_version TEXT NOT NULL,
  decision TEXT NOT NULL,
  decided_by TEXT NOT NULL DEFAULT '',
  decided_at TEXT NOT NULL,
  UNIQUE(organization_id, machine_id, source_id, name, package_sha256, rule_set_version)
)""",
        "CREATE INDEX IF NOT EXISTS idx_skill_inspection_decisions_machine"
        " ON skill_inspection_decisions(organization_id, machine_id)",
    )

    def _migrate_skill_inspection(self) -> bool:
        """Local Skill static inspection (skill-inspection-v1 r2).

        Additive only: skills.inspection_json/inspected_at (existing rows stay '' =
        not reported until the next sync) and the decisions table. No backfill."""
        if not self._ensure_columns(
            "skills", {"inspection_json": "TEXT NOT NULL DEFAULT ''", "inspected_at": "TEXT"}
        ):
            return False
        try:
            for stmt in self._SKILL_INSPECTION_DDL:
                self._conn.execute(stmt)
        except Exception as e:
            logger.warning("skill_inspection tables ensure failed: %s", e)
            return False
        return True

    # skill-integrity-v2 — 상류 검증 캐시 테이블 DDL. 방언 공통
    # 문장(TEXT/INTEGER는 sqlite/PG 모두에서 그대로 동작).
    _SKILL_UPSTREAM_DDL: tuple[str, ...] = (
        """CREATE TABLE IF NOT EXISTS skill_upstream_digests (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  repo TEXT NOT NULL,
  commit_sha TEXT NOT NULL,
  subpath TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending',
  package_sha256 TEXT NOT NULL DEFAULT '',
  failure TEXT NOT NULL DEFAULT '',
  verified_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(organization_id, repo, commit_sha, subpath)
)""",
        "CREATE INDEX IF NOT EXISTS idx_skill_upstream_pending"
        " ON skill_upstream_digests(state, updated_at)",
    )

    def _migrate_skill_upstream(self) -> bool:
        """skill-integrity-v2 — 상류 증거 컬럼 + 검증 캐시 테이블 보장.

        Additive only: skills.upstream_json(기존 행은 '' = 증거 없음)과
        skill_upstream_digests. 백필 없음 — 다음 sync부터 자연스럽게 채워진다."""
        if not self._ensure_columns("skills", {"upstream_json": "TEXT NOT NULL DEFAULT ''"}):
            return False
        try:
            for stmt in self._SKILL_UPSTREAM_DDL:
                self._conn.execute(stmt)
        except Exception as e:
            logger.warning("skill_upstream tables ensure failed: %s", e)
            return False
        return True

    def _migrate_usage_hud(self) -> bool:
        """spec 011 — 토큰 사용량 HUD 11종 테이블 보장.

        SCHEMA가 이미 CREATE IF NOT EXISTS로 만들지만, 기존 DB에서
        스키마 스크립트 이전에 다른 경로로 부팅된 경우를 대비해 동일
        DDL을 여기서도 멱등 실행한다. 실패 시 False — 다음 기동 재시도."""
        try:
            for stmt in self._USAGE_HUD_DDL:
                self._conn.execute(stmt)
        except Exception as e:
            logger.warning("usage_hud tables ensure failed: %s", e)
            return False
        return True

    def _migrate_machine_fingerprint(self) -> bool:
        """machines.fingerprint — enroll 재등록 시 동일 물리 머신 식별용.

        _ensure_columns가 컬럼을 보강하고 인덱스는 양 방언 모두
        IF NOT EXISTS로 멱등 생성한다."""
        tables = self._existing_tables()
        if "machines" not in tables:
            return True
        self._ensure_columns("machines", {"fingerprint": "TEXT NOT NULL DEFAULT ''"})
        try:
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_machines_fingerprint"
                " ON machines(organization_id, fingerprint)"
            )
        except Exception as e:
            logger.warning("machines fingerprint index failed: %s", e)
            return False
        return True

    def _migrate_machine_fingerprint_uidx(self) -> bool:
        """machines.fingerprint 부분 UNIQUE — 동시 enroll의 중복 머신 행 방지.

        fingerprint=''(미전송·구형 수집기)는 제외 — 빈 값끼리의 충돌을 막기
        위해 partial index로 제한한다. 양 방언 모두 지원."""
        tables = self._existing_tables()
        if "machines" not in tables:
            return True
        try:
            self._conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_machines_fingerprint_uid"
                " ON machines(organization_id, fingerprint) WHERE fingerprint <> ''"
            )
        except Exception as e:
            # error 레벨 — 재시도는 다음 기동이지만 중복 fingerprint 존재
            # 시 영구 미적용 상태가 되므로 운영 알림이 보이게 한다.
            logger.error("machines fingerprint uidx failed: %s", e)
            return False
        return True

    def _migrate_machine_retirement(self) -> bool:
        """machines tombstone 컬럼 + live-row-only fingerprint UNIQUE (machine-identity-v1).

        기존 UNIQUE는 tombstone까지 막아 같은 장치의 재등록을 방해하므로
        `retired_at IS NULL` 조건을 추가해 다시 만든다. DROP/CREATE는 한
        트랜잭션으로 묶는다 — 활성 중복 때문에 CREATE가 실패하면 DROP도
        롤백돼 기존 보호가 유지된다. cross-org 내부 스캔은 조직 선행 컬럼이
        없는 fingerprint-only 조회이므로 별도 partial 보조 인덱스를 두고,
        legacy credential 증거 조회를 위해 connectors.reported_fingerprint에도
        부분 인덱스를 만든다(두 값 모두 빈 문자열은 identity 증거가 아니다).
        조회 SQL도 같은 `<> ''` 조건을 명시해 SQLite planner가 파라미터
        바인딩 때문에 partial index 사용을 포기하지 않게 한다."""
        tables = self._existing_tables()
        if "machines" not in tables:
            return True
        if not self._ensure_columns(
            "machines",
            {
                "retired_at": "TEXT",
                "retirement_reason": "TEXT NOT NULL DEFAULT ''",
                "replaced_by_machine_id": "TEXT NOT NULL DEFAULT ''",
            },
        ):
            return False
        try:
            with self.tx() as c:
                c.execute("DROP INDEX IF EXISTS idx_machines_fingerprint_uid")
                c.execute(
                    "CREATE UNIQUE INDEX idx_machines_fingerprint_uid"
                    " ON machines(organization_id, fingerprint)"
                    " WHERE fingerprint <> '' AND retired_at IS NULL"
                )
                c.execute(
                    "CREATE INDEX IF NOT EXISTS idx_machines_fingerprint_live"
                    " ON machines(fingerprint)"
                    " WHERE fingerprint <> '' AND retired_at IS NULL"
                )
                c.execute(
                    "CREATE INDEX IF NOT EXISTS idx_connectors_reported_fingerprint"
                    " ON connectors(reported_fingerprint)"
                    " WHERE reported_fingerprint <> ''"
                )
        except Exception as e:
            # 활성 중복이 남아 있으면 영구 미적용이 될 수 있다 — 운영 알림이
            # 보이도록 error로 남기고 다음 기동에 재시도한다.
            logger.error("machines retirement schema failed: %s", e)
            return False
        return True

    def _migrate_connector_reported_fingerprint(self) -> bool:
        """connectors.reported_fingerprint — credential-bound 상태 보고의
        하드웨어 fingerprint를 공개 상태 JSON과 분리해 내부 dedup에 쓴다."""
        tables = self._existing_tables()
        if "connectors" not in tables:
            return True
        return self._ensure_columns(
            "connectors", {"reported_fingerprint": "TEXT NOT NULL DEFAULT ''"}
        )

    def _migrate_asset_version_embedding(self) -> bool:
        """asset_versions.embedding — 의미 유사도용 임베딩 벡터(JSON TEXT).

        파생 캐시 컬럼 — 원본 manifest/content_hash 불변 계약과 무관하게
        갱신 가능하다. 비어 있으면 similarity는 기존 Jaccard로 폴백."""
        tables = self._existing_tables()
        if "asset_versions" not in tables:
            return True
        # ALTER 실패 시 False — '적용됨'으로 기록해 영구 스킵되는 것을 막고
        # 다음 기동에 재시도한다(컬럼 없으면 임베딩 캐시가 매번 재생성됨).
        return self._ensure_columns("asset_versions", {"embedding": "TEXT NOT NULL DEFAULT ''"})

    # spec 012 — Agent Runtime 6종 테이블 DDL + runs.origin 컬럼.
    # SCHEMA/SCHEMA_PG의 CREATE TABLE IF NOT EXISTS와 동일 정의를 방언
    # 공통 문장으로 둔다(TEXT/INTEGER·partial UNIQUE 인덱스는 양쪽에서
    # 그대로 동작). 신규 테이블이라 기존 행 충돌 위험이 없어 인덱스까지
    # 여기서 멱등 생성한다 — bookkeeping 겸 안전망.
    _AGENT_RUNTIME_DDL: tuple[str, ...] = (
        """CREATE TABLE IF NOT EXISTS agent_definitions (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  name TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  system_prompt TEXT NOT NULL,
  model TEXT NOT NULL,
  tools TEXT NOT NULL DEFAULT '[]',
  step_budget INTEGER NOT NULL DEFAULT 10,
  memory_policy TEXT NOT NULL DEFAULT 'session',
  graph TEXT NOT NULL DEFAULT '',
  enabled INTEGER NOT NULL DEFAULT 1,
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
)""",
        "CREATE INDEX IF NOT EXISTS idx_agent_definitions_org_name"
        " ON agent_definitions(organization_id, name)",
        """CREATE TABLE IF NOT EXISTS runtime_tools (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  name TEXT NOT NULL,
  description TEXT NOT NULL,
  input_schema TEXT NOT NULL,
  executor TEXT NOT NULL,
  executor_config TEXT NOT NULL DEFAULT '{}',
  permission_scope TEXT NOT NULL,
  requires_approval INTEGER NOT NULL DEFAULT 0,
  side_effect TEXT NOT NULL DEFAULT 'read',
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(organization_id, name)
)""",
        """CREATE TABLE IF NOT EXISTS runtime_sessions (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  created_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
)""",
        "CREATE INDEX IF NOT EXISTS idx_runtime_sessions_org_agent"
        " ON runtime_sessions(organization_id, agent_id)",
        """CREATE TABLE IF NOT EXISTS runtime_messages (
  id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  run_id TEXT NOT NULL DEFAULT '',
  seq INTEGER NOT NULL,
  role TEXT NOT NULL,
  content TEXT NOT NULL DEFAULT '',
  tool_calls TEXT NOT NULL DEFAULT '[]',
  tool_call_id TEXT NOT NULL DEFAULT '',
  compacted INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  expires_at TEXT
)""",
        "CREATE INDEX IF NOT EXISTS idx_runtime_messages_session_seq"
        " ON runtime_messages(session_id, seq)",
        "CREATE INDEX IF NOT EXISTS idx_runtime_messages_expires"
        " ON runtime_messages(expires_at)",
        """CREATE TABLE IF NOT EXISTS corpus_documents (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  title TEXT NOT NULL,
  source_ref TEXT NOT NULL DEFAULT '',
  content_hash TEXT NOT NULL,
  chunk_count INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
)""",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_corpus_documents_source"
        " ON corpus_documents(organization_id, source_ref)"
        " WHERE source_ref <> ''",
        """CREATE TABLE IF NOT EXISTS corpus_chunks (
  id TEXT PRIMARY KEY,
  document_id TEXT NOT NULL,
  organization_id TEXT NOT NULL,
  chunk_index INTEGER NOT NULL,
  content TEXT NOT NULL,
  embedding TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
)""",
        "CREATE INDEX IF NOT EXISTS idx_corpus_chunks_doc"
        " ON corpus_chunks(document_id, chunk_index)",
        "CREATE INDEX IF NOT EXISTS idx_corpus_chunks_org ON corpus_chunks(organization_id)",
    )

    # migration 11 — LangGraph 체크포인트 영속. sqlite/pg 문자 단위 동일
    # DDL에서 바이트 타입 토큰만 치환한다(BLOB↔BYTEA).
    _RUNTIME_CHECKPOINT_DDL: tuple[str, ...] = (
        """CREATE TABLE IF NOT EXISTS runtime_checkpoints (
  thread_id TEXT NOT NULL,
  checkpoint_ns TEXT NOT NULL DEFAULT '',
  checkpoint_id TEXT NOT NULL,
  parent_checkpoint_id TEXT NOT NULL DEFAULT '',
  organization_id TEXT NOT NULL DEFAULT '',
  run_id TEXT NOT NULL DEFAULT '',
  step INTEGER NOT NULL DEFAULT 0,
  metadata TEXT NOT NULL DEFAULT '{}',
  checkpoint_type TEXT NOT NULL DEFAULT '',
  checkpoint_data __BLOB__ NOT NULL,
  channel_versions TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
)""",
        "CREATE INDEX IF NOT EXISTS idx_runtime_checkpoints_run_step"
        " ON runtime_checkpoints(run_id, step)",
        """CREATE TABLE IF NOT EXISTS runtime_checkpoint_writes (
  thread_id TEXT NOT NULL,
  checkpoint_ns TEXT NOT NULL DEFAULT '',
  checkpoint_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  idx INTEGER NOT NULL,
  channel TEXT NOT NULL,
  value_type TEXT NOT NULL DEFAULT '',
  value_data __BLOB__ NOT NULL,
  task_path TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
)""",
    )

    def _migrate_runtime_checkpoints(self) -> bool:
        """migration 11 — LangGraph 체크포인트 2종 테이블 보장.

        SCHEMA/SCHEMA_PG가 CREATE IF NOT EXISTS로 만들지만, 마이그레이션
        이전에 부팅된 기존 DB를 위해 동일 DDL을 멱등 실행한다. 한계:
        checkpoint 컬럼 DDL은 _ensure_columns로 보강하지 않는다(테이블이
        없으면 통째로 생성, 있으면 그대로 — 컬럼 추가 계약은 없음)."""
        blob = "BYTEA" if self._pg else "BLOB"
        try:
            for stmt in self._RUNTIME_CHECKPOINT_DDL:
                self._conn.execute(stmt.replace("__BLOB__", blob))
        except Exception as e:
            logger.warning("runtime checkpoint tables ensure failed: %s", e)
            return False
        return True

    # migration 12 — 사용자 피드백 로그(runtime_feedback). sqlite/pg DDL 동일.
    _RUNTIME_FEEDBACK_DDL: tuple[str, ...] = (
        """CREATE TABLE IF NOT EXISTS runtime_feedback (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  run_id TEXT NOT NULL DEFAULT '',
  session_id TEXT NOT NULL DEFAULT '',
  message_id TEXT NOT NULL DEFAULT '',
  rating INTEGER NOT NULL DEFAULT 0,
  reason TEXT NOT NULL DEFAULT '',
  comment TEXT NOT NULL DEFAULT '',
  latency_ms INTEGER NOT NULL DEFAULT 0,
  actor TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(organization_id, run_id, message_id)
)""",
        "CREATE INDEX IF NOT EXISTS idx_runtime_feedback_org_created"
        " ON runtime_feedback(organization_id, created_at)",
    )

    def _migrate_runtime_feedback(self) -> bool:
        """migration 12 — 런타임 사용자 피드백 테이블 보장(멱등)."""
        try:
            for stmt in self._RUNTIME_FEEDBACK_DDL:
                self._conn.execute(stmt)
        except Exception as e:
            logger.warning("runtime feedback table ensure failed: %s", e)
            return False
        return True

    def _migrate_agent_runtime(self) -> bool:
        """spec 012 — agent runtime 6종 테이블 보장 + runs.origin 보강.

        SCHEMA가 이미 CREATE IF NOT EXISTS로 만들지만, 기존 DB에서
        스키마 스크립트 이전에 다른 경로로 부팅된 경우를 대비해 동일
        DDL을 여기서도 멱등 실행한다. runs.origin은 _ensure_columns로
        보강한다(기존 행은 ''=unknown 유지 — destructive migration
        불필요). 실패 시 False — 다음 기동 재시도."""
        tables = self._existing_tables()
        try:
            for stmt in self._AGENT_RUNTIME_DDL:
                self._conn.execute(stmt)
        except Exception as e:
            logger.warning("agent_runtime tables ensure failed: %s", e)
            return False
        if "runs" in tables:
            # _ensure_columns 실패(컬럼 부재)를 '적용됨'으로 기록하면
            # create_runtime_run의 origin UPDATE가 영구 실패하므로
            # False를 전파해 다음 기동에 재시도한다.
            if not self._ensure_columns(
                "runs",
                {"origin": "TEXT NOT NULL DEFAULT ''", "created_by": "TEXT NOT NULL DEFAULT ''"},
            ):
                return False
        if not self._ensure_columns("runtime_sessions", {"created_by": "TEXT NOT NULL DEFAULT ''"}):
            return False
        return True

    def _migrate_runtime_creator(self) -> bool:
        """기존 런타임 행의 생성자는 알 수 없으므로 빈 값으로 유지한다."""
        return self._ensure_columns(
            "runs", {"created_by": "TEXT NOT NULL DEFAULT ''"}
        ) and self._ensure_columns("runtime_sessions", {"created_by": "TEXT NOT NULL DEFAULT ''"})

    def _migrate_runtime_message_retention(self) -> bool:
        """runtime_messages에 expires_at을 추가하고 기존 행을 created_at+보존일로 백필한다."""
        if "runtime_messages" not in self._existing_tables():
            return True
        if not self._ensure_columns("runtime_messages", {"expires_at": "TEXT"}):
            return False
        try:
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_runtime_messages_expires"
                " ON runtime_messages(expires_at)"
            )
            self._backfill_runtime_message_expiry()
        except Exception as e:
            logger.warning("runtime_messages retention migration failed: %s", e)
            return False
        return True

    def _backfill_runtime_message_expiry(self, batch: int = 500) -> None:
        """expires_at이 없는 기존 메시지를 배치로 채운다(멱등)."""
        days = int(getattr(self, "runtime_message_retention_days", 30))
        fallback_base = _now()
        while True:
            rows = self._conn.execute(
                "SELECT id,created_at FROM runtime_messages"
                " WHERE expires_at IS NULL ORDER BY id LIMIT ?",
                (batch,),
            ).fetchall()
            if not rows:
                return
            with self.tx() as c:
                for r in rows:
                    try:
                        base = _dt(str(r["created_at"] or ""))
                    except (TypeError, ValueError):
                        base = None
                    expires = (base or fallback_base) + timedelta(days=days)
                    c.execute(
                        "UPDATE runtime_messages SET expires_at=?"
                        " WHERE id=? AND expires_at IS NULL",
                        (_iso(expires), r["id"]),
                    )

    def _migrate_machine_owner(self) -> bool:
        """기존 머신은 소유자를 추정하지 않고 미지정으로 유지한다."""
        return self._ensure_columns("machines", {"owner_user_id": "TEXT NOT NULL DEFAULT ''"})

    def _migrate_conversation_vector_hash(self) -> bool:
        """벡터가 만들어진 시점의 턴 content_hash — 턴이 바뀌면 재임베딩 대상이 된다.

        PostgreSQL 전용(SQLite는 벡터 테이블이 없다). 기존 행은 빈 값이라
        다음 스캔에서 한 번 재임베딩된다."""
        if not self._pg:
            return True
        return self._ensure_columns(
            "conversation_turn_vectors", {"content_hash": "TEXT NOT NULL DEFAULT ''"}
        )

    def _migrate_session_search_metadata(self) -> bool:
        """검색용 세션 요약과 근거·원문 해시를 원문과 별도로 보관한다."""
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS agent_session_metadata ("
            " session_id TEXT PRIMARY KEY, organization_id TEXT NOT NULL,"
            " summary_text TEXT NOT NULL, topics_json TEXT NOT NULL DEFAULT '[]',"
            " evidence_json TEXT NOT NULL DEFAULT '[]', source_hashes_json TEXT NOT NULL,"
            " model TEXT NOT NULL, prompt_version TEXT NOT NULL,"
            " validation_status TEXT NOT NULL, created_at TEXT NOT NULL,"
            " updated_at TEXT NOT NULL)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_session_metadata_org"
            " ON agent_session_metadata(organization_id)"
        )
        return True

    def _migrate_runtime_run_agent(self) -> bool:
        """run이 실행할 에이전트 정의 id(SV08 라우팅). 기존 행은 빈 값 — 세션의 에이전트로 대체."""
        return self._ensure_columns("runs", {"runtime_agent_id": "TEXT NOT NULL DEFAULT ''"})

    def _migrate_run_reasoning_effort(self) -> bool:
        """run의 추론 강도(low|medium|high). 수집기가 관측한 값만 저장하며 기존 행은 NULL."""
        return self._ensure_columns("runs", {"reasoning_effort": "TEXT"})

    def _migrate_corpus_vectors(self) -> bool:
        """corpus_chunks를 pgvector로 확장한다(22번 D4·D9) — PostgreSQL 전용.

        `embedding_vec vector(1536)`·`embedding_model`을 추가하고, 기존 JSON 임베딩 중
        1536차원인 행만 값 변환한다(재임베딩 없음). 다른 차원·빈 값 행은 그대로 둔다.
        기존 `embedding` JSON 컬럼은 보존한다(SQLite 경로·되돌리기용). pgvector 확장이
        없으면 경고 후 False — 다음 기동에 재시도한다."""
        if not self._pg:
            return True
        if "corpus_chunks" not in self._existing_tables():
            return True
        try:
            self._conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        except Exception as e:
            logger.warning("corpus vector extension ensure failed: %s", e)
            return False
        if not self._ensure_columns(
            "corpus_chunks",
            {"embedding_vec": "vector(1536)", "embedding_model": "TEXT NOT NULL DEFAULT ''"},
        ):
            return False
        try:
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_corpus_chunks_hnsw"
                " ON corpus_chunks USING hnsw (embedding_vec vector_cosine_ops)"
            )
            return self._convert_corpus_embeddings()
        except Exception as e:
            logger.warning("corpus vector index/convert failed: %s", e)
            return False

    def _convert_corpus_embeddings(self, batch: int = 500) -> bool:
        """JSON 임베딩 → embedding_vec 값 변환(1536차원만, 멱등)."""
        import json

        converted = skipped = 0
        while True:
            rows = self._conn.execute(
                "SELECT id,embedding FROM corpus_chunks"
                " WHERE embedding<>'' AND embedding_vec IS NULL AND embedding_model=''"
                " ORDER BY id LIMIT ?",
                (batch,),
            ).fetchall()
            if not rows:
                break
            progressed = 0
            for r in rows:
                vec: list[float] = []
                model = ""
                try:
                    data = json.loads(r["embedding"])
                    model = str(data.get("model") or "") if isinstance(data, dict) else ""
                    raw = data.get("vector") if isinstance(data, dict) else data
                    vec = [float(x) for x in raw] if isinstance(raw, list) else []
                except (ValueError, TypeError):
                    vec = []
                if len(vec) == 1536:
                    literal = "[" + ",".join(repr(x) for x in vec) + "]"
                    self._conn.execute(
                        "UPDATE corpus_chunks SET embedding_vec=?::vector,"
                        "embedding_model=? WHERE id=?",
                        (literal, model or "unknown", r["id"]),
                    )
                    converted += 1
                    progressed += 1
                else:
                    skipped += 1
            if progressed == 0:
                break  # 남은 행은 변환 불가(차원 불일치) — 무한 루프 방지
        if converted or skipped:
            logger.info("corpus embeddings converted=%d not_convertible=%d", converted, skipped)
        return True

    def _migrate_runtime_observations(self) -> bool:
        return self._ensure_columns(
            "connectors", {"runtime_observations": "TEXT", "runtime_observed_at": "TEXT"}
        )

    def _migrate_agent_session_title(self) -> bool:
        return self._ensure_columns("agent_sessions", {"title": "TEXT NOT NULL DEFAULT ''"})

    def _migrate_session_title_backfill(self) -> bool:
        """title 컬럼 도입 전에 수집된 세션을 이벤트 payload의 최신 title로 채운다.

        제목이 비어 있는 세션만 대상이고, 이미 있는 제목은 덮어쓰지 않는다."""
        empty = {
            r["id"]
            for r in self._conn.execute("SELECT id FROM agent_sessions WHERE title=''").fetchall()
        }
        if not empty:
            return True
        titles: dict[str, str] = {}
        rows = self._conn.execute(
            "SELECT resolved_session_id AS sid, payload FROM events"
            " WHERE resolved_session_id<>'' AND payload LIKE '%\"title\"%'"
            " ORDER BY receive_cursor"
        ).fetchall()
        for r in rows:
            if r["sid"] not in empty:
                continue
            try:
                title = json.loads(r["payload"]).get("title")
            except (ValueError, TypeError, AttributeError):
                continue
            if isinstance(title, str) and title.strip():
                titles[r["sid"]] = title.strip()[:200]
        with self.tx():
            for sid, title in titles.items():
                self._conn.execute(
                    "UPDATE agent_sessions SET title=? WHERE id=? AND title=''", (title, sid)
                )
        logger.info("session titles backfilled from events: %d", len(titles))
        return True

    def _migrate_usage_response_model(self) -> bool:
        return self._ensure_columns("usage_records", {"response_model": "TEXT"})

    def _migrate_user_role(self) -> bool:
        """users.role — 전역 사용자 역할(admin/lead/member).

        신규 DB는 SCHEMA가 기본값 'member'로 만든다. 기존 DB에는 컬럼을 보강하고,
        컬럼이 새로 생긴 경우에만 운영자 이메일을 admin으로 백필한다. 이미 컬럼이
        있어 값이 지정돼 있으면(스키마 복원·부분 배포 재시작) 역할을 보존한다."""
        try:
            if self._pg:
                rows = self._conn.execute(
                    "SELECT column_name FROM information_schema.columns"
                    " WHERE table_name='users' AND table_schema=current_schema()"
                ).fetchall()
                had_role = any(r["column_name"] == "role" for r in rows)
            else:
                rows = self._conn.execute("PRAGMA table_info(users)").fetchall()
                had_role = any(r["name"] == "role" for r in rows)
        except Exception as e:
            logger.warning("users role column check failed: %s", e)
            return False
        if not self._ensure_columns("users", {"role": "TEXT NOT NULL DEFAULT 'member'"}):
            return False
        if had_role:
            return True
        try:
            with self.tx() as c:
                c.execute(
                    "UPDATE users SET role='admin'"
                    " WHERE lower(email)='dokaeby@gmail.com' AND role='member'"
                )
        except Exception as e:
            logger.warning("users role backfill failed: %s", e)
            return False
        return True

    # 1209-SV02 — 대화 턴 원문 저장. 방언 공통 DDL(TEXT/INTEGER)이라 SQLite·PG 모두
    # 이 스텝으로 만든다. 도구 실행 결과는 저장하지 않는다.
    _CONVERSATION_DDL: tuple[str, ...] = (
        """CREATE TABLE IF NOT EXISTS conversation_turns (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  agent_session_id TEXT NOT NULL,
  connector_id TEXT NOT NULL,
  turn_key TEXT NOT NULL,
  turn_no INTEGER NOT NULL,
  user_text TEXT NOT NULL DEFAULT '',
  commentary_text TEXT NOT NULL DEFAULT '',
  final_answer_text TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'complete',
  content_hash TEXT NOT NULL,
  extractor_version TEXT NOT NULL DEFAULT '',
  occurred_at TEXT NOT NULL DEFAULT '',
  parent_external_session_id TEXT NOT NULL DEFAULT '',
  branch_turn_no INTEGER,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  UNIQUE(agent_session_id, turn_key)
)""",
        "CREATE INDEX IF NOT EXISTS idx_conv_turns_org"
        " ON conversation_turns(organization_id, updated_at)",
        "CREATE INDEX IF NOT EXISTS idx_conv_turns_session"
        " ON conversation_turns(agent_session_id, turn_no)",
        "CREATE INDEX IF NOT EXISTS idx_conv_turns_expires ON conversation_turns(expires_at)",
    )

    def _migrate_conversation_turns(self) -> bool:
        try:
            for stmt in self._CONVERSATION_DDL:
                self._conn.execute(stmt)
        except Exception as e:
            logger.warning("conversation_turns ensure failed: %s", e)
            return False
        return True

    def _migrate_conversation_vectors(self) -> bool:
        """PostgreSQL 전용 — pgvector 확장과 벡터 파생 테이블.

        원문 테이블이 기준이고 벡터는 파생이다. 확장이 없는 PG(기본 이미지)나
        권한 부족이면 경고만 남기고 False — 원문 저장은 영향받지 않으며
        다음 기동에 재시도한다. SQLite는 벡터 검색을 지원하지 않는다."""
        if not self._pg:
            return True
        try:
            self._conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS conversation_turn_vectors ("
                " turn_id TEXT NOT NULL,"
                " model TEXT NOT NULL,"
                " dimensions INTEGER NOT NULL,"
                " embedding vector(1536) NOT NULL,"
                " created_at TEXT NOT NULL,"
                " PRIMARY KEY (turn_id, model))"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_conv_vectors_hnsw"
                " ON conversation_turn_vectors USING hnsw (embedding vector_cosine_ops)"
            )
        except Exception as e:
            logger.warning("conversation vector tables ensure failed: %s", e)
            return False
        return True

    # spec 014 — Run별 최신 작업 목록 투영. TEXT/INTEGER만 쓰는 방언 공통 DDL.
    # SCHEMA/SCHEMA_PG와 동일 정의이며 additive라 롤백 스크립트는 두지 않는다.
    _RUN_TASK_STATES_DDL: tuple[str, ...] = (
        """CREATE TABLE IF NOT EXISTS run_task_states (
  run_id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  agent_vocab TEXT NOT NULL DEFAULT '',
  fingerprint TEXT NOT NULL DEFAULT '',
  phases_json TEXT NOT NULL DEFAULT '[]',
  truncated INTEGER NOT NULL DEFAULT 0,
  task_total INTEGER NOT NULL DEFAULT 0,
  task_done INTEGER NOT NULL DEFAULT 0,
  occurred_at TEXT NOT NULL DEFAULT '',
  source_observed_at TEXT NOT NULL DEFAULT '',
  last_event_id TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL,
  created_at TEXT NOT NULL
)""",
        "CREATE INDEX IF NOT EXISTS idx_run_task_states_org"
        " ON run_task_states(organization_id, updated_at)",
    )

    def _migrate_run_task_states(self) -> bool:
        """spec 014 — run_task_states 테이블·조직 인덱스 보장."""
        try:
            for stmt in self._RUN_TASK_STATES_DDL:
                self._conn.execute(stmt)
        except Exception as e:
            logger.warning("run_task_states ensure failed: %s", e)
            return False
        return True

    def _migrate_task_snapshot_reproject(self) -> bool:
        """spec 014 T028 — events의 task_snapshot 이력으로 투영 1회 재구축.

        data-model §버전 스큐: 구 서버는 type을 자유 문자열로 저장하므로
        payload가 events에 보존된다. 서버 업그레이드 시 이 스텝이 occurred_at
        순 replay로 영구 공백을 방지한다. 신규 DB는 이벤트가 없어 no-op."""
        try:
            stats = self.reproject_task_states()
        except Exception as e:
            logger.warning("task_snapshot reproject failed: %s", e)
            return False
        if stats["scanned"]:
            logger.info(
                "task_snapshot reproject scanned=%d projected=%d skipped=%d",
                stats["scanned"],
                stats["projected"],
                stats["skipped"],
            )
        return True

    # PG-only like v16: fresh databases also get this through the migration runner.
    # The legacy table is neither altered nor copied by this DDL.
    _CONVERSATION_VECTOR_VERSIONS_DDL: tuple[str, ...] = (
        "CREATE TABLE IF NOT EXISTS conversation_turn_vector_versions ("
        " turn_id TEXT NOT NULL REFERENCES conversation_turns(id) ON DELETE CASCADE,"
        " model TEXT NOT NULL,"
        " preprocess_version TEXT NOT NULL CHECK (preprocess_version='format-v1'),"
        " input_hash TEXT NOT NULL CHECK (length(input_hash)=64),"
        " content_hash TEXT NOT NULL,"
        " dimensions INTEGER NOT NULL CHECK (dimensions=1536),"
        " embedding vector(1536) NOT NULL,"
        " created_at TEXT NOT NULL,"
        " PRIMARY KEY (turn_id,model,preprocess_version))",
        "CREATE INDEX IF NOT EXISTS idx_conv_vector_versions_hnsw"
        " ON conversation_turn_vector_versions USING hnsw (embedding vector_cosine_ops)",
        "CREATE INDEX IF NOT EXISTS idx_conv_vector_versions_model"
        " ON conversation_turn_vector_versions(model,preprocess_version)",
    )

    def _migrate_conversation_vector_versions(self) -> bool:
        if not self._pg:
            return True
        try:
            # Missing pgvector or a failed statement rolls back the whole step.
            # v16 already manages the extension; do not install it here.
            with self.tx() as c:
                for stmt in self._CONVERSATION_VECTOR_VERSIONS_DDL:
                    c.execute(stmt)
        except Exception as e:
            logger.warning("conversation vector versions ensure failed: %s", type(e).__name__)
            return False
        return True

    # develop 병합 후 확정된 번호 — 병합 전(17 runtime_creator·18 machine_owner·19 hash)이나
    # 번호가 뒤섞인 장부를 이 표로 맞춘다. 스킵 판단은 name 기준이라 실행에는 영향이 없고
    # version PK 충돌로 새 기록이 실패하지 않게 하는 정리다.
    _CONVERSATION_SEARCH_CHUNKS_DDL: tuple[str, ...] = (
        "CREATE EXTENSION IF NOT EXISTS pg_trgm",
        "CREATE TABLE IF NOT EXISTS conversation_search_chunks ("
        " turn_id TEXT NOT NULL REFERENCES conversation_turns(id) ON DELETE CASCADE,"
        " model TEXT NOT NULL,chunk_version TEXT NOT NULL,content_hash TEXT NOT NULL,"
        " chunk_index INTEGER NOT NULL CHECK(chunk_index>=0),"
        " chunk_count INTEGER NOT NULL CHECK(chunk_count>0),"
        " start_char INTEGER NOT NULL CHECK(start_char>=0),"
        " end_char INTEGER NOT NULL CHECK(end_char>start_char),"
        " chunk_text TEXT NOT NULL,input_hash TEXT NOT NULL CHECK(length(input_hash)=64),"
        " embedding vector(1536) NOT NULL,created_at TEXT NOT NULL,"
        " PRIMARY KEY(turn_id,model,chunk_version,content_hash,chunk_index),"
        " CHECK(chunk_index<chunk_count),CHECK(end_char-start_char=char_length(chunk_text)))",
        "CREATE INDEX IF NOT EXISTS idx_conv_chunks_hnsw ON conversation_search_chunks"
        " USING hnsw(embedding vector_cosine_ops)",
        "CREATE INDEX IF NOT EXISTS idx_conv_chunks_trgm ON conversation_search_chunks"
        " USING gin(chunk_text gin_trgm_ops)",
        "CREATE INDEX IF NOT EXISTS idx_conv_chunks_source ON conversation_search_chunks"
        " (turn_id,model,chunk_version,content_hash)",
    )

    def _migrate_conversation_search_chunks(self) -> bool:
        if not self._pg:
            return True
        try:
            with self.tx() as c:
                for stmt in self._CONVERSATION_SEARCH_CHUNKS_DDL:
                    c.execute(stmt)
        except Exception as e:
            logger.warning("conversation search chunks failed: %s", type(e).__name__)
            return False
        return True

    def _migrate_search_prewarm(self) -> bool:
        """pg_prewarm 확장 — 데모 워커가 대화 검색 색인을 DB 메모리에 미리 올린다(1213-LG28
        D01-A). 표·자료는 바꾸지 않는다. 권한이 없어 실패하면 기동을 막지 않고 다음 기동에
        다시 시도한다(검색은 예열 없이 그대로 동작)."""
        if not self._pg:
            return True
        try:
            with self.tx() as c:
                c.execute("CREATE EXTENSION IF NOT EXISTS pg_prewarm")
        except Exception as e:
            logger.warning("pg_prewarm extension failed: %s", type(e).__name__)
            return False
        return True

    _MIGRATION_NUMBERS = {
        "skill_package_identity": 17,
        "user_role": 18,
        "runtime_creator": 19,
        "machine_owner": 20,
        "conversation_vector_hash": 21,
        # skill_inspection은 22로 기록된 legacy 장부가 있다(당시 할당 번호) —
        # 이후 corpus_vectors가 22에 들어오면서 UNIQUE 충돌 경고가 매 기동
        # 반복됐다. 26으로 옮겨 정리한다.
        "skill_inspection": 26,
        "corpus_vectors": 22,
        "runtime_run_agent": 23,
        "conversation_vector_versions": 33,
        "skill_license_lookup": 34,
        "conversation_search_chunks": 35,
    }

    def _renumber_conversation_vector_versions_migration(self) -> None:
        """Move the legacy vector ledger atomically; stop startup on ambiguity.

        Unlike optional historical bookkeeping, a failed move would leave v29
        occupied when the connector migration runs. Never continue in that case.
        The caller holds the Store migration lock; no vector rows are touched.
        """
        self._ensure_migrations_table()
        name = "conversation_vector_versions"
        with self.tx() as c:
            rows = c.execute(
                "SELECT version,name,applied_at FROM schema_migrations WHERE name=? OR version=33",
                (name,),
            ).fetchall()
            vectors = [r for r in rows if r["name"] == name]
            if len(vectors) > 1:
                raise RuntimeError("duplicate conversation vector migration ledger")
            if any(int(r["version"]) == 33 and r["name"] != name for r in rows):
                raise RuntimeError("migration version 33 is occupied")
            if not vectors or int(vectors[0]["version"]) == 33:
                return
            if int(vectors[0]["version"]) not in (28, 29):
                raise RuntimeError("unexpected conversation vector migration version")
            c.execute(
                "UPDATE schema_migrations SET version=33 WHERE name=? AND version=?",
                (name, int(vectors[0]["version"])),
            )

    def _renumber_pre_merge_runtime_migrations(self) -> None:
        """장부에서 위 이름의 행 번호가 다르면 삭제 후 올바른 번호로 다시 넣는다(적용 시각 유지).
        대상 이름이 아닌 행은 건드리지 않는다. 해당 행이 없으면 아무 일도 하지 않는다."""
        # Fail before later schema steps if the vector ledger cannot be moved.
        self._renumber_conversation_vector_versions_migration()
        try:
            self._ensure_migrations_table()
            names = list(self._MIGRATION_NUMBERS)
            marks = ",".join("?" * len(names))
            rows = self._conn.execute(
                f"SELECT version,name,applied_at FROM schema_migrations WHERE name IN ({marks})",  # noqa: S608
                tuple(names),
            ).fetchall()
            wrong = [r for r in rows if int(r["version"]) != self._MIGRATION_NUMBERS[r["name"]]]
            if not wrong:
                return
            with self.tx() as c:
                for r in wrong:
                    c.execute("DELETE FROM schema_migrations WHERE name=?", (r["name"],))
                for r in wrong:
                    c.execute(
                        "INSERT INTO schema_migrations(version,name,applied_at) VALUES(?,?,?)",
                        (self._MIGRATION_NUMBERS[r["name"]], r["name"], r["applied_at"]),
                    )
        except Exception as e:
            logger.warning("migration ledger renumber failed: %s", e)

    def _renumber_legacy_user_role_migration(self) -> None:
        """로컬 v17 user_role 장부를 v18로 옮겨 원격 v17과의 충돌을 해소한다."""
        try:
            self._ensure_migrations_table()
            row = self._conn.execute(
                "SELECT 1 FROM schema_migrations WHERE version=17 AND name='user_role'"
            ).fetchone()
            if row is None:
                return
            with self.tx() as c:
                c.execute(
                    "UPDATE schema_migrations SET version=18 WHERE version=17 AND name='user_role'"
                )
        except Exception as e:
            logger.warning("legacy user_role migration renumber failed: %s", e)

    # ---- schema_migrations 버전 bookkeeping ----
    # 실제 업그레이드 메커니즘은 여전히 각 _migrate_*의 멱등 ALTER이다.
    # schema_migrations 테이블은 "어느 스텝이 적용됐는지"를 ops 가시성
    # 목적으로 기록하는 장부다.
    #
    # 스킵 규칙: 순수 _ensure_columns 스텝(every_boot=False)은 기록된
    # name이면 건너뛴다. 데이터 보정·dedupe·재시도 의미가 있는 스텝은
    # every_boot=True로 매 기동 실행한다. jobMate와 동일 규칙.
    def _ensure_migrations_table(self) -> None:
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
        )

    def schema_migrations(self) -> list[dict[str, Any]]:
        """적용된 마이그레이션 목록(version 순) — 운영 점검용."""
        try:
            rows = self._conn.execute(
                "SELECT version, name, applied_at FROM schema_migrations ORDER BY version"
            ).fetchall()
        except Exception:
            return []
        return [dict(r) for r in rows]

    def _migrate_local_korean_translations(self) -> bool:
        """local_skill_korean_content에 description_en/description_zh 보강 (korean-details-2).

        생성 작업 1회가 ko/en/zh 설명을 함께 만든다 — 기존 행은 빈 문자열
        기본값으로 남고 config_version 갱신으로 재생성 대상이 된다. additive만."""
        return self._ensure_columns(
            "local_skill_korean_content",
            {
                "description_en": "TEXT NOT NULL DEFAULT ''",
                "description_zh": "TEXT NOT NULL DEFAULT ''",
            },
        )

    def _migration_applied(self, name: str) -> bool:
        row = self._conn.execute("SELECT 1 FROM schema_migrations WHERE name=?", (name,)).fetchone()
        return row is not None

    def _record_migration(self, version: int, name: str) -> None:
        try:
            # tx() 필수 — bare INSERT는 sqlite3 암시 트랜잭션을 열어둔 채
            # 커밋되지 않아 다른 스레드의 쓰기를 database is locked로 막는다.
            with self.tx() as c:
                c.execute(
                    "INSERT INTO schema_migrations(version, name, applied_at) VALUES(?,?,?)",
                    (version, name, _iso(_now())),
                )
        except Exception as e:
            # 중복 version/name은 bookkeeping 손상일 뿐 마이그레이션
            # 자체는 이미 적용됐다 — 기동을 막지 않고 경고만 남긴다.
            logger.warning("migration record failed (%s): %s", name, e)

    def _run_migration(self, version: int, name: str, fn: Any, *, every_boot: bool = False) -> None:
        """fn()을 실행하고 성공 시 schema_migrations에 기록한다.

        name이 이미 기록돼 있고 every_boot=False면 fn을 건너뛴다 —
        순수 _ensure_columns 스텝처럼 부작용 없는 멱등 검사만 해당한다.
        every_boot=True인 스텝(데이터 보정·dedupe·재시도 의미가 있는
        마이그레이션)은 기록 여부와 무관하게 매 기동 실행한다. bookkeeping
        테이블/조회가 실패해도 fn은 실행한다 — 장부는 관측 수단이지
        업그레이드 경로의 필수 조건이 아니다. fn이 예외를 던지면 기록하지
        않고 그대로 전파한다(기존 동작 유지 — 다음 기동에 재시도).
        fn이 False를 반환하면 "이번 기동에 적용 못 함"으로 보고 기록하지
        않는다 — 다음 기동에 재시도된다(예: 백필 미완료)."""
        applied = False
        try:
            self._ensure_migrations_table()
            applied = self._migration_applied(name)
        except Exception as e:
            logger.warning("migration bookkeeping check failed, running %s: %s", name, e)
        if applied and not every_boot:
            return
        if fn() is False:
            return
        if applied:
            return
        try:
            self._ensure_migrations_table()
            self._record_migration(version, name)
        except Exception as e:
            logger.warning("migration %s record failed: %s", name, e)
