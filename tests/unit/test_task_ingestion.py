"""task_snapshot 수집 검증·투영 단위 테스트 (spec 014 T008/T009/T012).

계약서 필드 규격표와 data-model 투영 전이 규칙을 검증한다:
- 정상 payload 수용 후 run_task_states 투영
- 구조 위반 항목 reject + 배치 부분 수용
- 화이트리스트 외 키 저장 전 제거
- occurred_at 역행 이벤트는 이력만 남고 투영 불변
"""

from __future__ import annotations

import copy
import json
from typing import Any

from agentcenter.services import ingestion
from agentcenter.store.db import Store


def _store(tmp_path) -> Store:
    return Store(tmp_path / "t.db")


def _task_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "client_name": "omp",
        "fingerprint": "a" * 64,
        "phases": [
            {
                "name": "Backend",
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
    payload.update(overrides)
    return payload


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


def test_run_task_states_migration_is_registered(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        assert "run_task_states" in {m["name"] for m in store.schema_migrations()}
    finally:
        store.close()


def test_empty_content_task_is_dropped_but_valid_tasks_survive(tmp_path) -> None:
    """F3 회귀 — 빈/공백 content는 drop되고 유효 task는 보존, truncated 표시.

    서버가 빈 content를 저장하면 웹 엄격 파서가 목록 전체를 malformed로
    버리는 불일치가 있었다 — ingestion이 drop하도록 정렬.
    """
    store = _store(tmp_path)
    try:
        payload = _task_payload(
            phases=[
                {
                    "name": "Backend",
                    "tasks": [
                        {"content": "", "status": "pending"},
                        {"content": "   ", "status": "pending"},
                        {"content": "Real task", "status": "in_progress"},
                    ],
                }
            ]
        )
        result = _ingest(store, _task_event("task-ev-empty", payload))

        assert result["status"] == "accepted"
        row = store.get_run_task_state(result["resolved_run_id"])
        assert row is not None
        tasks = json.loads(row["phases_json"])[0]["tasks"]
        assert tasks == [{"content": "Real task", "status": "in_progress"}]
    finally:
        store.close()


def test_empty_status_task_is_coerced_to_unknown(tmp_path) -> None:
    """빈/공백 status는 unknown 치환 — 웹 파서가 빈 status를 malformed로
    버리는 계약 불일치 방지(비문자열 status와 동일 경로)."""
    store = _store(tmp_path)
    try:
        payload = _task_payload(
            phases=[
                {
                    "name": "Backend",
                    "tasks": [
                        {"content": "A", "status": ""},
                        {"content": "B", "status": "  "},
                        {"content": "C", "status": "pending"},
                    ],
                }
            ]
        )
        result = _ingest(store, _task_event("task-ev-empty-status", payload))

        assert result["status"] == "accepted"
        row = store.get_run_task_state(result["resolved_run_id"])
        assert row is not None
        tasks = json.loads(row["phases_json"])[0]["tasks"]
        assert tasks == [
            {"content": "A", "status": "unknown"},
            {"content": "B", "status": "unknown"},
            {"content": "C", "status": "pending"},
        ]
    finally:
        store.close()


def test_valid_task_snapshot_is_accepted_and_projected(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        result = _ingest(store, _task_event("task-ev-1", _task_payload()))

        assert result["status"] == "accepted"
        row = store.get_run_task_state(result["resolved_run_id"])
        assert row is not None
        assert row["agent_vocab"] == "omp"
        assert row["fingerprint"] == "a" * 64
        assert json.loads(row["phases_json"]) == _task_payload()["phases"]
        assert row["truncated"] == 0
        assert row["task_total"] == 2
        assert row["task_done"] == 1
        assert row["occurred_at"] == "2026-12-12T05:14:03Z"
        assert row["source_observed_at"] == "2026-12-12T05:14:03Z"

        event = store.get_event_by_connector_event("c1", "task-ev-1")
        assert event is not None
        assert row["last_event_id"] == event["id"]
    finally:
        store.close()


def test_invalid_task_snapshot_is_rejected_without_blocking_valid_batch_item(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        valid = _task_event("task-good", _task_payload(fingerprint="b" * 64))
        invalid_payload = _task_payload(fingerprint="not-a-sha256")
        invalid = _task_event("task-bad", invalid_payload)

        out = ingestion.process_batch(
            store,
            organization_id="o1",
            machine_id="m1",
            connector_id="c1",
            events=[valid, invalid],
            max_payload_bytes=32_768,
        )

        by_id = {r["event_id"]: r for r in out["results"]}
        assert by_id["task-good"]["status"] == "accepted"
        assert by_id["task-bad"]["status"] == "rejected"
        assert "fingerprint" in by_id["task-bad"]["reason"]
        assert out["summary"]["accepted"] == 1
        assert out["summary"]["rejected"] == 1
        row = store.get_run_task_state(by_id["task-good"]["resolved_run_id"])
        assert row is not None
        assert row["fingerprint"] == "b" * 64
    finally:
        store.close()


def test_non_whitelist_keys_are_removed_before_event_history_and_projection(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        payload = _task_payload(fingerprint="c" * 64)
        payload["unexpected_top"] = {"secret": "drop"}
        payload["phases"][0]["phase_note"] = "drop"
        payload["phases"][0]["tasks"][0]["details"] = "drop"
        payload["truncated"] = True  # 수집기 측 절단 사실은 보존한다.

        result = _ingest(store, _task_event("task-whitelist", payload))

        assert result["status"] == "accepted"
        event = store.get_event_by_connector_event("c1", "task-whitelist")
        assert event is not None
        saved = json.loads(event["payload"])
        assert set(saved) == {
            "client_name",
            "fingerprint",
            "phases",
            "truncated",
            "agent_vocab",
            "source_observed_at",
        }
        assert set(saved["phases"][0]) == {"name", "tasks"}
        assert set(saved["phases"][0]["tasks"][0]) == {"content", "status"}
        assert saved["truncated"] is True

        row = store.get_run_task_state(result["resolved_run_id"])
        assert row is not None
        projected = json.loads(row["phases_json"])
        assert "details" not in projected[0]["tasks"][0]
        assert row["truncated"] == 1
    finally:
        store.close()


def test_newer_occurred_at_updates_existing_projection(tmp_path) -> None:
    """전이 규칙 3 — 다른 fingerprint의 최신 스냅샷은 투영을 갱신한다."""
    store = _store(tmp_path)
    try:
        first = _ingest(store, _task_event("task-v1", _task_payload()))
        updated_payload = _task_payload(
            fingerprint="1" * 64,
            phases=[
                {
                    "name": "Backend",
                    "tasks": [
                        {"content": "Implement API", "status": "completed"},
                        {"content": "Write tests", "status": "completed"},
                    ],
                }
            ],
        )
        second = _ingest(
            store,
            _task_event(
                "task-v2",
                updated_payload,
                occurred_at="2026-12-12T05:15:03Z",
            ),
        )

        assert first["status"] == second["status"] == "accepted"
        row = store.get_run_task_state(first["resolved_run_id"])
        assert row is not None
        assert row["fingerprint"] == "1" * 64
        assert row["occurred_at"] == "2026-12-12T05:15:03Z"
        assert row["task_done"] == 2
        event = store.get_event_by_connector_event("c1", "task-v2")
        assert event is not None
        assert row["last_event_id"] == event["id"]
    finally:
        store.close()


def test_occurred_at_regression_does_not_overwrite_newer_projection(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        newer = _task_event(
            "task-newer",
            _task_payload(fingerprint="d" * 64),
            occurred_at="2026-12-12T05:14:03Z",
        )
        older_payload = _task_payload(
            fingerprint="e" * 64,
            phases=[{"name": "Old", "tasks": [{"content": "stale", "status": "pending"}]}],
        )
        older = _task_event(
            "task-older",
            older_payload,
            occurred_at="2026-12-12T05:10:00Z",
        )

        first = _ingest(store, newer)
        second = _ingest(store, older)

        assert first["status"] == second["status"] == "accepted"
        row = store.get_run_task_state(first["resolved_run_id"])
        assert row is not None
        assert row["fingerprint"] == "d" * 64
        assert row["occurred_at"] == "2026-12-12T05:14:03Z"
        assert json.loads(row["phases_json"])[0]["name"] == "Backend"
        # 역행 이벤트는 투영하지 않지만 events 이력에는 남는다.
        assert store.get_event_by_connector_event("c1", "task-older") is not None
    finally:
        store.close()


def test_server_recalculates_truncation_and_normalizes_nonstandard_fields(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        payload = _task_payload(fingerprint="f" * 64)
        payload["phases"] = [
            {
                "name": "n" * 201,
                "tasks": [
                    {"content": "c" * 501, "status": None},
                    {"content": "valid", "status": "s" * 51},
                    {"content": 42, "status": "pending"},
                ],
                "unexpected_phase_key": True,
            }
        ]
        payload["agent_vocab"] = 123
        payload["source_observed_at"] = "not-rfc3339"

        result = _ingest(store, _task_event("task-truncate", payload))

        assert result["status"] == "accepted"
        row = store.get_run_task_state(result["resolved_run_id"])
        assert row is not None
        assert row["truncated"] == 1
        assert row["agent_vocab"] == ""
        # 비정형 source_observed_at은 envelope occurred_at으로 대체한다.
        assert row["source_observed_at"] == "2026-12-12T05:14:03Z"
        phases = json.loads(row["phases_json"])
        assert len(phases[0]["name"]) == 200
        assert [t["content"] for t in phases[0]["tasks"]] == ["c" * 500, "valid"]
        assert phases[0]["tasks"][0]["status"] == "unknown"
        assert len(phases[0]["tasks"][1]["status"]) == 50
    finally:
        store.close()


def test_missing_optional_source_observed_at_stays_empty(tmp_path) -> None:
    """선택 필드 부재는 비정형 값과 달리 occurred_at으로 꾸며내지 않는다."""
    store = _store(tmp_path)
    try:
        payload = _task_payload(fingerprint="3" * 64)
        del payload["source_observed_at"]
        result = _ingest(store, _task_event("task-no-source-observed", payload))

        assert result["status"] == "accepted"
        row = store.get_run_task_state(result["resolved_run_id"])
        assert row is not None
        assert row["source_observed_at"] == ""
    finally:
        store.close()


def test_task_count_cap_drops_closed_tasks_before_open_tasks(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        def tasks(count: int, prefix: str) -> list[dict[str, str]]:
            return [{"content": f"{prefix}-{i}", "status": "pending"} for i in range(count)]

        phases = [
            {
                "name": "p1",
                "tasks": [{"content": "closed-first", "status": "completed"}]
                + tasks(199, "p1"),
            },
            {"name": "p2", "tasks": tasks(200, "p2")},
            {"name": "p3", "tasks": tasks(101, "p3")},
        ]
        result = _ingest(
            store,
            _task_event("task-cap", _task_payload(fingerprint="0" * 64, phases=phases)),
        )

        assert result["status"] == "accepted"
        row = store.get_run_task_state(result["resolved_run_id"])
        assert row is not None
        assert row["truncated"] == 1
        assert row["task_total"] == 500
        saved = json.loads(row["phases_json"])
        flattened = [t["content"] for p in saved for t in p["tasks"]]
        assert "closed-first" not in flattened
        assert len(flattened) == 500
    finally:
        store.close()


def test_serialized_phases_byte_cap_is_enforced(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        phases = [
            {
                "name": "large",
                "tasks": [
                    # 원시 payload는 32KB 하드캡 안에 두고 phases만 28KB를 넘긴다.
                    {"content": "x" * 500, "status": "pending"} for _ in range(55)
                ],
            }
        ]
        result = _ingest(
            store,
            _task_event("task-bytes", _task_payload(fingerprint="2" * 64, phases=phases)),
        )

        assert result["status"] == "accepted"
        row = store.get_run_task_state(result["resolved_run_id"])
        assert row is not None
        assert row["truncated"] == 1
        assert row["task_total"] < 55
        assert len(row["phases_json"].encode("utf-8")) <= 28 * 1024
    finally:
        store.close()


def test_task_snapshot_raw_payload_hard_cap_still_applies(tmp_path) -> None:
    """기존 ingestion 경계 — 정규화하면 작아져도 원시 32KB 초과는 reject."""
    store = _store(tmp_path)
    try:
        phases = [
            {
                "name": "oversized-wire",
                "tasks": [
                    {"content": "x" * 500, "status": "pending"} for _ in range(100)
                ],
            }
        ]
        result = _ingest(
            store,
            _task_event("task-raw-cap", _task_payload(fingerprint="3" * 64, phases=phases)),
        )

        assert result["status"] == "rejected"
        assert result["reason"].startswith("payload exceeds")
        count = store._conn.execute("SELECT COUNT(*) FROM run_task_states").fetchone()[0]
        assert count == 0
    finally:
        store.close()


def test_list_run_task_progress_batches_projected_and_unprojected_runs(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        result = _ingest(store, _task_event("task-progress", _task_payload()))
        assert result["status"] == "accepted"
        agent = store.create_agent(
            "o1", machine_id="m2", client_name="other", registration_mode="connector"
        )
        session = store.create_agent_session(
            "o1", agent_id=agent["id"], external_session_id="session-2"
        )
        unprojected = store.create_run("o1", session_id=session["id"], external_run_id="run-2")

        progress = store.list_run_task_progress(
            "o1", [result["resolved_run_id"], unprojected["id"], "missing-run"]
        )

        assert progress[result["resolved_run_id"]] == {"done": 1, "total": 2}
        assert progress[unprojected["id"]] is None
        assert "missing-run" not in progress
    finally:
        store.close()


def test_same_fingerprint_is_ignored_even_when_payload_differs(tmp_path) -> None:
    """전이 규칙 2 — fingerprint 동일 재전송은 투영을 갱신하지 않는다."""
    store = _store(tmp_path)
    try:
        first = _ingest(store, _task_event("task-fp-1", _task_payload()))
        changed = copy.deepcopy(_task_payload())
        changed["phases"] = [
            {"name": "Changed", "tasks": [{"content": "different", "status": "pending"}]}
        ]
        second = _ingest(
            store,
            _task_event(
                "task-fp-2",
                changed,
                occurred_at="2026-12-12T05:15:03Z",
            ),
        )

        assert first["status"] == second["status"] == "accepted"
        row = store.get_run_task_state(first["resolved_run_id"])
        assert row is not None
        assert json.loads(row["phases_json"])[0]["name"] == "Backend"
        assert row["occurred_at"] == "2026-12-12T05:14:03Z"
    finally:
        store.close()
