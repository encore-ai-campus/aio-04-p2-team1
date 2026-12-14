"""UT-TASK-16 — task_snapshot 비정형 적대 매트릭스 (spec 014 T029).

contracts/task-snapshot-event.md 필드 규격표가 단일 기준이다:
- 구조 위반(client_name/fingerprint/phases 타입)은 항목 reject
- 비정형 중첩 값은 drop/치환 + truncated 플래그, 항목 자체는 수용
- 화이트리스트 외 키는 저장 전 제거 (truncated와 무관)
- 캡 초과는 절단 + truncated
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from agentcenter.services import ingestion
from agentcenter.store.db import Store


def _store(tmp_path) -> Store:
    return Store(tmp_path / "t.db")


def _valid_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "client_name": "omp",
        "fingerprint": "a" * 64,
        "phases": [
            {
                "name": "Backend",
                "tasks": [
                    {"content": "Implement API", "status": "in_progress"},
                ],
            }
        ],
        "truncated": False,
        "agent_vocab": "omp",
    }
    payload.update(overrides)
    return payload


def _event(payload: Any, event_id: str = "adv-1") -> dict[str, Any]:
    return {
        "id": event_id,
        "occurred_at": "2026-12-12T05:14:03Z",
        "type": "task_snapshot",
        "session_id": "session-1",
        "run_id": "run-1",
        "payload": payload,
    }


def _ingest(store: Store, payload: Any, event_id: str = "adv-1") -> dict[str, Any]:
    return ingestion.process_event(
        store,
        organization_id="o1",
        machine_id="m1",
        connector_id="c1",
        item=_event(payload, event_id),
        max_payload_bytes=32_768,
    )


def _projected_phases(store: Store, result: dict[str, Any]) -> list[dict[str, Any]]:
    row = store.get_run_task_state(result["resolved_run_id"])
    assert row is not None
    return json.loads(row["phases_json"])


# ① 비문자열 content — 숫자/배열/객체/bool은 task drop + truncated (수용).


@pytest.mark.parametrize("bad_content", [42, -1, 3.14, ["array"], {"obj": 1}, True])
def test_non_string_content_drops_task_with_truncated(tmp_path, bad_content: Any) -> None:
    store = _store(tmp_path)
    try:
        payload = _valid_payload()
        payload["phases"][0]["tasks"] = [
            {"content": bad_content, "status": "pending"},
            {"content": "survives", "status": "pending"},
        ]
        result = _ingest(store, payload)

        assert result["status"] == "accepted"
        phases = _projected_phases(store, result)
        assert [t["content"] for t in phases[0]["tasks"]] == ["survives"]
        row = store.get_run_task_state(result["resolved_run_id"])
        assert row["truncated"] == 1
    finally:
        store.close()


# ② 음수 position/status — wire에 position 필드는 없다(화이트리스트 제거).
#    음수 status 값은 비문자열이므로 "unknown" 치환 + truncated.


@pytest.mark.parametrize("bad_status", [-1, -0.5, 0, 42, ["x"], {"s": 1}, True])
def test_non_string_status_replaced_with_unknown(tmp_path, bad_status: Any) -> None:
    store = _store(tmp_path)
    try:
        payload = _valid_payload()
        payload["phases"][0]["tasks"] = [{"content": "task", "status": bad_status}]
        result = _ingest(store, payload)

        assert result["status"] == "accepted"
        phases = _projected_phases(store, result)
        assert phases[0]["tasks"][0]["status"] == "unknown"
        row = store.get_run_task_state(result["resolved_run_id"])
        assert row["truncated"] == 1
    finally:
        store.close()


def test_negative_position_key_is_non_whitelist_and_removed(tmp_path) -> None:
    """position은 wire 계약에 없는 필드 — 음수든 아니든 저장 전 제거."""
    store = _store(tmp_path)
    try:
        payload = _valid_payload()
        payload["phases"][0]["tasks"] = [
            {"content": "task", "status": "pending", "position": -3},
        ]
        result = _ingest(store, payload)

        assert result["status"] == "accepted"
        phases = _projected_phases(store, result)
        assert set(phases[0]["tasks"][0]) == {"content", "status"}
    finally:
        store.close()


# ③ 중첩 배열 — task/phase 위치의 배열은 drop + truncated.


def test_nested_array_task_entries_are_dropped(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        payload = _valid_payload()
        payload["phases"][0]["tasks"] = [
            [{"content": "nested", "status": "pending"}],
            "string-entry",
            42,
            {"content": "survives", "status": "pending"},
        ]
        result = _ingest(store, payload)

        assert result["status"] == "accepted"
        phases = _projected_phases(store, result)
        assert [t["content"] for t in phases[0]["tasks"]] == ["survives"]
    finally:
        store.close()


@pytest.mark.parametrize("bad_phase", [[{"name": "n", "tasks": []}], "phase-string", 42, None])
def test_non_object_phase_entries_are_dropped(tmp_path, bad_phase: Any) -> None:
    store = _store(tmp_path)
    try:
        payload = _valid_payload()
        payload["phases"] = [bad_phase, {"name": "ok", "tasks": []}]
        result = _ingest(store, payload)

        assert result["status"] == "accepted"
        phases = _projected_phases(store, result)
        assert [p["name"] for p in phases] == ["ok"]
        row = store.get_run_task_state(result["resolved_run_id"])
        assert row["truncated"] == 1
    finally:
        store.close()


@pytest.mark.parametrize("bad_tasks", [{"content": "x"}, "tasks-string", 42])
def test_non_array_tasks_field_drops_whole_phase(tmp_path, bad_tasks: Any) -> None:
    """tasks가 배열이 아니면 phase 통째 drop + truncated."""
    store = _store(tmp_path)
    try:
        payload = _valid_payload()
        payload["phases"] = [
            {"name": "bad", "tasks": bad_tasks},
            {"name": "ok", "tasks": []},
        ]
        result = _ingest(store, payload)

        assert result["status"] == "accepted"
        phases = _projected_phases(store, result)
        assert [p["name"] for p in phases] == ["ok"]
    finally:
        store.close()


# ④ fingerprint — 정확히 64자 sha256 hex가 아니면 항목 reject.


def test_oversize_fingerprint_over_4kb_is_rejected(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        payload = _valid_payload(fingerprint="a" * (4 * 1024 + 1))
        result = _ingest(store, payload)

        assert result["status"] == "rejected"
        assert "fingerprint" in result["reason"]
        count = store._conn.execute("SELECT COUNT(*) FROM run_task_states").fetchone()[0]
        assert count == 0
    finally:
        store.close()


@pytest.mark.parametrize(
    "bad_fingerprint",
    [
        "a" * 63,  # 짧음
        "a" * 65,  # 김
        "g" * 64,  # 비-hex
        "a" * 32 + "!" * 32,  # 비-hex 포함
        42,
        None,
        ["a" * 64],
    ],
)
def test_malformed_fingerprint_is_rejected(tmp_path, bad_fingerprint: Any) -> None:
    store = _store(tmp_path)
    try:
        payload = _valid_payload(fingerprint=bad_fingerprint)
        result = _ingest(store, payload)

        assert result["status"] == "rejected"
        assert "fingerprint" in result["reason"]
    finally:
        store.close()


def test_missing_fingerprint_is_rejected(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        payload = _valid_payload()
        del payload["fingerprint"]
        result = _ingest(store, payload)

        assert result["status"] == "rejected"
    finally:
        store.close()


# ⑤ phases 28KB 초과 — 절단 + truncated, 수용된다.


def test_phases_over_28kb_are_truncated_not_rejected(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        payload = _valid_payload()
        # 원시 payload 32KB 하드캡 안에서 phases만 28KB를 넘긴다.
        payload["phases"] = [
            {
                "name": "large",
                "tasks": [{"content": "x" * 500, "status": "pending"} for _ in range(55)],
            }
        ]
        result = _ingest(store, payload)

        assert result["status"] == "accepted"
        row = store.get_run_task_state(result["resolved_run_id"])
        assert row["truncated"] == 1
        assert row["task_total"] < 55
        assert len(row["phases_json"].encode("utf-8")) <= 28 * 1024
    finally:
        store.close()


# ⑥ 중복 task id — wire에 id 필드는 없고 content가 곧 식별자다
#    (data-model §정규 모델). 계약에 중복 제거 규칙은 없으므로
#    동일 content의 중복 항목은 있는 그대로 수용·보존되어야 한다.


def test_duplicate_content_tasks_are_preserved_without_dedupe(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        payload = _valid_payload()
        payload["phases"][0]["tasks"] = [
            {"content": "same task", "status": "pending"},
            {"content": "same task", "status": "pending"},
            {"content": "same task", "status": "completed"},
        ]
        result = _ingest(store, payload)

        assert result["status"] == "accepted"
        phases = _projected_phases(store, result)
        assert len(phases[0]["tasks"]) == 3
        row = store.get_run_task_state(result["resolved_run_id"])
        assert row["truncated"] == 0
        assert row["task_total"] == 3
    finally:
        store.close()


# ⑦ null/누락 필드 조합.


@pytest.mark.parametrize("payload", [None, "string-payload", [], 42, True])
def test_non_object_payload_is_rejected(tmp_path, payload: Any) -> None:
    store = _store(tmp_path)
    try:
        result = _ingest(store, payload)

        assert result["status"] == "rejected"
        assert "object" in result["reason"]
    finally:
        store.close()


@pytest.mark.parametrize(
    "field,bad_value",
    [
        ("client_name", None),
        ("client_name", 42),
        ("client_name", ["omp"]),
        ("phases", None),
        ("phases", {}),
        ("phases", "x"),
        ("phases", 42),
    ],
)
def test_required_field_type_violations_are_rejected(
    tmp_path, field: str, bad_value: Any
) -> None:
    store = _store(tmp_path)
    try:
        payload = _valid_payload()
        payload[field] = bad_value
        result = _ingest(store, payload)

        assert result["status"] == "rejected"
    finally:
        store.close()


@pytest.mark.parametrize("field", ["client_name", "phases"])
def test_missing_required_fields_are_rejected(tmp_path, field: str) -> None:
    store = _store(tmp_path)
    try:
        payload = _valid_payload()
        del payload[field]
        result = _ingest(store, payload)

        assert result["status"] == "rejected"
    finally:
        store.close()


@pytest.mark.parametrize("bad_name", [None, 42, ["name"], {"n": 1}])
def test_non_string_phase_name_drops_whole_phase(tmp_path, bad_name: Any) -> None:
    store = _store(tmp_path)
    try:
        payload = _valid_payload()
        payload["phases"] = [
            {"name": bad_name, "tasks": [{"content": "t", "status": "pending"}]},
            {"name": "ok", "tasks": []},
        ]
        result = _ingest(store, payload)

        assert result["status"] == "accepted"
        phases = _projected_phases(store, result)
        assert [p["name"] for p in phases] == ["ok"]
        row = store.get_run_task_state(result["resolved_run_id"])
        assert row["truncated"] == 1
    finally:
        store.close()


def test_phase_missing_name_or_tasks_keys_is_dropped(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        payload = _valid_payload()
        payload["phases"] = [
            {"tasks": []},  # name 누락
            {"name": "no-tasks"},  # tasks 누락
            {"name": "ok", "tasks": []},
        ]
        result = _ingest(store, payload)

        assert result["status"] == "accepted"
        phases = _projected_phases(store, result)
        assert [p["name"] for p in phases] == ["ok"]
    finally:
        store.close()


def test_task_missing_content_key_is_dropped(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        payload = _valid_payload()
        payload["phases"][0]["tasks"] = [
            {"status": "pending"},  # content 누락
            {"content": None, "status": "pending"},  # null content
            {"content": "survives"},  # status 누락 — unknown 치환 대상
        ]
        result = _ingest(store, payload)

        assert result["status"] == "accepted"
        phases = _projected_phases(store, result)
        assert len(phases[0]["tasks"]) == 1
        assert phases[0]["tasks"][0] == {"content": "survives", "status": "unknown"}
    finally:
        store.close()


def test_empty_phases_array_is_valid_collected_empty(tmp_path) -> None:
    """phases=[]은 reject가 아니라 '비워진 목록' 수집이다 (FR-008)."""
    store = _store(tmp_path)
    try:
        payload = _valid_payload()
        payload["phases"] = []
        result = _ingest(store, payload)

        assert result["status"] == "accepted"
        row = store.get_run_task_state(result["resolved_run_id"])
        assert row is not None
        assert json.loads(row["phases_json"]) == []
        assert row["truncated"] == 0
    finally:
        store.close()


def test_non_bool_truncated_flag_is_not_trusted(tmp_path) -> None:
    """truncated는 서버 재계산이 권위 — 비정형 플래그는 true로 취급하지 않는다."""
    store = _store(tmp_path)
    try:
        payload = _valid_payload()
        payload["truncated"] = "yes"
        result = _ingest(store, payload)

        assert result["status"] == "accepted"
        row = store.get_run_task_state(result["resolved_run_id"])
        assert row["truncated"] == 0
    finally:
        store.close()


def test_collector_truncated_true_is_preserved_even_without_server_truncation(tmp_path) -> None:
    """수집기가 이미 절단한 사실은 서버가 되돌릴 수 없다 — true 유지."""
    store = _store(tmp_path)
    try:
        payload = _valid_payload()
        payload["truncated"] = True
        result = _ingest(store, payload)

        assert result["status"] == "accepted"
        row = store.get_run_task_state(result["resolved_run_id"])
        assert row["truncated"] == 1
    finally:
        store.close()


# 캡 경계값 — 정확히 캡이면 절단 아님, 캡+1이면 절단.


def test_content_exactly_at_cap_is_not_truncated(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        payload = _valid_payload()
        payload["phases"][0]["tasks"] = [{"content": "c" * 500, "status": "s" * 50}]
        payload["phases"][0]["name"] = "n" * 200
        result = _ingest(store, payload)

        assert result["status"] == "accepted"
        row = store.get_run_task_state(result["resolved_run_id"])
        assert row["truncated"] == 0
    finally:
        store.close()


def test_content_one_over_cap_is_cut_to_cap(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        payload = _valid_payload()
        payload["phases"][0]["tasks"] = [{"content": "c" * 501, "status": "s" * 51}]
        payload["phases"][0]["name"] = "n" * 201
        result = _ingest(store, payload)

        assert result["status"] == "accepted"
        phases = _projected_phases(store, result)
        assert len(phases[0]["name"]) == 200
        assert len(phases[0]["tasks"][0]["content"]) == 500
        assert len(phases[0]["tasks"][0]["status"]) == 50
        row = store.get_run_task_state(result["resolved_run_id"])
        assert row["truncated"] == 1
    finally:
        store.close()


def test_multibyte_content_counts_codepoints_not_bytes(tmp_path) -> None:
    """캡은 codepoint 기준 — 한글 500자는 1500바이트여도 절단되지 않는다."""
    store = _store(tmp_path)
    try:
        payload = _valid_payload()
        payload["phases"][0]["tasks"] = [{"content": "가" * 500, "status": "pending"}]
        result = _ingest(store, payload)

        assert result["status"] == "accepted"
        phases = _projected_phases(store, result)
        assert len(phases[0]["tasks"][0]["content"]) == 500
        row = store.get_run_task_state(result["resolved_run_id"])
        assert row["truncated"] == 0
    finally:
        store.close()


def test_phase_count_over_50_drops_from_the_back(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        payload = _valid_payload()
        payload["phases"] = [
            {"name": f"phase-{i}", "tasks": [{"content": "t", "status": "pending"}]}
            for i in range(55)
        ]
        result = _ingest(store, payload)

        assert result["status"] == "accepted"
        phases = _projected_phases(store, result)
        assert len(phases) == 50
        assert phases[-1]["name"] == "phase-49"  # 뒤 phase부터 버린다.
        row = store.get_run_task_state(result["resolved_run_id"])
        assert row["truncated"] == 1
    finally:
        store.close()


def test_per_phase_task_cap_drops_closed_first(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        tasks = [{"content": "closed-first", "status": "completed"}] + [
            {"content": f"open-{i}", "status": "pending"} for i in range(205)
        ]
        payload = _valid_payload()
        payload["phases"] = [{"name": "p", "tasks": tasks}]
        result = _ingest(store, payload)

        assert result["status"] == "accepted"
        phases = _projected_phases(store, result)
        contents = [t["content"] for t in phases[0]["tasks"]]
        assert len(contents) == 200
        assert "closed-first" not in contents  # closed가 먼저 버려진다.
        row = store.get_run_task_state(result["resolved_run_id"])
        assert row["truncated"] == 1
    finally:
        store.close()


# 선택 필드 비정형 — 무시(제거)되며 reject도 truncated도 아니다.


@pytest.mark.parametrize("bad_vocab", [None, 42, ["omp"], "v" * 51])
def test_invalid_agent_vocab_is_dropped_silently(tmp_path, bad_vocab: Any) -> None:
    store = _store(tmp_path)
    try:
        payload = _valid_payload()
        payload["agent_vocab"] = bad_vocab
        result = _ingest(store, payload)

        assert result["status"] == "accepted"
        row = store.get_run_task_state(result["resolved_run_id"])
        assert row["agent_vocab"] == ""
        assert row["truncated"] == 0
    finally:
        store.close()


def test_agent_vocab_exactly_50_chars_is_kept(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        payload = _valid_payload()
        payload["agent_vocab"] = "v" * 50
        result = _ingest(store, payload)

        assert result["status"] == "accepted"
        row = store.get_run_task_state(result["resolved_run_id"])
        assert row["agent_vocab"] == "v" * 50
    finally:
        store.close()
