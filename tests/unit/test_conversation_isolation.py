"""대화 수집 기기 격리 — 같은 조직의 다른 기기 세션/agent를 재사용하면 안 된다(HIGH)."""

from __future__ import annotations

import pytest

from agentcenter.services.conversations import ConversationEnvelopeError, process_turns
from agentcenter.store.db import Store


def _turn(no: int = 1) -> dict:
    return {
        "turn_key": f"t{no}",
        "turn_no": no,
        "user_text": "질문",
        "final_answer_text": "답변",
        "status": "complete",
    }


def _run(store, org_id, machine_id, payload):
    return process_turns(
        store,
        organization_id=org_id,
        machine_id=machine_id,
        connector_id="conn-src",
        payload=payload,
        max_turns=50,
        max_chars=100_000,
        retention_days=30,
    )


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "iso.db")
    try:
        yield s
    finally:
        s.close()


def _two_machines(store):
    org = store.create_organization("IsoOrg")
    m1 = store.create_machine(str(org["id"]), "m1", os="linux")
    m2 = store.create_machine(str(org["id"]), "m2", os="linux")
    return str(org["id"]), str(m1["id"]), str(m2["id"])


def test_cross_machine_session_not_reused(store):
    org_id, m1, m2 = _two_machines(store)
    a2 = store.create_agent(org_id, machine_id=m2, client_name="claude-code")
    s2 = store.create_agent_session(
        org_id, agent_id=str(a2["id"]), external_session_id="shared-ext"
    )

    out = _run(
        store,
        org_id,
        m1,
        {"session_id": "shared-ext", "client_name": "claude-code", "turns": [_turn()]},
    )

    # M1 자격으로 들어온 요청이 M2 의 agent/session 을 재사용하면 안 된다.
    assert out["agent_id"] != str(a2["id"])
    assert out["agent_session_id"] != str(s2["id"])
    assert store.list_conversation_turns(str(s2["id"])) == []


def test_explicit_agent_id_from_other_machine_rejected(store):
    org_id, m1, m2 = _two_machines(store)
    a2 = store.create_agent(org_id, machine_id=m2, client_name="claude-code")

    with pytest.raises(ConversationEnvelopeError):
        _run(
            store,
            org_id,
            m1,
            {
                "session_id": "s",
                "client_name": "claude-code",
                "agent_id": str(a2["id"]),
                "turns": [_turn()],
            },
        )
