"""US6 계약 테스트 — fake adapter가 생성하는 이벤트 봉투 검증 (T047).

실제 플랫폼(Claude Code/Codex 등) 수집 검수와 분리된 계약 계층 테스트다
(12 §6, spec FR-OBS-021). fake adapter는 06_API §5 예시와 동일한 정규화
봉투 `{id, occurred_at, session_id, run_id, type, source_sequence,
source_epoch, payload}`를 생성하고, 서버 측 검증·투영 규칙이 그 봉투를
올바르게 처리하는지 확인한다. 실제 기기 검증(IT-022)은 별도 NOT RUN.
"""

from __future__ import annotations

from agentcenter.services import ingestion, run_projection
from agentcenter.store.db import Store


class FakeAdapter:
    """테스트용 최소 어댑터 — 플랫폼 원본 이벤트를 정규화 봉투로 변환.

    실제 어댑터는 플랫폼 고유 로그/상태를 읽어 이 봉투를 만들 뿐,
    조직·머신·connector 식별은 절대 넣지 않는다(서버가 credential에서
    도출 — FR-OBS-001)."""

    def __init__(self, client_name: str = "fake-client") -> None:
        self.client_name = client_name
        self._seq = 0
        self._epoch = "fake-proc-1"

    def emit(self, etype: str, payload: dict, *, run_id: str = "run-1",
             session_id: str = "sess-1") -> dict:
        self._seq += 1
        body = dict(payload)
        body.setdefault("client_name", self.client_name)
        return {
            "id": f"evt-{self._seq:04d}",
            "occurred_at": "2026-12-02T01:00:00Z",
            "session_id": session_id,
            "run_id": run_id,
            "type": etype,
            "source_sequence": self._seq,
            "source_epoch": self._epoch,
            "payload": body,
        }


def test_fake_adapter_envelope_passes_validation() -> None:
    adapter = FakeAdapter()
    ev = adapter.emit("run_state_changed", {"status": "running"})
    assert ingestion.validate_event_item(ev, max_payload_bytes=32768) is None
    # 필수 필드 누락은 거부.
    bad = dict(ev)
    del bad["occurred_at"]
    assert ingestion.validate_event_item(bad, max_payload_bytes=32768)


def test_fake_adapter_full_flow_projection(tmp_path) -> None:
    """adapter 이벤트열 → 배치 처리 → run 상태·usage·이력 투영."""
    store = Store(tmp_path / "t.db")
    try:
        adapter = FakeAdapter("fake-cli")
        events = [
            adapter.emit("session_started", {}),
            adapter.emit("run_created", {"status": "queued"}),
            adapter.emit("run_state_changed", {"status": "running",
                                               "requested_model": "alias",
                                               "response_model": "model-x"}),
            adapter.emit("usage_reported", {"usage": {"input_tokens": 3,
                                                     "output_tokens": 2}}),
            adapter.emit("run_state_changed", {"status": "completed"}),
        ]
        out = ingestion.process_batch(
            store,
            organization_id="o1",
            machine_id="m1",
            connector_id="c1",
            events=events,
            max_payload_bytes=32768,
        )
        assert out["summary"]["accepted"] == 5
        assert out["summary"]["rejected"] == 0

        run = store._conn.execute("SELECT * FROM runs").fetchone()
        assert run["status"] == "completed"
        assert run["requested_model"] == "alias"
        assert run["response_model"] == "model-x"
        assert run["model_evidence"] == "observed"

        usage = store.list_usage_for_run("o1", run["id"])
        assert len(usage) == 1
        assert usage[0]["input_tokens"] == 3

        # 이벤트 5건 모두 receive_cursor 순서대로 저장.
        rows = store.list_events("o1", limit=10)
        assert [r["receive_cursor"] for r in rows] == sorted(
            (r["receive_cursor"] for r in rows), reverse=True
        )
        assert len(rows) == 5

        # 재전송 배치 — 전부 duplicate, 투영 재실행 없음.
        out2 = ingestion.process_batch(
            store,
            organization_id="o1",
            machine_id="m1",
            connector_id="c1",
            events=events,
            max_payload_bytes=32768,
        )
        assert out2["summary"]["duplicate"] == 5
        assert store._conn.execute("SELECT COUNT(*) c FROM events").fetchone()["c"] == 5
    finally:
        store.close()


def test_mapping_table_documented_contract() -> None:
    """T026 — 매핑표 상수가 문서화된 계약과 일치하는지 회귀 고정."""
    assert set(run_projection.RUN_STATUSES) == {
        "unknown", "idle", "queued", "running", "waiting_input",
        "waiting_approval", "completed", "failed", "cancelled",
    }
    assert set(run_projection.TERMINAL_RUN_STATUSES) == {
        "completed", "failed", "cancelled",
    }
    # usage 이벤트는 상태를 바꾸지 않는다.
    assert run_projection.target_status_for("usage_reported", {}) is None
    # 미지 type도 투영하지 않는다(이력만).
    assert run_projection.target_status_for("mystery", {}) is None
    # 잘못된 payload.status는 투영하지 않는다.
    assert run_projection.target_status_for("run_state_changed",
                                            {"status": "bogus"}) is None
    assert run_projection.target_status_for("run_completed", {}) == "completed"
