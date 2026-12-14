"""spec 005 adversarial-review 수정 검증 — ingestion/run_projection/store.

검증:
- validate_event_item: type CR/LF·길이 캡, occurred_at ISO8601, 식별자 캡.
- payload_hash: dict와 동등 JSON 문자열 payload가 같은 해시(오탐 충돌 방지).
- check-then-act 경합: INSERT UNIQUE 진 쪽이 duplicate/conflict로 판정.
- run_projection: 미지 type은 워터마크를 전진시키지 않고, 결측 epoch/seq가
  기존 워터마크를 지우지 않는다. terminal CAS 가드.
- list_run_events 최신 N건, purge_events_older_than, usage cost 검증.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from typing import Any

import pytest

from agentcenter.services import ingestion
from agentcenter.services import run_projection as rp
from agentcenter.services import usage as usage_svc
from agentcenter.store.db import Store


def _store(tmp_path) -> Store:
    return Store(tmp_path / "t.db")


def test_usage_equal_timestamp_preserves_receive_order(tmp_path):
    store = _store(tmp_path)
    try:
        for cursor, uid in ((1, "z-first"), (2, "a-second")):
            event = store.insert_event(
                organization_id="o1", connector_id="c1", event_id=f"u{cursor}",
                type="usage_reported", occurred_at="2026-12-09T00:00:00Z",
                received_at="2026-12-09T00:00:00Z", payload="{}", payload_hash="h",
                receive_cursor=cursor,
            )
            store.insert_usage_record(organization_id="o1", run_id="run",
                                      event_id=event["id"], input_tokens=cursor)
            with store.tx() as con:
                con.execute("UPDATE usage_records SET id=?,created_at=? WHERE event_id=?",
                            (uid, "2026-12-09T00:00:00Z", event["id"]))
        assert [r["id"] for r in store.list_usage_for_run("o1", "run")] == [
            "z-first", "a-second",
        ]
    finally:
        store.close()


def _item(**over: Any) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "id": "e1",
        "occurred_at": "2026-12-02T01:00:00Z",
        "type": "run_state_changed",
        "payload": {"status": "running"},
    }
    ev.update(over)
    return ev


def _ingest_rows(store):
    tables = ("agents", "agent_sessions", "runs", "events", "usage_records", "domain_counters")
    return {table: sorted((dict(row) for row in store._conn.execute(
        f"SELECT * FROM {table}",  # noqa: S608 — fixed test table names
    ).fetchall()), key=lambda row: json.dumps(row, sort_keys=True)) for table in tables}


@pytest.mark.parametrize("stage", ["before", "after"])
def test_usage_failure_rolls_back_whole_event_then_retry(tmp_path, monkeypatch, stage):
    store = _store(tmp_path)
    item = _item(type="usage_reported", session_id="atomic-session", run_id="atomic-run",
                 payload={"client_name": "atomic-client", "title": "must roll back",
                          "usage": {"input_tokens": 11, "output_tokens": 6,
                                    "cached_tokens": 2}})
    original = store.insert_usage_record

    def fail(**kwargs):
        if stage == "after":
            original(**kwargs)  # inner tx/savepoint must not commit the outer event
        raise sqlite3.OperationalError("synthetic usage write failure")

    try:
        before = _ingest_rows(store)
        monkeypatch.setattr(store, "insert_usage_record", fail)
        result = ingestion.process_batch(store, organization_id="o1", machine_id="m1",
                                         connector_id="c1", events=[item], max_payload_bytes=4096)
        assert result["results"][0]["reason"] == "internal_error"
        assert _ingest_rows(store) == before
        monkeypatch.setattr(store, "insert_usage_record", original)
        assert ingestion.process_event(store, organization_id="o1", machine_id="m1",
                                       connector_id="c1", item=item,
                                       max_payload_bytes=4096)["status"] == "accepted"
        saved = _ingest_rows(store)
        assert len(saved["events"]) == len(saved["usage_records"]) == 1
        assert saved["usage_records"][0]["input_tokens"] == 11
        assert ingestion.process_event(store, organization_id="o1", machine_id="m1",
                                       connector_id="c1", item=item,
                                       max_payload_bytes=4096)["status"] == "duplicate"
        assert _ingest_rows(store) == saved
    finally:
        store.close()


def test_concurrent_usage_on_independent_stores_is_once(tmp_path):
    stores = [Store(tmp_path / "shared-copy.db") for _ in range(4)]
    barrier = threading.Barrier(4)
    results, errors = [], []
    item = _item(type="usage_reported", session_id="s", run_id="r", payload={
        "client_name": "atomic-client", "usage": {"input_tokens": 11, "output_tokens": 6},
    })

    def worker(store):
        try:
            barrier.wait(timeout=10)
            results.append(ingestion.process_event(
                store, organization_id="o1", machine_id="m1", connector_id="c1",
                item=item, max_payload_bytes=4096,
            )["status"])
        except Exception as exc:  # noqa: BLE001 — capture worker failures
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(store,)) for store in stores]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert not any(thread.is_alive() for thread in threads)
        assert not errors, errors
        assert sorted(results) == ["accepted", "duplicate", "duplicate", "duplicate"]
        rows = _ingest_rows(stores[0])
        assert len(rows["events"]) == len(rows["usage_records"]) == 1
        assert len(rows["agents"]) == len(rows["agent_sessions"]) == len(rows["runs"]) == 1
    finally:
        for store in stores:
            store.close()


# ---------------- validate_event_item ----------------


def test_validate_rejects_crlf_and_long_type() -> None:
    assert ingestion.validate_event_item(
        _item(type="run_state_changed\nevent: injected"), max_payload_bytes=1024
    ) is not None
    assert ingestion.validate_event_item(
        _item(type="x" * 200), max_payload_bytes=1024
    ) is not None
    assert ingestion.validate_event_item(
        _item(type="custom:ok"), max_payload_bytes=1024
    ) is None


def test_validate_rejects_bad_occurred_at_and_long_ids() -> None:
    assert ingestion.validate_event_item(
        _item(occurred_at="not-a-date"), max_payload_bytes=1024
    ) is not None
    assert ingestion.validate_event_item(
        _item(session_id="s" * 300), max_payload_bytes=1024
    ) is not None
    assert ingestion.validate_event_item(
        _item(run_id="r" * 300), max_payload_bytes=1024
    ) is not None


def _step(**over: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "step_key": "call-1",
        "name": "Bash",
        "status": "completed",
        "kind": "tool",
        "duration_ms": 12,
        "attempt": 0,
    }
    payload.update(over)
    return _item(type="run_step", payload=payload)


def test_validate_accepts_run_step_contract() -> None:
    assert ingestion.validate_event_item(_step(), max_payload_bytes=4096) is None


def test_validate_run_step_rejects_bad_shape() -> None:
    for bad in (
        _step(status="running"),
        _step(step_key=""),
        _step(error="x" * 301),
        _step(duration_ms=-1),
        _step(duration_ms=True),
        _step(attempt=True),
        _item(type="run_step", payload="not json"),
    ):
        assert ingestion.validate_event_item(bad, max_payload_bytes=4096) is not None


# ---------------- payload_hash 정규화 ----------------


def test_payload_hash_dict_vs_json_string(tmp_path) -> None:
    """dict {"a":1}과 문자열 '{"a":1}'은 같은 해시 — 재전송이 conflict가
    아니라 duplicate가 된다."""
    store = _store(tmp_path)
    try:
        r1 = ingestion.process_event(
            store, organization_id="o1", machine_id="m1", connector_id="c1",
            item=_item(payload={"a": 1}), max_payload_bytes=1024,
        )
        assert r1["status"] in ("accepted", "unresolved")
        r2 = ingestion.process_event(
            store, organization_id="o1", machine_id="m1", connector_id="c1",
            item=_item(payload='{"a": 1}'), max_payload_bytes=1024,
        )
        assert r2["status"] == "duplicate"
        # 실제로 다른 payload는 여전히 conflict.
        r3 = ingestion.process_event(
            store, organization_id="o1", machine_id="m1", connector_id="c1",
            item=_item(payload={"a": 2}), max_payload_bytes=1024,
        )
        assert r3["status"] == "conflict"
    finally:
        store.close()


# ---------------- check-then-act 경합 ----------------


def _winner_hash(payload: Any) -> str:
    return ingestion._canonical_payload_hash(payload)


def test_insert_race_falls_back_to_duplicate(tmp_path, monkeypatch) -> None:
    """사전 조회 이후 INSERT가 UNIQUE에 져도 승자 행을 읽어 duplicate로
    판정한다(배치 중간 500 방지)."""
    store = _store(tmp_path)
    try:
        payload = {"status": "running"}
        winner = {
            "payload_hash": _winner_hash(payload),
            "receive_cursor": 41,
        }
        calls = iter([None, winner])
        monkeypatch.setattr(
            store, "get_event_by_connector_event",
            lambda c, e: next(calls, winner),
        )

        def _boom(**kw: Any) -> dict[str, Any]:
            raise sqlite3.IntegrityError("UNIQUE constraint failed")

        monkeypatch.setattr(store, "insert_event", _boom)
        out = ingestion.process_event(
            store, organization_id="o1", machine_id="m1", connector_id="c1",
            item=_item(payload=payload), max_payload_bytes=1024,
        )
        assert out["status"] == "duplicate"
        assert out["receive_cursor"] == 41
    finally:
        store.close()


def test_insert_race_conflict_when_payload_differs(tmp_path, monkeypatch) -> None:
    store = _store(tmp_path)
    try:
        winner = {"payload_hash": "different-hash", "receive_cursor": 7}
        calls = iter([None, winner])
        monkeypatch.setattr(
            store, "get_event_by_connector_event",
            lambda c, e: next(calls, winner),
        )
        monkeypatch.setattr(
            store, "insert_event",
            lambda **kw: (_ for _ in ()).throw(
                sqlite3.IntegrityError("UNIQUE")
            ),
        )
        out = ingestion.process_event(
            store, organization_id="o1", machine_id="m1", connector_id="c1",
            item=_item(payload={"status": "running"}), max_payload_bytes=1024,
        )
        assert out["status"] == "conflict"
    finally:
        store.close()


def test_concurrent_same_event_batch_no_500(tmp_path) -> None:
    """동일 event_id를 4스레드가 동시에 처리 — 1 accepted + 3 duplicate,
    예외 없이 부분 수용 계약 유지."""
    store = _store(tmp_path)
    try:
        item = _item(id="race-1", payload={"client_name": "cli-x"})
        barrier = threading.Barrier(4)
        results: list[dict[str, Any]] = []
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                barrier.wait(timeout=10)
                out = ingestion.process_batch(
                    store, organization_id="o1", machine_id="m1",
                    connector_id="c1", events=[dict(item)],
                    max_payload_bytes=1024,
                )
                results.extend(out["results"])
            except BaseException as e:  # noqa: BLE001 — 테스트 수집용
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        assert not errors, errors
        assert len(results) == 4
        statuses = sorted(r["status"] for r in results)
        assert statuses == ["accepted", "duplicate", "duplicate", "duplicate"]
        cnt = store._conn.execute(
            "SELECT COUNT(*) c FROM events WHERE connector_id='c1' AND event_id='race-1'"
        ).fetchone()
        assert int(cnt["c"] if isinstance(cnt, dict) else cnt[0]) == 1
        # connector-mode agent도 정확히 1개 — dedupe 경합 흡수.
        acnt = store._conn.execute(
            "SELECT COUNT(*) c FROM agents WHERE client_name='cli-x'"
        ).fetchone()
        assert int(acnt["c"] if isinstance(acnt, dict) else acnt[0]) == 1
    finally:
        store.close()


# ---------------- run_projection 워터마크 ----------------


def _mk_run(store, *, status: str = "running", seq: Any = 5,
            epoch: str = "ep1") -> dict[str, Any]:
    agent = store.create_agent("o1", machine_id="m1", client_name="cli",
                               registration_mode="connector")
    sess = store.create_agent_session("o1", agent_id=agent["id"],
                                      external_session_id="s1")
    return store.create_run(
        "o1", session_id=sess["id"], external_run_id="r1",
        status=status, last_source_epoch=epoch,
        last_source_sequence=seq, last_observed_at="2026-01-01T00:00:00+00:00",
    )


def _ev(store, *, etype: str, payload: dict, seq: Any = 6,
        epoch: str = "ep1") -> dict[str, Any]:
    return store.insert_event(
        organization_id="o1", connector_id="c1",
        event_id=f"ev-{etype}-{seq}-{epoch}-{payload}",
        type=etype, occurred_at="2026-01-01T00:01:00+00:00",
        received_at="2026-01-01T00:01:01+00:00",
        source_epoch=epoch, source_sequence=seq,
        payload=json.dumps(payload), payload_hash="h",
        receive_cursor=store.next_domain_counter(store._EVENTS_CURSOR_COUNTER),
    )


def _project(store, run, ev) -> dict[str, Any]:
    return rp.project_event_to_run(
        store, organization_id="o1", run=run, event=ev,
        received_at="2026-01-01T00:02:00+00:00",
    )


def test_unknown_type_does_not_advance_watermark(tmp_path) -> None:
    """미지 type은 워터마크를 전진시키지 않는다 — 지연된 실제 이벤트가
    stale로 오판되지 않게."""
    store = _store(tmp_path)
    try:
        run = _mk_run(store, seq=5, epoch="ep1")
        ev = _ev(store, etype="custom:metric", payload={"x": 1}, seq=99)
        _project(store, run, ev)
        fresh = store.get_run(run["id"])
        assert fresh["status"] == "running"
        assert fresh["last_source_epoch"] == "ep1"
        assert int(fresh["last_source_sequence"]) == 5  # 99로 전진 안 함
        # 지연된 실제 이벤트(seq=6)는 여전히 투영된다.
        ev2 = _ev(store, etype="run_state_changed",
                  payload={"status": "waiting_input"}, seq=6)
        _project(store, run, ev2)
        assert store.get_run(run["id"])["status"] == "waiting_input"
    finally:
        store.close()


def test_missing_epoch_seq_does_not_null_watermark(tmp_path) -> None:
    """epoch/sequence 결측 이벤트가 기존 워터마크를 NULL/""로 덮지 않는다."""
    store = _store(tmp_path)
    try:
        run = _mk_run(store, seq=5, epoch="ep1")
        ev = _ev(store, etype="run_state_changed",
                 payload={"status": "running"}, seq=None, epoch="")
        _project(store, run, ev)
        fresh = store.get_run(run["id"])
        assert fresh["last_source_epoch"] == "ep1"
        assert int(fresh["last_source_sequence"]) == 5
    finally:
        store.close()


def test_epoch_change_resets_sequence_watermark(tmp_path) -> None:
    """epoch 변경 + sequence 결측 → sequence는 NULL로 리셋(교차 epoch
    비교 방지)."""
    store = _store(tmp_path)
    try:
        run = _mk_run(store, seq=100, epoch="ep-old")
        ev = _ev(store, etype="run_state_changed",
                 payload={"status": "running"}, seq=None, epoch="ep-new")
        _project(store, run, ev)
        fresh = store.get_run(run["id"])
        assert fresh["last_source_epoch"] == "ep-new"
        assert fresh["last_source_sequence"] is None
    finally:
        store.close()


def test_terminal_cas_blocks_concurrent_status_change(tmp_path) -> None:
    """update_run_projection의 WHERE 가드 — terminal 행의 status 변경은
    rowcount=0으로 차단되고 현재 행이 반환된다."""
    store = _store(tmp_path)
    try:
        run = _mk_run(store, status="completed")
        out = store.update_run_projection(run["id"], status="failed")
        assert out is not None
        assert out["status"] == "completed"  # 덮어쓰지 않음
        # 동일 status 재기록(멱등)은 허용 — version은 증가.
        out2 = store.update_run_projection(run["id"], status="completed")
        assert out2 is not None and out2["status"] == "completed"
        # status 없는 갱신(last_observed_at)은 terminal에서도 허용.
        out3 = store.update_run_projection(
            run["id"], last_observed_at="2026-02-01T00:00:00+00:00"
        )
        assert out3 is not None
        assert out3["last_observed_at"] == "2026-02-01T00:00:00+00:00"
        # 비종료 → terminal 전이는 정상 허용 — 별도 세션/Run으로 만든다
        # (_mk_run은 동일 dedupe 키를 쓰므로 재사용 불가).
        agent2 = store.create_agent("o1", machine_id="m2", client_name="cli2",
                                    registration_mode="connector")
        sess2 = store.create_agent_session("o1", agent_id=agent2["id"],
                                           external_session_id="s2")
        run_b = store.create_run(
            "o1", session_id=sess2["id"], external_run_id="r2",
            status="running",
        )
        out4 = store.update_run_projection(run_b["id"], status="completed")
        assert out4 is not None and out4["status"] == "completed"
    finally:
        store.close()


# ---------------- store 조회/정리 ----------------


def test_list_run_events_returns_latest_n_asc(tmp_path) -> None:
    """이벤트가 limit을 넘으면 최신 N건을 ASC로 반환 — 최신이 잘리지 않는다."""
    store = _store(tmp_path)
    try:
        agent = store.create_agent("o1", machine_id="m1", client_name="cli",
                                   registration_mode="connector")
        sess = store.create_agent_session("o1", agent_id=agent["id"],
                                          external_session_id="s1")
        run = store.create_run("o1", session_id=sess["id"], external_run_id="r1")
        # run_id 해석이 필요한 이벤트를 직접 insert — resolved_run_id로 조회.
        for i in range(5):
            store.insert_event(
                organization_id="o1", connector_id="c1", event_id=f"h{i}",
                resolved_run_id=run["id"], type="run_state_changed",
                occurred_at="2026-01-01T00:00:00+00:00",
                received_at="2026-01-01T00:00:00+00:00",
                payload="{}", payload_hash="h",
                receive_cursor=store.next_domain_counter(
                    store._EVENTS_CURSOR_COUNTER),
            )
        out = store.list_run_events("o1", run["id"], limit=3)
        assert len(out) == 3
        cursors = [int(e["receive_cursor"]) for e in out]
        assert cursors == sorted(cursors)
        # 최신 3건(h2,h3,h4) — h0,h1은 잘린다.
        assert [e["event_id"] for e in out] == ["h2", "h3", "h4"]
    finally:
        store.close()


def test_purge_events_older_than(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        for i, ts in enumerate(
            ["2020-01-01T00:00:00+00:00", "2020-01-02T00:00:00+00:00",
             "2999-01-01T00:00:00+00:00"]
        ):
            store.insert_event(
                organization_id="o1", connector_id="c1", event_id=f"p{i}",
                type="t", occurred_at=ts, received_at=ts,
                payload="{}", payload_hash="h",
                receive_cursor=store.next_domain_counter(
                    store._EVENTS_CURSOR_COUNTER),
            )
        deleted = store.purge_events_older_than("2021-01-01T00:00:00+00:00")
        assert deleted == 2
        remaining = store._conn.execute(
            "SELECT COUNT(*) c FROM events"
        ).fetchone()
        assert int(remaining["c"] if isinstance(remaining, dict) else remaining[0]) == 1
    finally:
        store.close()


# ---------------- usage cost 검증 ----------------


def test_usage_cost_rejects_non_numeric(tmp_path) -> None:
    store = _store(tmp_path)
    try:
        agent = store.create_agent("o1", machine_id="m1", client_name="cli",
                                   registration_mode="connector")
        sess = store.create_agent_session("o1", agent_id=agent["id"],
                                          external_session_id="s1")
        run = store.create_run("o1", session_id=sess["id"], external_run_id="r1")
        ev_row = store.insert_event(
            organization_id="o1", connector_id="c1", event_id="u1",
            type="usage_reported", occurred_at="2026-01-01T00:00:00+00:00",
            received_at="2026-01-01T00:00:00+00:00",
            payload=json.dumps({"usage": {"input_tokens": 3,
                                          "estimated_cost": {"bad": "dict"}}}),
            payload_hash="h",
            receive_cursor=store.next_domain_counter(store._EVENTS_CURSOR_COUNTER),
        )
        usage_svc.record_usage_event(
            store, organization_id="o1", run_id=run["id"], event_row=ev_row
        )
        usage = store.list_usage_for_run("o1", run["id"])
        assert len(usage) == 1
        assert usage[0]["estimated_cost"] is None  # 비수치 → 미기록
        assert usage[0]["input_tokens"] == 3
        # 유효 문자열 비용은 유지.
        ev_row2 = store.insert_event(
            organization_id="o1", connector_id="c1", event_id="u2",
            type="usage_reported", occurred_at="2026-01-01T00:00:00+00:00",
            received_at="2026-01-01T00:00:00+00:00",
            payload=json.dumps({"usage": {"estimated_cost": "0.0123"}}),
            payload_hash="h",
            receive_cursor=store.next_domain_counter(store._EVENTS_CURSOR_COUNTER),
        )
        usage_svc.record_usage_event(
            store, organization_id="o1", run_id=run["id"], event_row=ev_row2
        )
        usage2 = store.list_usage_for_run("o1", run["id"])
        assert usage2[-1]["estimated_cost"] == "0.0123"
    finally:
        store.close()


def test_source_sequence_bigint_bounds_and_bool():
    """재검증 High — PG int4 오버플로 방지: 64비트 경계·bool 거부."""
    from agentcenter.services import ingestion as ing

    base = {"id": "e", "occurred_at": "2026-01-01T00:00:00Z",
            "type": "run_state_changed"}
    assert ing.validate_event_item(
        {**base, "source_sequence": 2**40}, max_payload_bytes=1024) is None
    assert ing.validate_event_item(
        {**base, "source_sequence": 2**63 - 1}, max_payload_bytes=1024) is None
    assert ing.validate_event_item(
        {**base, "source_sequence": -(2**63)}, max_payload_bytes=1024) is None
    assert ing.validate_event_item(
        {**base, "source_sequence": 2**63}, max_payload_bytes=1024)
    assert ing.validate_event_item(
        {**base, "source_sequence": True}, max_payload_bytes=1024)


def test_occurred_at_length_cap():
    from agentcenter.services import ingestion as ing

    base = {"id": "e", "occurred_at": "2026-01-01T00:00:00Z",
            "type": "run_state_changed"}
    long_ts = "2026-01-01T00:00:00." + "1" * 100 + "Z"
    assert ing.validate_event_item(
        {**base, "occurred_at": long_ts}, max_payload_bytes=1024)


def test_process_batch_item_isolation_on_store_error(tmp_path):
    """재검증 — store 계층 예외가 나도 그 항목만 rejected, 배치는 계속."""
    from agentcenter.services import ingestion as ing

    store = _store(tmp_path)
    calls = {"n": 0}
    orig = store.insert_event

    def flaky(**kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated store failure")
        return orig(**kw)

    store.insert_event = flaky  # type: ignore[method-assign]
    try:
        item = {"id": "e1", "occurred_at": "2026-01-01T00:00:00Z",
                "type": "custom:x"}
        out = ing.process_batch(
            store, organization_id="o1", machine_id="m1",
            connector_id="c1", events=[item, dict(item, id="e2")],
            max_payload_bytes=1024,
        )
        statuses = [r["status"] for r in out["results"]]
        assert "rejected" in statuses
        assert out["summary"]["rejected"] >= 1
        assert len(out["results"]) == 2
    finally:
        store.insert_event = orig  # type: ignore[method-assign]
        store.close()


# ---------------- receive_cursor 원자성 (RevStore F2) ----------------


def test_receive_cursor_committed_as_contiguous_prefix(tmp_path) -> None:
    """커서 할당과 INSERT가 분리되면 폴러가 이벤트를 영구 유실한다.

    항목 전체가 쓰기 트랜잭션이므로 B는 A가 끝날 때까지 기다린다.
    별도 읽기 연결에서 미커밋 항목이 보이지 않고, A 뒤의 커서로
    전진한 폴러가 B 커밋 이후 B를 놓치지 않는지 확인한다."""
    store = _store(tmp_path)
    reader = _store(tmp_path)
    org = "o1"
    paused = {tag: threading.Event() for tag in ("a", "b")}
    release = {tag: threading.Event() for tag in ("a", "b")}
    orig = store.insert_event
    out: dict[str, dict[str, Any]] = {}
    errors: list[Exception] = []

    def gated(**kw: Any) -> dict[str, Any]:
        tag = kw["event_id"]
        paused[tag].set()
        assert release[tag].wait(timeout=10)
        return orig(**kw)

    def _ingest(tag: str) -> None:
        try:
            out[tag] = ingestion.process_event(
                store, organization_id=org, machine_id="m1", connector_id="c1",
                item=_item(id=tag), max_payload_bytes=1024,
            )
        except Exception as exc:  # noqa: BLE001 — capture worker failures
            errors.append(exc)

    store.insert_event = gated  # type: ignore[method-assign]
    ta = threading.Thread(target=_ingest, args=("a",))
    tb = threading.Thread(target=_ingest, args=("b",))
    try:
        ta.start()
        assert paused["a"].wait(timeout=10)
        tb.start()
        assert reader.max_receive_cursor(org) is None
        release["a"].set()
        assert paused["b"].wait(timeout=10)
        observed = reader.max_receive_cursor(org)
        assert observed == 1
        assert [row["event_id"] for row in reader.list_events(org)] == ["a"]
        release["b"].set()
        ta.join(timeout=10)
        tb.join(timeout=10)
        assert not ta.is_alive() and not tb.is_alive()
        assert not errors, errors
        late = reader.list_events(org, after_cursor=observed, limit=100)
        assert [e["event_id"] for e in late] == ["b"]
        rows = reader.list_events(org, after_cursor=0, limit=100)
        assert [int(r["receive_cursor"]) for r in rows] == [1, 2]
    finally:
        for event in release.values():
            event.set()
        for thread in (ta, tb):
            if thread.ident is not None:
                thread.join(timeout=10)
        store.insert_event = orig  # type: ignore[method-assign]
        store.close()
        reader.close()
