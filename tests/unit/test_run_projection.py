"""US2 단위 테스트 — Run 상태 투영 규칙 (T022, spec US2).

검증:
- 이벤트 type ↔ 상태 매핑표(T026 산출물) 동작.
- terminal(completed/failed/cancelled) 불변 — 뒤늦은 이벤트는 이력만.
- 역순(source_sequence 감소) 이벤트는 상태를 되돌리지 않는다.
- epoch 변경은 새 세대로 투영 허용.
- response_model 명시 null·미수집(null) 보존 — 0/실측 변환 없음.
- usage_reported → usage_records, 토큰 미수집은 NULL.
- heartbeat는 Run을 만들지 않는다(서비스 계층에 경로 자체가 없음 —
  ingestion은 events만 투영).
"""

from __future__ import annotations

import json

from agentcenter.services import run_projection as rp
from agentcenter.store.db import Store


def _store(tmp_path) -> Store:
    return Store(tmp_path / "t.db")


def _mk_run(store, *, status: str = "running", seq: int | None = 5,
            epoch: str = "ep1") -> dict:
    agent = store.create_agent("o1", machine_id="m1", client_name="cli",
                               registration_mode="connector")
    sess = store.create_agent_session("o1", agent_id=agent["id"],
                                      external_session_id="s1")
    return store.create_run(
        "o1", session_id=sess["id"], external_run_id="r1",
        status=status, last_source_epoch=epoch,
        last_source_sequence=seq, last_observed_at="2026-01-01T00:00:00+00:00",
    )


def _event(store, *, etype: str, payload: dict, seq: int | None = 6,
           epoch: str = "ep1") -> dict:
    row = store.insert_event(
        organization_id="o1", connector_id="c1", event_id=f"ev-{etype}-{seq}-{epoch}",
        type=etype, occurred_at="2026-01-01T00:01:00+00:00",
        received_at="2026-01-01T00:01:01+00:00",
        source_epoch=epoch, source_sequence=seq,
        payload=json.dumps(payload), payload_hash="h",
        receive_cursor=store.next_domain_counter(store._EVENTS_CURSOR_COUNTER),
    )
    return row


