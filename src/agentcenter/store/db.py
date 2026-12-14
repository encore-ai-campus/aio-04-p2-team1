"""SQLite/PostgreSQL 저장소 — foundation 테이블 조합.

스토어 계층 구성 (jobMate store/db.py 패턴 이식):
- schema_sqlite.py / schema_pg.py — 신규 DB용 CREATE TABLE 스키마
- pg_dialect.py — SQLite 방언 → PostgreSQL 변환 + 연결 래퍼
- migrations.py — 기존 DB 컬럼/인덱스 보강 (MigrationStoreMixin)
- identity.py / platform.py — foundation 도메인 mixin
- 이 파일 — Store 클래스 조합 + 커넥션/트랜잭션 생명주기
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import psycopg

from ..services.usage_hud.store_mixins import UsageHudStoreMixin
from .catalog import CatalogStoreMixin
from .catalog_domain import CatalogDomainStoreMixin
from .collector_config import CollectorConfigStoreMixin
from .conflict_domain import ConflictDomainStoreMixin
from .connector_status import ConnectorStatusStoreMixin
from .conversations import ConversationsMixin
from .identity import IdentityStoreMixin
from .migrations import MigrationStoreMixin
from .observability import ObservabilityStoreMixin
from .operations_domain import OperationsDomainStoreMixin
from .pg_dialect import _is_pg_dsn, _PGConn
from .pg_dialect import _pg_translate as _pg_translate
from .platform import PlatformStoreMixin
from .queue import QueueStoreMixin
from .radar import RadarStoreMixin
from .runtime_domain import RuntimeDomainStoreMixin
from .schema_pg import SCHEMA_PG
from .schema_sqlite import SCHEMA
from .skill_actions import SkillActionsStoreMixin
from .skill_inventory import SkillInventoryStoreMixin
from .skill_upstream import SkillUpstreamStoreMixin

logger = logging.getLogger("agentcenter.store")


class StoreClosedError(RuntimeError):
    """Store.close() 이후 커넥션 접근 — shutdown/teardown 경로에서
    daemon worker thread가 조용히 종료할 수 있게 RuntimeError와 구분한다."""


class Store(
    MigrationStoreMixin,
    IdentityStoreMixin,
    PlatformStoreMixin,
    QueueStoreMixin,
    CatalogStoreMixin,
    CatalogDomainStoreMixin,
    OperationsDomainStoreMixin,
    ObservabilityStoreMixin,
    ConflictDomainStoreMixin,
    RadarStoreMixin,
    SkillActionsStoreMixin,
    CollectorConfigStoreMixin,
    ConnectorStatusStoreMixin,
    SkillInventoryStoreMixin,
    SkillUpstreamStoreMixin,
    UsageHudStoreMixin,
    RuntimeDomainStoreMixin,
    ConversationsMixin,
):
    """동기 store. path가 postgres(ql):// DSN이면 PostgreSQL, 아니면 SQLite 파일."""

    def __init__(self, path: str | Path, *, runtime_message_retention_days: int = 30) -> None:
        dsn = str(path)
        self.runtime_message_retention_days = int(runtime_message_retention_days)
        self._pg = _is_pg_dsn(dsn)
        self._integrity_errors: tuple[type[Exception], ...] = (
            (psycopg.errors.IntegrityError,) if self._pg else (sqlite3.IntegrityError,)
        )
        # RLock — tx() 안에서 다른 store 메서드(각자 tx()를 잡는)를 호출하는
        # 중첩 경로가 생겨도 같은 스레드면 재진입 가능해야 한다(비재진입 Lock은
        # 자기 데드락). PG/SQLite 모두 tx 직렬화 의미는 동일하다.
        self._lock = threading.RLock()
        self._local = threading.local()
        # thread ident -> conn. 죽은 스레드의 연결은 다음 생성 시 회수한다 —
        # 목록에 강한 참조를 계속 쌓으면 데몬 스레드 종료 후에도 연결이
        # 해제되지 않아 FD가 고갈된다.
        self._sqlite_conns: dict[int, Any] = {}
        self._closed = False
        if self._pg:
            self._pg_conn = _PGConn(dsn)
        else:
            self._path = Path(path)
            # ":memory:"는 파일이 아니므로 부모 디렉터리 생성을 건너뛴다.
            if str(self._path) != ":memory:":
                self._path.parent.mkdir(parents=True, exist_ok=True)
        # 멀티 PG 인스턴스가 같은 DDL(스키마+마이그레이션)을 동시에
        # 실행하는 경합을 advisory lock으로 직렬화한다. SQLite는
        # 단일 라이터 파일 잠금으로 충분하다.
        # session-level lock은 _PGConn의 자동 재접속(죽은 연결 교체)과
        # 함께 조용히 유실된다 — 잠금+해제를 재접속하지 않는 전용
        # 커넥션에서 수행해 DDL 구간 내내 락을 보장한다. 프로세스 크래시
        # 시에도 연결 종료와 함께 자동 해제된다.
        _pg_lock_conn: Any = None
        if self._pg:
            _pg_lock_conn = psycopg.connect(dsn, autocommit=True, connect_timeout=15)
            try:
                _pg_lock_conn.execute(
                    "SELECT pg_advisory_lock(hashtext('agentcenter_store_migrations'))"
                )
            except Exception:
                _pg_lock_conn.close()
                raise
        try:
            self._ensure_pre_schema_columns()
            if self._pg:
                for stmt in SCHEMA_PG.split(";"):
                    if stmt.strip():
                        self._conn.execute(stmt)
            else:
                # CPython #118172: shared statement caches can mix concurrent query results.
                with self._conn:
                    self._conn.executescript(SCHEMA)
            self._apply_schema_migrations()
        finally:
            if _pg_lock_conn is not None:
                try:
                    row = _pg_lock_conn.execute(
                        "SELECT pg_advisory_unlock(hashtext('agentcenter_store_migrations'))"
                    ).fetchone()
                    # False면 이 세션이 락을 쥐고 있지 않다는 뜻 — 전용
                    # 커넥션은 자동 재접속하지 않으므로 발생하면 비정상.
                    # 이후 DDL이 잠금 없이 실행됐을 수 있으니 크게 남긴다.
                    if row is None or not row[0]:
                        logger.critical("pg migration advisory lock was not held at unlock")
                except Exception as e:
                    logger.warning("pg migration advisory unlock failed: %s", e)
                finally:
                    try:
                        _pg_lock_conn.close()
                    except Exception as e:
                        logger.debug("pg migration lock conn close failed: %s", e)
        # DSN/경로 원문은 자격증명을 포함할 수 있으므로 백엔드 종류만 기록한다
        logger.info("store opened backend=%s", "postgresql" if self._pg else "sqlite")

    def _apply_schema_migrations(self) -> None:
        """스키마 보강 마이그레이션 순차 실행 — PG advisory lock 안에서만
        호출된다(인스턴스 간 DDL 경합 방지). 각 스텝은 schema_migrations
        버전 테이블에 이름으로 기록된다.

        spec 002~004의 도메인 테이블(sources~command_write_authorizations,
        conflict_checks~merge_proposals)은 SCHEMA/SCHEMA_PG의
        CREATE TABLE IF NOT EXISTS로 기존 DB에도 매 기동 자동 생성된다 —
        컬럼 ALTER 보강이 필요한 스키마 변경이 아니므로 별도
        _run_migration 스텝은 등록하지 않는다(T002). 기존 행의 컬럼/
        인덱스 보강이 필요해지면 여기에 _run_migration을 추가한다."""
        self._run_migration(
            1,
            "observability_sequence_bigint",
            self._migrate_observability_sequence_bigint,
        )
        self._run_migration(
            2,
            "skill_actions_queue_guards",
            self._migrate_skill_actions_queue_guards,
        )
        self._run_migration(
            3,
            "collector_foundation",
            self._migrate_collector_foundation,
        )
        self._run_migration(
            4,
            "skill_inventory",
            self._migrate_skill_inventory,
        )
        self._run_migration(
            5,
            "usage_hud",
            self._migrate_usage_hud,
        )
        self._run_migration(
            6,
            "machine_fingerprint",
            self._migrate_machine_fingerprint,
        )
        self._run_migration(
            7,
            "machine_fingerprint_uidx",
            self._migrate_machine_fingerprint_uidx,
        )
        self._run_migration(
            8,
            "asset_version_embedding",
            self._migrate_asset_version_embedding,
        )
        self._run_migration(9, "runtime_observations", self._migrate_runtime_observations)
        self._run_migration(10, "agent_session_title", self._migrate_agent_session_title)
        self._run_migration(11, "usage_response_model", self._migrate_usage_response_model)
        self._run_migration(12, "agent_runtime", self._migrate_agent_runtime)
        self._run_migration(13, "runtime_checkpoints", self._migrate_runtime_checkpoints)
        self._run_migration(14, "runtime_feedback", self._migrate_runtime_feedback)
        self._run_migration(15, "conversation_turns", self._migrate_conversation_turns)
        self._run_migration(16, "conversation_vectors", self._migrate_conversation_vectors)
        self._renumber_pre_merge_runtime_migrations()
        self._renumber_legacy_user_role_migration()
        self._run_migration(17, "skill_package_identity", self._migrate_skill_package_identity)
        self._run_migration(18, "user_role", self._migrate_user_role)
        self._run_migration(19, "runtime_creator", self._migrate_runtime_creator)
        self._run_migration(20, "machine_owner", self._migrate_machine_owner)
        self._run_migration(
            21, "conversation_vector_hash", self._migrate_conversation_vector_hash
        )
        self._run_migration(22, "corpus_vectors", self._migrate_corpus_vectors)
        self._run_migration(23, "runtime_run_agent", self._migrate_runtime_run_agent)
        self._run_migration(24, "run_reasoning_effort", self._migrate_run_reasoning_effort)
        self._run_migration(25, "session_search_metadata", self._migrate_session_search_metadata)
        self._run_migration(26, "skill_inspection", self._migrate_skill_inspection)
        self._run_migration(27, "session_title_backfill", self._migrate_session_title_backfill)
        self._run_migration(
            28, "local_korean_translations", self._migrate_local_korean_translations
        )
        self._run_migration(
            29, "connector_reported_fingerprint", self._migrate_connector_reported_fingerprint
        )
        self._run_migration(30, "run_task_states", self._migrate_run_task_states)
        self._run_migration(
            31, "task_snapshot_reproject", self._migrate_task_snapshot_reproject
        )
        self._run_migration(32, "skill_license", self._migrate_skill_license)
        self._run_migration(
            33, "conversation_vector_versions", self._migrate_conversation_vector_versions
        )
        self._run_migration(34, "skill_license_lookup", self._migrate_skill_license_lookup)
        self._run_migration(
            35, "conversation_search_chunks", self._migrate_conversation_search_chunks
        )
        self._run_migration(36, "search_prewarm_extension", self._migrate_search_prewarm)
        self._run_migration(37, "skill_upstream", self._migrate_skill_upstream)
        self._run_migration(38, "machine_retirement", self._migrate_machine_retirement)
        self._run_migration(
            39,
            "runtime_message_retention",
            self._migrate_runtime_message_retention,
            every_boot=True,
        )

    @property
    def _conn(self) -> Any:
        """스레드별 커넥션.

        요청 스레드와 백그라운드 스레드가 같은 sqlite3.Connection을
        동시에 쓰면 간헐적 segfault이 나므로(CPython sqlite3는 연결 단위
        스레드 안전이 없다) 스레드마다 연결을 하나씩 둔다. WAL + busy_timeout으로
        읽기/쓰기 동시성을 확보한다."""
        if self._closed:
            raise StoreClosedError("store is closed")
        if self._pg:
            return self._pg_conn
        conn = getattr(self._local, "conn", None)
        if conn is None:
            live = {t.ident for t in threading.enumerate() if t.ident is not None}
            # 죽은 스레드의 ident는 새 스레드에 재사용될 수 있다 — 스냅샷한
            # (ident, conn) 쌍을 닫되, dict 엔트리가 다른 conn으로 교체됐다면
            # pop하지 않는다(새 스레드의 살아있는 conn을 닫는 사고 방지).
            stale = [(i, c) for i, c in self._sqlite_conns.items() if i not in live]
            for ident, stale_conn in stale:
                if self._sqlite_conns.get(ident) is stale_conn:
                    self._sqlite_conns.pop(ident, None)
                try:
                    stale_conn.close()
                except Exception as e:
                    logger.debug("reaped sqlite conn close failed: %s", e)
            conn = sqlite3.connect(
                str(self._path),
                check_same_thread=False,
                timeout=30,
                cached_statements=0,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=30000")
            # foreign_keys는 연결 단위 PRAGMA — 스키마 초기화 스크립트의
            # PRAGMA는 최초 연결에만 적용되므로 스레드별 신규 연결마다
            # 다시 켜야 한다(트랜잭션 안에서는 변경 불가 — connect 직후 설정).
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA journal_mode=WAL")
            self._local.conn = conn
            self._sqlite_conns[threading.get_ident()] = conn
        return conn

    def close(self) -> None:
        """호출 스레드의 커넥션만 닫는다.

        다른 스레드의 커넥션을 여기서 닫으면 사용 중인 연결을 닫아
        문제가 나므로 각 스레드는 자기 커넥션을 쓰는 동안 살아 있고,
        프로세스 종료 시 함께 회수된다. 새 커넥션 생성은 _closed 플래그로 차단한다."""
        self._closed = True
        if self._pg:
            self._pg_conn.close()
            return
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            self._local.conn = None
            self._sqlite_conns.pop(threading.get_ident(), None)
            try:
                conn.close()
            except Exception as e:
                logger.debug("sqlite conn close failed: %s", e)

    @contextmanager
    def tx(self, *, immediate: bool = False) -> Iterator[Any]:
        """immediate=True면 SQLite 최외곽 트랜잭션을 BEGIN IMMEDIATE로 열어
        쓰기 잠금을 즉시 잡는다 — SELECT~INSERT check-then-act(멱등 레코드
        조회)가 deferred BEGIN이면 프로세스 간에 같은 행을 읽고 중복이
        생길 수 있다. 중첩 tx(세이브포인트)와 PG 경로에는 적용되지 않는다 —
        PG는 호출자가 별도 직렬화 수단(예: advisory lock)을 둔다."""
        with self._lock:
            if self._pg:
                # _PGConn이 중첩 tx를 savepoint로 처리한다.
                with self._conn:
                    yield self._conn
                return
            # SQLite는 중첩 `with conn`의 __exit__가 바깥 트랜잭션을 조기
            # 커밋하는 잠재 위험이 있다 — 스레드별 depth를 추적해 최외곽만
            # commit/rollback하고 안쪽 tx는 SAVEPOINT로 분리한다(PG
            # _PGConn의 psycopg transaction() savepoint와 동일 의미:
            # 안쪽 예외는 안쪽 작업만 롤백하고 호출자가 잡아도 바깥 tx는 유지).
            depth = getattr(self._local, "tx_depth", 0)
            conn = self._conn
            if depth > 0:
                # SAVEPOINT는 트랜잭션 밖에서 RELEASE되면 자동 커밋되므로
                # (최외곽 tx가 아직 쓰기 전이면 in_transaction=False일 수
                # 있다) 명시 BEGIN으로 바깥 트랜잭션을 먼저 연다.
                if not conn.in_transaction:
                    conn.execute("BEGIN")
                seq = getattr(self._local, "sp_seq", 0) + 1
                self._local.sp_seq = seq
                # 스레드 ident를 포함 — ident 재사용·스레드 로컬 seq 초기화와
                # 무관하게 동일 커넥션에서 이름이 겹치지 않게 한다.
                sp = f"sp_tx_{threading.get_ident()}_{seq}"
                self._local.tx_depth = depth + 1
                sp_open = False
                try:
                    if not conn.in_transaction:
                        conn.execute("BEGIN")
                    conn.execute(f"SAVEPOINT {sp}")
                    sp_open = True
                    yield conn
                except BaseException:
                    if sp_open:
                        try:
                            conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                        except Exception as rb_err:
                            logger.warning("sqlite savepoint rollback failed: %s", rb_err)
                    raise
                finally:
                    if sp_open:
                        try:
                            conn.execute(f"RELEASE SAVEPOINT {sp}")
                        except Exception as e:
                            logger.warning("sqlite savepoint release failed: %s", e)
                    self._local.tx_depth = depth
                return
            self._local.tx_depth = 1
            try:
                with conn:
                    # 안쪽 tx()의 SAVEPOINT가 트랜잭션 밖에서 RELEASE돼
                    # 조기 커밋되는 것을 막기 위해 최외곽에서 명시적으로 연다.
                    if not conn.in_transaction:
                        conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
                    yield conn
            finally:
                self._local.tx_depth = 0

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        """check-then-act 구간을 프로세스 내에서 직렬화한다.

        마지막 admin 삭제/강등처럼 "조건 확인 → 변경"이 원자적이어야 하는
        경로에서 사용 — 각 store 메서드의 개별 tx()는 호출 사이에 락을
        놓으므로, 여러 호출을 하나의 임계구역으로 묶을 때 이 컨텍스트를 쓴다.
        멀티 인스턴스 배포에서는 인스턴스 간 경합이 남는다(한계로 문서화)."""
        with self._lock:
            yield
