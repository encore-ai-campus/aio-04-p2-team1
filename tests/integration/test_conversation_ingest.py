"""대화 턴 수집 API 통합 테스트 (1209-SV02).

검증: 중복 0, 내용 변경 시 갱신, 중단 상태 저장, 재시작 후 유지,
조직·바인딩 격리, 서버 마스킹, 보존 만료 삭제, 기존 관제 집계 불변.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.security import hash_token
from agentcenter.store.db import Store

CRED = "conn-cred-conv"


@pytest.fixture()
def env(tmp_path):
    settings = Settings(
        mode="debug",
        db_path=tmp_path / "agentcenter.db",
        artifact_root=tmp_path / "artifacts",
    )
    store = Store(tmp_path / "agentcenter.db")
    app = create_app(settings=settings, store=store)
    # 앱 수명주기가 끝나면 store가 닫히므로 테스트 내내 클라이언트를 열어 둔다.
    with TestClient(app) as client:
        yield store, client, tmp_path
    store.close()


def _setup(store, name="OrgConv", cred=CRED):
    org = store.create_organization(name)
    machine = store.create_machine(str(org["id"]), "dev-box", os="linux")
    connector = store.create_connector(str(org["id"]), str(machine["id"]), hash_token(cred))
    return org, machine, connector


def _auth(cred=CRED):
    return {"Authorization": f"Bearer {cred}"}


def _turn(no: int, **over: Any) -> dict[str, Any]:
    t: dict[str, Any] = {
        "turn_key": f"t{no}",
        "turn_no": no,
        "user_text": f"질문 {no}",
        "commentary_text": ["확인했습니다.", "수정합니다."],
        "final_answer_text": f"답변 {no}",
        "status": "complete",
        "extractor_version": "ss-ext-1",
        "occurred_at": "2026-12-09T01:00:00Z",
    }
    t.update(over)
    return t


def _body(turns, **over):
    b = {"client_name": "claude-code", "session_id": "ext-sess-1", "title": "작업", "turns": turns}
    b.update(over)
    return b


def _post(c, body, key, cred=CRED):
    return c.post(
        "/api/v1/conversations/turns", json=body, headers={**_auth(cred), "Idempotency-Key": key}
    )


def test_insert_then_duplicate_then_update(env):
    store, c, _ = env
    org, _, _ = _setup(store)
    r = _post(c, _body([_turn(1), _turn(2)]), "k1")
    assert r.status_code == 200, r.text
    assert r.json()["summary"] == {"inserted": 2, "unchanged": 0, "updated": 0, "rejected": 0}
    sid = r.json()["agent_session_id"]

    # 같은 내용을 다른 멱등키로 다시 → 중복 0
    r2 = _post(c, _body([_turn(1), _turn(2)]), "k2")
    assert r2.json()["summary"] == {"inserted": 0, "unchanged": 2, "updated": 0, "rejected": 0}
    assert len(store.list_conversation_turns(sid)) == 2

    # 같은 멱등키·같은 본문 재전송은 응답 재생
    assert _post(c, _body([_turn(1), _turn(2)]), "k2").json() == r2.json()

    # 답변이 나중에 바뀌면 갱신
    r3 = _post(c, _body([_turn(2, final_answer_text="수정된 답변")]), "k3")
    assert r3.json()["summary"]["updated"] == 1
    rows = store.list_conversation_turns(sid)
    assert len(rows) == 2 and rows[1]["final_answer_text"] == "수정된 답변"
    # 안내문(리스트)은 줄바꿈으로 합쳐 저장
    assert rows[0]["commentary_text"] == "확인했습니다.\n\n수정합니다."


def test_aborted_status_and_partial_rejection(env):
    store, c, _ = env
    _setup(store)
    r = _post(
        c,
        _body([
            _turn(1, status="aborted", final_answer_text=""),
            _turn(2, status="weird"),
            _turn(3, user_text="", commentary_text="", final_answer_text=""),
            _turn(4, turn_no=0),
        ]),
        "k1",
    )
    assert r.status_code == 200
    assert r.json()["summary"] == {"inserted": 1, "unchanged": 0, "updated": 0, "rejected": 3}
    sid = r.json()["agent_session_id"]
    assert store.list_conversation_turns(sid)[0]["status"] == "aborted"


def test_in_progress_turn_is_stored_then_finalized(env):
    store, c, _ = env
    _setup(store)
    r = _post(c, _body([_turn(1, status="in_progress", final_answer_text="중간 답변")]), "k1")
    assert r.status_code == 200, r.text
    assert r.json()["summary"]["inserted"] == 1
    sid = r.json()["agent_session_id"]
    row = store.list_conversation_turns(sid)[0]
    assert row["status"] == "in_progress" and row["final_answer_text"] == "중간 답변"
    # 확정되면 같은 turn_key로 원래 상태가 와서 덮어쓴다(새 행 아님)
    r2 = _post(c, _body([_turn(1, final_answer_text="최종 답변")]), "k2")
    assert r2.json()["summary"]["updated"] == 1
    rows = store.list_conversation_turns(sid)
    assert len(rows) == 1 and rows[0]["status"] == "complete"
    assert rows[0]["final_answer_text"] == "최종 답변"
    assert rows[0]["content_hash"] != row["content_hash"]  # 벡터가 다시 만들어지는 기준


def test_envelope_errors_and_binding_claim(env):
    store, c, _ = env
    _setup(store)
    assert _post(c, {"client_name": "x", "turns": []}, "a").status_code == 422  # session_id 없음
    assert _post(c, _body("notalist"), "b").status_code == 422
    assert _post(c, _body([_turn(i) for i in range(1, 52)]), "c").status_code == 422  # 51턴
    assert _post(c, _body([_turn(1)], organization_id="other-org"), "d").status_code == 403
    # 멱등키 없으면 422
    r = c.post("/api/v1/conversations/turns", json=_body([_turn(1)]), headers=_auth())
    assert r.status_code == 422
    # connector 자격이 아니면 403
    assert c.post("/api/v1/conversations/turns", json=_body([_turn(1)]),
                  headers={"Idempotency-Key": "z"}).status_code in (401, 403)


def test_server_masks_secrets_and_does_not_store_tool_results(env):
    store, c, _ = env
    _setup(store)
    secret = "sk-abcdef1234567890ABCD"
    r = _post(
        c,
        _body([_turn(
            1,
            user_text=f"키는 {secret} 이고 password=hunter2hunter2 입니다",
            final_answer_text="Authorization: Bearer abcdefghijklmnop1234",
            tool_result="SHOULD_NOT_BE_STORED",
        )]),
        "k1",
    )
    sid = r.json()["agent_session_id"]
    row = store.list_conversation_turns(sid)[0]
    blob = " ".join(str(v) for v in row.values())
    assert secret not in blob and "hunter2hunter2" not in blob
    assert "abcdefghijklmnop1234" not in blob
    assert "SHOULD_NOT_BE_STORED" not in blob


def test_org_isolation_same_external_session(env):
    store, c, _ = env
    _setup(store, "OrgA", "cred-a")
    _setup(store, "OrgB", "cred-b")
    a = _post(c, _body([_turn(1)]), "k", "cred-a").json()["agent_session_id"]
    b = _post(c, _body([_turn(1)]), "k", "cred-b").json()["agent_session_id"]
    assert a != b
    assert len(store.list_conversation_turns(a)) == 1 and len(store.list_conversation_turns(b)) == 1


def test_persists_after_restart_and_does_not_touch_events(env):
    store, c, tmp = env
    _setup(store)
    before = store._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    sid = _post(c, _body([_turn(1)]), "k1").json()["agent_session_id"]
    assert store._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == before
    store.close()
    reopened = Store(tmp / "agentcenter.db")
    try:
        assert len(reopened.list_conversation_turns(sid)) == 1
    finally:
        reopened.close()


def test_expiry_is_session_based_and_purge_deletes(env):
    store, c, _ = env
    _setup(store)
    sid = _post(c, _body([_turn(1), _turn(2)]), "k1").json()["agent_session_id"]
    rows = store.list_conversation_turns(sid)
    # 29일 전 상태로 되돌린 뒤 새 턴이 오면 앞 턴의 만료도 함께 연장된다
    old = (datetime.now(UTC) - timedelta(days=29)).isoformat()
    with store.tx() as cx:
        cx.execute("UPDATE conversation_turns SET expires_at=?", (old,))
    _post(c, _body([_turn(3)]), "k2")
    rows = store.list_conversation_turns(sid)
    floor = (datetime.now(UTC) + timedelta(days=29)).isoformat()
    assert all(r["expires_at"] > floor for r in rows)  # 앞 턴도 약 30일로 연장
    assert len({r["expires_at"] for r in rows}) == 1
    # 만료 시각이 지난 행만 삭제
    with store.tx() as cx:
        cx.execute("UPDATE conversation_turns SET expires_at=? WHERE turn_no=1",
                   ("2000-01-01T00:00:00+00:00",))
    assert store.purge_expired_conversation_turns() == 1
    assert [r["turn_no"] for r in store.list_conversation_turns(sid)] == [2, 3]


def test_migration_recorded_and_table_created(env):
    store, _, tmp = env
    names = {m["name"] for m in store.schema_migrations()}
    assert {"conversation_turns", "conversation_vectors"} <= names
    con = sqlite3.connect(tmp / "agentcenter.db")
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(conversation_turns)")}
    finally:
        con.close()
    assert {"user_text", "commentary_text", "final_answer_text", "expires_at"} <= cols

def test_label_and_turn_no_bounds(env):
    """라벨/턴번호 상한 — 적대적 리뷰 F-1 후속.

    - client_name은 agents 행에 그대로 저장되고 agent 행은 purge되지 않는다.
      상한을 넘으면 봉투 422로 거부해야 DB 증폭을 막는다.
    - display_name 등 나머지 라벨은 잘라서 저장한다.
    - turn_no는 64비트 넘침 전에 턴 단위로 거부돼야 한다(500 아님).
    """
    store, c, _ = env
    _setup(store)
    r = _post(c, _body([_turn(1)], client_name="x" * 500), "b1")
    assert r.status_code == 422, r.text

    r = _post(c, _body([_turn(1)], display_name="d" * 500), "b2")
    assert r.status_code == 200, r.text
    stored = store._conn.execute(
        "SELECT length(client_name), length(display_name) FROM agents"
        " ORDER BY created_at DESC LIMIT 1"
    ).fetchone()
    assert tuple(stored) == (len("claude-code"), 128)

    r = _post(c, _body([_turn(1, turn_no=2**63)]), "b3")
    assert r.status_code == 200, r.text
    result = r.json()["results"][0]
    assert result["status"] == "rejected"
    assert "turn_no" in result["reason"], result
