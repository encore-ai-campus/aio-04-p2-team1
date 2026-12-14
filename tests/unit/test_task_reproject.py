"""task_snapshot 재투영 마이그레이션 단위 테스트 (spec 014 T028).

data-model §버전 스큐: 서버 업그레이드로 run_task_states가 비어 있는 경우
events 테이블의 type='task_snapshot' 이력을 occurred_at 순으로 읽어 투영을
재구축하는 1회성 절차를 검증한다:

- events만 있고 투영이 없는 상태에서 투영이 재구축된다
- occurred_at 순서가 뒤섞여 있어도 최신 상태가 이긴다
- 멱등 — 두 번 실행해도 같은 결과다
- 미해석(resolved_run_id 없음)·비정형 payload 이벤트는 건너뛴다
"""

from __future__ import annotations

import json
from typing import Any

from agentcenter.services import ingestion
from agentcenter.store.db import Store


def _store(tmp_path) -> Store:
    return Store(tmp_path / "t.db")


def _task_payload(fingerprint: str, phase_name: str = "Backend") -> dict[str, Any]:
    return {
        "client_name": "omp",
        "fingerprint": fingerprint,
        "phases": [
            {
                "name": phase_name,
                "tasks": [
                    {"content": "Implement API", "status": "in_progress"},
                    {"content": "Write tests", "status": "completed"},
                ],
            }
        ],
        "truncated": False,
        "agent_vocab": "omp",
        "source_observed_at": "2026-12-12T05:14:03Z",
    }


def _task_event(event_id: str, payload: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": event_id,
        "occurred_at": "2026-12-12T05:14:03Z",
        "type": "task_snapshot",
        "session_id": "session-1",
        "run_id": "run-1",
        "payload": payload,
    }
    item.update(overrides)
    return item


def _ingest(store: Store, item: dict[str, Any]) -> dict[str, Any]:
    return ingestion.process_event(
        store,
        organization_id="o1",
        machine_id="m1",
        connector_id="c1",
        item=item,
        max_payload_bytes=32_768,
    )


def _drop_projection(store: Store) -> None:
    """구 서버 상태 시뮬레이션 — events 이력만 남기고 투영을 비운다."""
    with store.tx(immediate=True) as c:
        c.execute("DELETE FROM run_task_states")