def test_run_state_changed_projects_status(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        run = _mk_run(store)
        ev = _event(store, etype="run_state_changed",
                    payload={"status": "waiting_approval"})
        rp.project_event_to_run(store, organization_id="o1", run=run,
                                event=ev, received_at="2026-01-01T00:01:01+00:00")
        assert store.get_run(run["id"])["status"] == "waiting_approval"
    finally:
        store.close()


def test_terminal_status_is_immutable(tmp_path) -> None:
    """SC-002/G5 — 종료 Run의 뒤늦은 이벤트는 상태를 되돌리지 않는다."""
    store = _store(tmp_path)
    try:
        run = _mk_run(store, status="completed", seq=10)
        ev = _event(store, etype="run_state_changed",
                    payload={"status": "running"}, seq=11)
        rp.project_event_to_run(store, organization_id="o1", run=run,
                                event=ev, received_at="2026-01-01T00:02:00+00:00")
        fresh = store.get_run(run["id"])
        assert fresh["status"] == "completed"
        # 활동 관측은 last_observed_at에 반영된다.
        assert fresh["last_observed_at"] == "2026-01-01T00:02:00+00:00"
    finally:
        store.close()


def test_out_of_order_event_does_not_roll_back(tmp_path) -> None:
    """역순(sequence 감소) 이벤트는 이력만 — 최신 상태 유지."""
    store = _store(tmp_path)
    try:
        run = _mk_run(store, seq=10)
        ev = _event(store, etype="run_state_changed",
                    payload={"status": "queued"}, seq=7)  # 역순
        rp.project_event_to_run(store, organization_id="o1", run=run,
                                event=ev, received_at="2026-01-01T00:02:00+00:00")
        fresh = store.get_run(run["id"])
        assert fresh["status"] == "running"
        assert int(fresh["last_source_sequence"]) == 10
    finally:
        store.close()


def test_epoch_change_allows_projection(tmp_path) -> None:
    """source_epoch 변경 = 새 스트림 세대 — sequence가 작아도 투영한다."""
    store = _store(tmp_path)
    try:
        run = _mk_run(store, seq=100, epoch="ep-old")
        ev = _event(store, etype="run_state_changed",
                    payload={"status": "running"}, seq=1, epoch="ep-new")
        rp.project_event_to_run(store, organization_id="o1", run=run,
                                event=ev, received_at="2026-01-01T00:02:00+00:00")
        fresh = store.get_run(run["id"])
        assert fresh["last_source_epoch"] == "ep-new"
        assert int(fresh["last_source_sequence"]) == 1
    finally:
        store.close()


def test_response_model_null_preserved_not_zero(tmp_path) -> None:
    """null≠0 — response_model 미수집은 NULL로 남고 0/실측으로 변환 안 됨."""
    store = _store(tmp_path)
    try:
        run = _mk_run(store)
        ev = _event(store, etype="run_state_changed",
                    payload={"status": "running", "requested_model": "alias-x",
                             "response_model": None, "evidence": "configured"})
        rp.project_event_to_run(store, organization_id="o1", run=run,
                                event=ev, received_at="2026-01-01T00:02:00+00:00")
        fresh = store.get_run(run["id"])
        assert fresh["requested_model"] == "alias-x"
        assert fresh["response_model"] is None
        assert fresh["model_evidence"] == "configured"
    finally:
        store.close()


def test_usage_reported_writes_usage_record(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        run = _mk_run(store)
        ev = _event(store, etype="usage_reported",
                    payload={"usage": {"input_tokens": 10, "output_tokens": 5}})
        rp.project_usage_event(store, organization_id="o1", run_id=run["id"],
                               event_row=ev)
        usage = store.list_usage_for_run("o1", run["id"])
        assert len(usage) == 1
        assert usage[0]["input_tokens"] == 10
        assert usage[0]["output_tokens"] == 5
        # 미수집 토큰은 NULL — 0이 아니다.
        assert usage[0]["cached_tokens"] is None
        # 재투영은 UNIQUE(run_id,event_id)로 차단.
        rp.project_usage_event(store, organization_id="o1", run_id=run["id"],
                               event_row=ev)
        assert len(store.list_usage_for_run("o1", run["id"])) == 1
    finally:
        store.close()


def test_unknown_event_type_is_history_only(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        run = _mk_run(store)
        ev = _event(store, etype="some_future_type", payload={"x": 1})
        out = rp.project_event_to_run(store, organization_id="o1", run=run,
                                      event=ev, received_at="t")
        # 상태는 그대로, last_observed_at만 갱신된다.
        assert out["status"] == "running"
        assert store.get_run(run["id"])["status"] == "running"
    finally:
        store.close()


def test_reasoning_effort_projection_keeps_unknown_null(tmp_path) -> None:
    """관측된 low/medium/high만 저장하고 미지 값은 NULL, 키가 없으면 기존값 보존."""
    store = _store(tmp_path)
    try:
        run = _mk_run(store)

        def project(payload: dict, seq: int) -> dict:
            ev = _event(store, etype="run_state_changed", payload=payload, seq=seq)
            rp.project_event_to_run(store, organization_id="o1", run=store.get_run(run["id"]),
                                    event=ev, received_at="2026-01-01T00:02:00+00:00")
            return store.get_run(run["id"])

        got = project({"status": "running", "reasoning_effort": "High"}, 6)
        assert got["reasoning_effort"] == "high"
        assert project({"status": "running"}, 7)["reasoning_effort"] == "high"  # 키 없음 → 보존
        got = project({"status": "running", "reasoning_effort": "ultra"}, 8)
        assert got["reasoning_effort"] is None
    finally:
        store.close()
