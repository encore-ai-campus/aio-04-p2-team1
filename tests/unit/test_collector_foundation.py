"""spec 009 Phase 2 foundation 단위 테스트 — collector_configs 테이블,
connectors 상태 컬럼 3종, connector_enrollments.machine_id NULL 허용,
store 믹스인 왕복, CollectorEngine.run(stop_event) 스레드 안전성.
"""

from __future__ import annotations

import signal
import sqlite3
import threading
import time
from pathlib import Path

import pytest
from connector.collector_common import CollectorEngine

from agentcenter.store.db import Store


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "foundation.db")
    yield s
    s.close()


def _columns(conn: sqlite3.Connection, table: str) -> dict[str, int]:
    """PRAGMA table_info → {컬럼명: notnull 플래그}."""
    return {str(r[1]): int(r[3]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


# ---------- 스키마 (fresh DB) ----------


def test_fresh_schema_has_collector_configs(store: Store) -> None:
    cols = _columns(store._conn, "collector_configs")
    assert cols == {
        "organization_id": 0,
        "config_json": 1,
        "version": 1,
        "updated_by": 0,
        "updated_at": 1,
    }
    # PK 확인 — organization_id 단일 PK
    pk = store._conn.execute(
        "SELECT name FROM pragma_table_info('collector_configs') WHERE pk > 0"
    ).fetchall()
    assert [str(r["name"]) for r in pk] == ["organization_id"]


def test_fresh_schema_connectors_status_columns(store: Store) -> None:
    cols = _columns(store._conn, "connectors")
    for col in ("agent_version", "collector_status", "collector_status_at"):
        assert col in cols
        assert cols[col] == 0  # NULL 허용


def test_fresh_schema_enrollment_machine_id_nullable(store: Store) -> None:
    cols = _columns(store._conn, "connector_enrollments")
    assert cols["machine_id"] == 0
    # NULL machine_id 삽입이 실제로 허용되는지 확인
    store._conn.execute(
        "INSERT INTO connector_enrollments("
        "id,organization_id,machine_id,token_hash,expires_at,created_at)"
        " VALUES('e1','org1',NULL,'th1','2999-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00')"
    )
    store._conn.commit()


# ---------- store 믹스인 왕복 ----------


def test_collector_config_upsert_roundtrip(store: Store) -> None:
    assert store.get_collector_config("org1") is None

    row = store.upsert_collector_config(
        "org1", '{"poll_seconds": 30}', version=1, updated_by="user-1"
    )
    assert row["version"] == 1
    assert row["updated_by"] == "user-1"
    assert row["config_json"] == '{"poll_seconds": 30}'
    assert row["updated_at"]

    # 두 번째 upsert — 같은 org PK 덮어쓰기, version은 호출부가 올려 전달
    row2 = store.upsert_collector_config(
        "org1", '{"poll_seconds": 60}', version=2, updated_by="user-2"
    )
    assert row2["version"] == 2
    assert row2["config_json"] == '{"poll_seconds": 60}'

    got = store.get_collector_config("org1")
    assert got is not None
    assert got["version"] == 2
    assert got["updated_by"] == "user-2"
    # 다른 조직은 독립 행
    assert store.get_collector_config("org2") is None


def test_connector_status_roundtrip(store: Store) -> None:
    m = store.create_machine(organization_id="org1", name="mbp", os="macos")
    c1 = store.create_connector("org1", str(m["id"]), "hash-c1")
    c2 = store.create_connector("org1", str(m["id"]), "hash-c2")

    # 아직 보고 없음 — 상태 필드 전부 NULL
    latest = store.get_latest_connector_status_for_machine("org1", str(m["id"]))
    assert latest is not None
    assert latest["collector_status_at"] is None

    store.update_connector_status(
        str(c1["id"]),
        "0.1.0",
        {"agent": "pc-collector", "sources": {"claude": {"state": "active"}}},
        "2026-01-01T00:00:00+00:00",
    )
    store.update_connector_status(
        str(c2["id"]),
        "0.2.0",
        {"agent": "pc-collector", "sources": {"codex": {"state": "error"}}},
        "2026-01-02T00:00:00+00:00",
    )

    # 같은 머신의 최신 보고 커넥터(c2)가 선택된다
    latest = store.get_latest_connector_status_for_machine("org1", str(m["id"]))
    assert latest is not None
    assert latest["id"] == c2["id"]
    assert latest["agent_version"] == "0.2.0"
    assert '"codex"' in str(latest["collector_status"])
    assert latest["collector_status_at"] == "2026-01-02T00:00:00+00:00"

    # 존재하지 않는 커넥터 갱신은 None
    assert store.update_connector_status("nope", "1.0", {}, "2026-01-03T00:00:00+00:00") is None


# ---------- 기존 DB 마이그레이션 ----------

_OLD_ENROLLMENTS_DDL = """
CREATE TABLE connector_enrollments (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  machine_id TEXT NOT NULL,
  token_hash TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  consumed_at TEXT,
  created_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
"""

_OLD_CONNECTORS_DDL = """
CREATE TABLE connectors (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  machine_id TEXT NOT NULL,
  credential_hash TEXT NOT NULL,
  recovery_epoch TEXT NOT NULL DEFAULT '',
  version INTEGER NOT NULL DEFAULT 1,
  revoked_at TEXT,
  last_seen_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX idx_connectors_credential ON connectors(credential_hash);
CREATE INDEX idx_connectors_machine ON connectors(machine_id);
CREATE INDEX idx_connectors_org ON connectors(organization_id);
"""


def test_existing_db_migration_relaxes_machine_id(tmp_path: Path) -> None:
    """spec 009 이전 스키마(NOT NULL machine_id, 상태 컬럼 없음)로 만든
    DB를 Store로 열면 리빌드/ALTER 마이그레이션이 적용되고 기존 행이
    보존된다."""
    db = tmp_path / "old.db"
    raw = sqlite3.connect(str(db))
    raw.executescript(_OLD_ENROLLMENTS_DDL + _OLD_CONNECTORS_DDL)
    raw.execute(
        "INSERT INTO connector_enrollments("
        "id,organization_id,machine_id,token_hash,expires_at,created_at)"
        " VALUES('e-old','org1','m-1','th-old','2999-01-01T00:00:00+00:00',"
        "'2026-01-01T00:00:00+00:00')"
    )
    raw.execute(
        "INSERT INTO connectors("
        "id,organization_id,machine_id,credential_hash,created_at,updated_at)"
        " VALUES('c-old','org1','m-1','hash-old',"
        "'2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00')"
    )
    raw.commit()
    raw.close()

    s = Store(db)
    try:
        cols = _columns(s._conn, "connector_enrollments")
        assert cols["machine_id"] == 0  # NOT NULL 해제됨

        # 기존 행 보존 + 인덱스 재생성 확인
        row = s._conn.execute(
            "SELECT machine_id, token_hash FROM connector_enrollments WHERE id='e-old'"
        ).fetchone()
        assert row is not None and row["machine_id"] == "m-1"
        idx = {
            str(r[0])
            for r in s._conn.execute(
                "SELECT name, tbl_name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert "idx_connector_enrollments_token" in idx
        assert "idx_connector_enrollments_machine" in idx

        # NULL machine_id 삽입 허용
        s._conn.execute(
            "INSERT INTO connector_enrollments("
            "id,organization_id,machine_id,token_hash,expires_at,created_at)"
            " VALUES('e-new','org1',NULL,'th-new',"
            "'2999-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00')"
        )
        s._conn.commit()

        # connectors 상태/내부 fingerprint 컬럼 보강 확인
        ccols = _columns(s._conn, "connectors")
        for col in (
            "agent_version",
            "collector_status",
            "collector_status_at",
            "reported_fingerprint",
        ):
            assert col in ccols

        # 리빌드 후에도 consume 경로가 동작하는지 — store 메서드로 검증
        assert s.consume_connector_enrollment("th-new") is not None
    finally:
        s.close()

    # 재기동 멱등 — 두 번째 open에서도 동일 상태 유지
    s2 = Store(db)
    try:
        cols = _columns(s2._conn, "connector_enrollments")
        assert cols["machine_id"] == 0
        names = {r["name"] for r in s2.schema_migrations()}
        assert "collector_foundation" in names
        assert "connector_reported_fingerprint" in names
    finally:
        s2.close()


# ---------- CollectorEngine.run(stop_event) ----------


class _FakeHTTP:
    base_url = "http://127.0.0.1:9"

    def post_heartbeat(self) -> bool:
        return False

    def post_batch(self, events: list) -> dict:
        return {"results": []}


class _TestEngine(CollectorEngine):
    tool = "test"
    cycles = 0

    def _scan_sessions(self, now: float) -> list:
        return []

    def cycle(self) -> dict[str, int]:
        type(self).cycles += 1
        return super().cycle()


def _make_engine(tmp_path: Path, **kw) -> _TestEngine:
    return _TestEngine(
        base_url="http://127.0.0.1:9",
        token="t",
        data_dir=tmp_path,
        state_path=tmp_path / "state.json",
        poll_seconds=kw.get("poll_seconds", 60.0),
        heartbeat_seconds=kw.get("heartbeat_seconds", 9999.0),
        adapter=object(),
        http=_FakeHTTP(),
    )


def test_run_stop_event_exits_in_worker_thread(tmp_path: Path) -> None:
    """워커 스레드에서 run(stop_event) — signal 등록 없이 이벤트로 종료."""
    _TestEngine.cycles = 0
    engine = _make_engine(tmp_path)
    stop = threading.Event()
    done = threading.Event()

    def _target() -> None:
        engine.run(stop_event=stop)
        done.set()

    t = threading.Thread(target=_target, daemon=True)
    t.start()
    # 첫 사이클이 돌 때까지 대기 후 stop
    deadline = time.time() + 5
    while _TestEngine.cycles == 0 and time.time() < deadline:
        time.sleep(0.01)
    assert _TestEngine.cycles >= 1
    stop.set()
    assert done.wait(timeout=5), "run(stop_event)이 종료되지 않음"
    t.join(timeout=5)
    assert not t.is_alive()


def test_run_stop_event_preset_exits_immediately(tmp_path: Path) -> None:
    """이미 set된 stop_event — 첫 사이클 없이 바로 반환(메인 스레드)."""
    _TestEngine.cycles = 0
    engine = _make_engine(tmp_path)
    stop = threading.Event()
    stop.set()
    # run()은 SIGINT/SIGTERM 핸들러를 교체한다 — 테스트 후 복원
    old_int = signal.getsignal(signal.SIGINT)
    old_term = signal.getsignal(signal.SIGTERM)
    try:
        engine.run(stop_event=stop)
    finally:
        signal.signal(signal.SIGINT, old_int)
        signal.signal(signal.SIGTERM, old_term)
    assert _TestEngine.cycles == 0


def test_run_without_stop_event_unchanged_signature(tmp_path: Path) -> None:
    """stop_event 미지정 호출이 여전히 유효 — 핸들러 등록 후 즉시 SIGINT로
    종료되는지까지는 검증하지 않고 시그니처 호환만 확인한다."""
    engine = _make_engine(tmp_path)
    assert callable(engine.run)
    # 실제 루프 진입은 위 stop_event 테스트가 커버 — 여기서는 생성만.


def test_collector_config_version_atomic_increment(store: Store) -> None:
    """충돌 upsert는 호출부 version과 무관하게 기존+1로 원자 증가한다 —
    동시 PUT이 같은 version을 계산하는 race를 DB가 차단."""
    store.upsert_collector_config("org1", "{}", version=1)
    row = store.upsert_collector_config("org1", "{}", version=99)
    assert row["version"] == 2
    row = store.upsert_collector_config("org1", "{}", version=1)
    assert row["version"] == 3


def test_fresh_schema_scan_reports_count_columns(store: Store) -> None:
    """검사 일치화 — scan_reports에 전체 count·truncated 컬럼이 있다."""
    cols = _columns(store._conn, "scan_reports")
    assert "finding_count" in cols
    assert "findings_truncated" in cols
