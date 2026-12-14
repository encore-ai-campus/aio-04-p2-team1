"""DevinAdapter 단위 테스트 — kind→type 매핑, 상태 화이트리스트,
usage 키 필터링, custom:* 폴백, seq/epoch 단조성."""

from __future__ import annotations

import pytest
from connector.adapters.devin import DevinAdapter


def _record(**over):
    base = {
        "kind": "run_state_changed",
        "id": "devin-test-1",
        "occurred_at": "2025-01-01T00:00:00.000Z",
        "session_id": "sess-1",
        "run_id": "sess-1",
        "status": "running",
    }
    base.update(over)
    return base


def test_kind_mapping_all_known():
    adapter = DevinAdapter()
    cases = {
        "session_started": "session_started",
        "session_ended": "session_ended",
        "run_state_changed": "run_state_changed",
        "run_completed": "run_completed",
        "run_failed": "run_failed",
        "run_cancelled": "run_cancelled",
        "usage_reported": "usage_reported",
    }
    for kind, etype in cases.items():
        out = adapter.normalize(_record(kind=kind))
        assert out["type"] == etype, kind


def test_unknown_kind_falls_back_to_custom():
    adapter = DevinAdapter()
    out = adapter.normalize(_record(kind="weird_thing"))
    assert out["type"] == "custom:weird_thing"
    out2 = adapter.normalize(_record(kind=""))
    assert out2["type"] == "custom:unknown"


def test_status_whitelist():
    adapter = DevinAdapter()
    for s in (
        "idle",
        "queued",
        "running",
        "waiting_input",
        "waiting_approval",
        "completed",
        "failed",
        "cancelled",
        "unknown",
    ):
        out = adapter.normalize(_record(status=s))
        assert out["payload"]["status"] == s
    # 미지 상태 문자열 → unknown으로 강등(투영 오염 방지)
    out = adapter.normalize(_record(status="exploded"))
    assert out["payload"]["status"] == "unknown"
    # status 없음 → payload에 status 키 자체가 없다
    out = adapter.normalize(_record(status=None))
    assert "status" not in out["payload"]


def test_usage_key_filtering():
    adapter = DevinAdapter()
    out = adapter.normalize(
        _record(
            kind="usage_reported",
            usage={
                "input_tokens": 10,
                "output_tokens": 5,
                "cached_tokens": 2,
                "prompt": "secret prompt text",
                "evil": {"nested": True},
            },
        )
    )
    usage = out["payload"]["usage"]
    assert usage == {
        "input_tokens": 10,
        "output_tokens": 5,
        "cached_tokens": 2,
    }


def test_passthrough_fields_and_project_id():
    adapter = DevinAdapter()
    out = adapter.normalize(
        _record(
            title="fix the bug",
            doing="editing file",
            project="myrepo",
            response_model="claude-x",
            requested_model="devin-large",
            provider_family="cognition",
            surface="devin-cli",
            evidence="devin-cli",
        )
    )
    p = out["payload"]
    assert p["title"] == "fix the bug"
    assert p["doing"] == "editing file"
    assert p["project"] == "myrepo"
    assert p["response_model"] == "claude-x"
    assert p["requested_model"] == "devin-large"
    assert p["provider_family"] == "cognition"
    assert p["surface"] == "devin-cli"
    assert p["evidence"] == "devin-cli"
    assert out["project_id"] == "myrepo"


def test_source_sequence_explicit_and_monotonic():
    adapter = DevinAdapter()
    out = adapter.normalize(_record(source_sequence=41))
    assert out["source_sequence"] == 41
    # 명시 없으면 내부 카운터 — 단조 증가
    seqs = [adapter.normalize(_record(kind="session_started"))["source_sequence"] for _ in range(3)]
    assert seqs == sorted(seqs) and len(set(seqs)) == 3


def test_source_epoch_stable_per_instance():
    a = DevinAdapter()
    b = DevinAdapter()
    assert a.source_epoch == a.normalize(_record())["source_epoch"]
    assert a.source_epoch != b.source_epoch
    assert len(a.source_epoch) == 32


def test_record_must_be_dict():
    adapter = DevinAdapter()
    with pytest.raises(ValueError):
        adapter.normalize("not a dict")  # type: ignore[arg-type]


def test_client_name_in_payload():
    adapter = DevinAdapter()
    out = adapter.normalize(_record())
    assert out["payload"]["client_name"] == "devin"
    custom = DevinAdapter(client_name="devin-test")
    assert custom.normalize(_record())["payload"]["client_name"] == "devin-test"


def test_envelope_fields():
    adapter = DevinAdapter()
    out = adapter.normalize(_record())
    assert out["id"] == "devin-test-1"
    assert out["occurred_at"] == "2025-01-01T00:00:00.000Z"
    assert out["session_id"] == "sess-1"
    assert out["run_id"] == "sess-1"
    assert out["type"] == "run_state_changed"
    assert out["source_epoch"]
