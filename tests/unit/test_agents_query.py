"""US3 단위 테스트 — agents 조회 응답·증거 등급 (T027, UT-028).

검증: evidence 5등급 표현, null/unknown 보존, model_label(별칭)≠
response_model(실측) 분리, connection_state는 호출부 계산값 주입.
"""

from __future__ import annotations

from agentcenter.services.agents import agent_response


def _agent(**over):
    base = {
        "id": "a1",
        "organization_id": "o1",
        "machine_id": "m1",
        "client_id": "",
        "client_name": "claude-code",
        "provider_family": "anthropic",
        "surface": "cli",
        "display_name": "Claude Code",
        "registration_mode": "connector",
        "model_label": "claude-alias",
        "reported_work_status": None,
        "evidence": "observed",
        "confirmed_by": None,
        "last_confirmed_at": None,
        "response_model": None,
        "connection_state": None,
        "last_seen_at": "2026-01-01T00:00:00+00:00",
        "version": 1,
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }
    base.update(over)
    return base


def test_agent_response_evidence_grades() -> None:
    """5등급 evidence가 그대로 노출된다 — 서버가 승격하지 않는다."""
    for grade in ("observed", "configured", "manual", "inferred", "unknown"):
        view = agent_response(_agent(evidence=grade), "online")
        assert view["evidence"] == grade


def test_model_label_is_not_response_model() -> None:
    """UT-028 — 별칭(model_label)과 실제 응답 모델은 별개 필드.
    response_model 미수집은 null이며 0·별칭으로 대체되지 않는다."""
    view = agent_response(_agent(model_label="claude-alias",
                                 response_model=None), "online")
    assert view["model_label"] == "claude-alias"
    assert view["response_model"] is None
    # 실측 응답 모델이 있으면 그대로 노출.
    view2 = agent_response(_agent(response_model="claude-opus-4"), "stale")
    assert view2["response_model"] == "claude-opus-4"
    assert view2["model_label"] == "claude-alias"


def test_connection_state_is_injected_not_stored() -> None:
    """connection_state는 저장 컬럼이 아니라 계산값 — 저장값이 있어도
    주입된 값이 응답에 쓰인다."""
    view = agent_response(_agent(connection_state="offline"), "online")
    assert view["connection_state"] == "online"


def test_manual_agent_fields() -> None:
    """수동 등록 항목 — confirmed_by/last_confirmed_at/response_model=null."""
    view = agent_response(
        _agent(registration_mode="manual", evidence="manual",
               confirmed_by="user:1", last_confirmed_at="2026-01-02T00:00:00+00:00",
               response_model=None),
        "unregistered",
    )
    assert view["registration_mode"] == "manual"
    assert view["evidence"] == "manual"
    assert view["confirmed_by"] == "user:1"
    assert view["last_confirmed_at"] == "2026-01-02T00:00:00+00:00"
    assert view["response_model"] is None
    assert view["connection_state"] == "unregistered"