def test_reproject_migration_is_registered(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        assert "task_snapshot_reproject" in {m["name"] for m in store.schema_migrations()}
    finally:
        store.close()


def test_rebuilds_projection_from_events_when_projection_is_empty(tmp_path) -> None:
    """events만 있고 투영이 없는 상태(구 서버 업그레이드)에서 재구축된다."""
    store = _store(tmp_path)
    try:
        result = _ingest(store, _task_event("task-ev-1", _task_payload("a" * 64)))
        assert result["status"] == "accepted"
        run_id = result["resolved_run_id"]

        _drop_projection(store)
        assert store.get_run_task_state(run_id) is None

        stats = store.reproject_task_states()

        assert stats["scanned"] == 1
        assert stats["projected"] == 1
        row = store.get_run_task_state(run_id)
        assert row is not None
        assert row["fingerprint"] == "a" * 64
        assert row["agent_vocab"] == "omp"
        assert json.loads(row["phases_json"]) == _task_payload("a" * 64)["phases"]
        assert row["task_total"] == 2
        assert row["task_done"] == 1
        assert row["occurred_at"] == "2026-12-12T05:14:03Z"
        event = store.get_event_by_connector_event("c1", "task-ev-1")
        assert event is not None
        assert row["last_event_id"] == event["id"]
    finally:
        store.close()


def test_scattered_occurred_at_still_converges_to_newest_state(tmp_path) -> None:
    """수신 순서와 occurred_at 순서가 뒤섞여 있어도 최신 occurred_at이 이긴다."""
    store = _store(tmp_path)
    try:
        # 최신(t=15) → 가장 과거(t=10) → 중간(t=12) 순으로 수신된 이력.
        newest = _task_event(
            "task-newest",
            _task_payload("1" * 64, phase_name="Newest"),
            occurred_at="2026-12-12T05:15:00Z",
        )
        oldest = _task_event(
            "task-oldest",
            _task_payload("2" * 64, phase_name="Oldest"),
            occurred_at="2026-12-12T05:10:00Z",
        )
        middle = _task_event(
            "task-middle",
            _task_payload("3" * 64, phase_name="Middle"),
            occurred_at="2026-12-12T05:12:00Z",
        )
        for item in (newest, oldest, middle):
            assert _ingest(store, item)["status"] == "accepted"

        _drop_projection(store)
        stats = store.reproject_task_states()

        assert stats["scanned"] == 3
        rows = store._conn.execute("SELECT run_id FROM run_task_states").fetchall()
        assert len(rows) == 1
        row = store.get_run_task_state(rows[0]["run_id"])
        assert row is not None
        assert row["fingerprint"] == "1" * 64
        assert row["occurred_at"] == "2026-12-12T05:15:00Z"
        assert json.loads(row["phases_json"])[0]["name"] == "Newest"
    finally:
        store.close()


def test_reproject_is_idempotent(tmp_path) -> None:
    """두 번 실행해도 투영은 같다 — updated_at을 제외한 모든 컬럼이 동일."""
    store = _store(tmp_path)
    try:
        result = _ingest(store, _task_event("task-ev-1", _task_payload("a" * 64)))
        _ingest(
            store,
            _task_event(
                "task-ev-2",
                _task_payload("b" * 64),
                occurred_at="2026-12-12T05:15:03Z",
            ),
        )
        run_id = result["resolved_run_id"]
        _drop_projection(store)

        store.reproject_task_states()
        first = store.get_run_task_state(run_id)
        assert first is not None

        stats = store.reproject_task_states()
        second = store.get_run_task_state(run_id)

        assert stats["scanned"] == 2  # 재실행해도 이력은 다시 읽는다.
        assert second is not None
        assert {
            k: v for k, v in second.items() if k != "updated_at"
        } == {k: v for k, v in first.items() if k != "updated_at"}
    finally:
        store.close()


def test_unresolved_and_malformed_events_are_skipped(tmp_path) -> None:
    """미해석 run·비JSON·구조 위반 payload는 건너뛰고 나머지는 재구축한다."""
    store = _store(tmp_path)
    try:
        good = _ingest(store, _task_event("task-good", _task_payload("c" * 64)))
        run_id = good["resolved_run_id"]
        _drop_projection(store)

        now = "2026-12-12T05:20:00Z"
        # 미해석 이벤트 — resolved_run_id가 비어 있으면 투영할 대상이 없다.
        store.insert_event(
            organization_id="o1",
            connector_id="c1",
            event_id="task-unresolved",
            session_id="session-x",
            run_id="run-x",
            type="task_snapshot",
            occurred_at=now,
            received_at=now,
            payload=json.dumps(_task_payload("d" * 64)),
        )
        # 비JSON payload.
        store.insert_event(
            organization_id="o1",
            connector_id="c1",
            event_id="task-notjson",
            resolved_run_id=run_id,
            type="task_snapshot",
            occurred_at=now,
            received_at=now,
            payload="not-json{",
        )
        # fingerprint/phases 구조가 빠진 payload.
        store.insert_event(
            organization_id="o1",
            connector_id="c1",
            event_id="task-nostructure",
            resolved_run_id=run_id,
            type="task_snapshot",
            occurred_at=now,
            received_at=now,
            payload=json.dumps({"client_name": "omp"}),
        )

        stats = store.reproject_task_states()

        # 미해석 이벤트는 재투영 후보가 아니라 SQL 단계에서 제외된다.
        assert stats["scanned"] == 3
        assert stats["skipped"] == 2
        assert stats["projected"] == 1
        row = store.get_run_task_state(run_id)
        assert row is not None
        # 비정형 이벤트들의 occurred_at이 더 늦어도 건너뛰므로 원래 상태 유지.
        assert row["fingerprint"] == "c" * 64
        # 미해석 run-x로는 어떤 투영 행도 생기지 않는다.
        count = store._conn.execute("SELECT COUNT(*) FROM run_task_states").fetchone()[0]
        assert count == 1
    finally:
        store.close()


def test_reproject_does_not_clobber_newer_live_projection(tmp_path) -> None:
    """정상 수집으로 이미 최신 투영이 있으면 과거 이력 재투영은 덮어쓰지 않는다."""
    store = _store(tmp_path)
    try:
        _ingest(
            store,
            _task_event(
                "task-old",
                _task_payload("e" * 64, phase_name="Old"),
                occurred_at="2026-12-12T05:10:00Z",
            ),
        )
        newer = _ingest(
            store,
            _task_event(
                "task-new",
                _task_payload("f" * 64, phase_name="New"),
                occurred_at="2026-12-12T05:15:00Z",
            ),
        )
        run_id = newer["resolved_run_id"]
        before = store.get_run_task_state(run_id)
        assert before is not None

        # 투영을 비우지 않은 채 재투영 — 최신 행은 유지되어야 한다.
        store.reproject_task_states()

        row = store.get_run_task_state(run_id)
        assert row is not None
        assert row["fingerprint"] == "f" * 64
        assert json.loads(row["phases_json"])[0]["name"] == "New"
    finally:
        store.close()
