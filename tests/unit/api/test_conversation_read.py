"""GET /api/v1/conversations/turns — 대화 턴 조회 API (conversation-read-v1).

계약:
- 세션 쿠키 필요(없으면 401), 커넥터 자격은 403.
- 조직 스코프: 다른 조직 세션은 404(존재 비공개), 최근 목록에도 섞이지 않는다.
- 본문 열람: operator(또는 API 키)는 조직 전체, 그 외 멤버는 본인 소유 기기의 턴만.
  남의 세션은 200 + items=[] + restricted=true.
- 보존 만료(expires_at 경과) 턴은 보이지 않는다.
- 세션 모드는 turn_no ASC 커서 페이지, 최근 모드는 updated_at DESC + 본문 미리보기.
- 허용된 조회는 conversation_turns_read 감사 행을 남기되 본문은 남기지 않는다.
"""

from __future__ import annotations

import secrets
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.security import SESSION_COOKIE, hash_token
from agentcenter.services.conversations import process_turns
from agentcenter.store.db import Store

URL = "/api/v1/conversations/turns"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "api.db")
    app = create_app(settings=Settings(mode="debug", db_path=tmp_path / "api.db"), store=store)
    with TestClient(app) as client:
        yield store, client
    store.close()


def _user(store: Store, org_id: str, sub: str, role: str) -> tuple[str, dict[str, str]]:
    user = store.upsert_oidc_user("https://idp.test", sub, display_name=sub, email=f"{sub}@x.test")
    uid = str(user["id"])
    store.ensure_membership(org_id, uid, role=role)
    token = "sess_" + secrets.token_hex(12)
    store.create_session(uid, hash_token(token), org_id=org_id)
    return uid, {"Cookie": f"{SESSION_COOKIE}={token}"}


def _exec(store: Store, sql: str, params: tuple) -> None:
    with store.tx() as c:
        c.execute(sql, params)


def _turn(no: int, **over: Any) -> dict[str, Any]:
    t: dict[str, Any] = {
        "turn_key": f"t{no}",
        "turn_no": no,
        "user_text": f"질문 {no}",
        "commentary_text": "",
        "final_answer_text": f"답변 {no}",
        "status": "complete",
        "occurred_at": f"2026-12-09T01:00:0{no % 10}Z",
    }
    t.update(over)
    return t


def _ingest(store: Store, org_id: str, machine_id: str, turns: list[dict], ext="ext-1") -> str:
    out = process_turns(
        store,
        organization_id=org_id,
        machine_id=machine_id,
        connector_id="conn-" + machine_id,
        payload={"session_id": ext, "client_name": "claude-code", "title": "작업", "turns": turns},
        max_turns=50,
        max_chars=100_000,
        retention_days=30,
    )
    return str(out["agent_session_id"])


def _org_with_owner(store: Store, name: str = "OrgA"):
    org = store.create_organization(name)
    org_id = str(org["id"])
    owner_id, owner_h = _user(store, org_id, f"{name}-owner", "viewer")
    machine = store.create_machine(org_id, "box", os="linux")
    _exec(
        store,
        "UPDATE machines SET owner_user_id=? WHERE id=?", (owner_id, str(machine["id"]))
    )
    store.create_connector(org_id, str(machine["id"]), hash_token(f"cred-{name}"))
    conn_id = store._conn.execute(
        "SELECT id FROM connectors WHERE machine_id=?", (str(machine["id"]),)
    ).fetchone()[0]
    return org_id, str(machine["id"]), str(conn_id), owner_h


def _fix_connector(store: Store, sid: str, conn_id: str) -> None:
    _exec(
        store,
        "UPDATE conversation_turns SET connector_id=? WHERE agent_session_id=?", (conn_id, sid)
    )


def test_unauthenticated_is_401(env):
    _, client = env
    r = client.get(URL, params={"session_id": "x"})
    assert r.status_code == 401


def test_connector_credential_is_rejected(env):
    store, client = env
    _org_with_owner(store)
    r = client.get(URL, headers={"Authorization": "Bearer cred-OrgA"})
    assert r.status_code in (401, 403)


def test_owner_reads_session_turns_in_order_with_cursor(env):
    store, client = env
    org_id, mid, conn_id, owner_h = _org_with_owner(store)
    sid = _ingest(store, org_id, mid, [_turn(3), _turn(1), _turn(2)])
    _fix_connector(store, sid, conn_id)

    r = client.get(URL, params={"session_id": sid, "limit": 2}, headers=owner_h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert [t["turn_no"] for t in body["items"]] == [1, 2]
    assert body["items"][0]["user_text"] == "질문 1"
    assert body["items"][0]["final_answer_text"] == "답변 1"
    assert body["restricted"] is False
    assert body["next_cursor"]

    r2 = client.get(
        URL, params={"session_id": sid, "limit": 2, "cursor": body["next_cursor"]}, headers=owner_h
    )
    assert [t["turn_no"] for t in r2.json()["items"]] == [3]
    assert r2.json()["next_cursor"] is None

    # 감사: 조회 기록은 남되 본문은 없다
    rows = store._conn.execute(
        "SELECT redacted_details FROM audit_logs WHERE action='conversation_turns_read'"
    ).fetchall()
    assert rows and all("질문" not in str(r[0]) for r in rows)


def test_cross_org_session_is_404_and_not_listed(env):
    store, client = env
    org_a, mid_a, conn_a, _ = _org_with_owner(store, "OrgA")
    sid_a = _ingest(store, org_a, mid_a, [_turn(1)])
    _fix_connector(store, sid_a, conn_a)
    org_b, _, _, _ = _org_with_owner(store, "OrgB")
    _, op_b = _user(store, org_b, "b-op", "operator")

    r = client.get(URL, params={"session_id": sid_a}, headers=op_b)
    assert r.status_code == 404
    recent = client.get(URL, headers=op_b)
    assert recent.status_code == 200
    assert recent.json()["items"] == []


def test_non_owner_member_sees_restricted_but_operator_sees_all(env):
    store, client = env
    org_id, mid, conn_id, _ = _org_with_owner(store)
    sid = _ingest(store, org_id, mid, [_turn(1)])
    _fix_connector(store, sid, conn_id)
    _, other_h = _user(store, org_id, "peer", "viewer")
    _, op_h = _user(store, org_id, "op", "operator")

    r = client.get(URL, params={"session_id": sid}, headers=other_h)
    assert r.status_code == 200
    assert r.json() == {"items": [], "next_cursor": None, "restricted": True}
    assert client.get(URL, headers=other_h).json()["items"] == []

    r_op = client.get(URL, params={"session_id": sid}, headers=op_h)
    assert [t["turn_no"] for t in r_op.json()["items"]] == [1]
    assert r_op.json()["restricted"] is False


def test_expired_turns_hidden(env):
    store, client = env
    org_id, mid, conn_id, owner_h = _org_with_owner(store)
    sid = _ingest(store, org_id, mid, [_turn(1)])
    _fix_connector(store, sid, conn_id)
    _exec(
        store,
        "UPDATE conversation_turns SET expires_at='2000-01-01T00:00:00+00:00'"
        " WHERE agent_session_id=?",
        (sid,),
    )
    r = client.get(URL, params={"session_id": sid}, headers=owner_h)
    assert r.json()["items"] == []
    assert client.get(URL, headers=owner_h).json()["items"] == []


def test_recent_mode_returns_previews_newest_first(env):
    store, client = env
    org_id, mid, conn_id, owner_h = _org_with_owner(store)
    sid = _ingest(store, org_id, mid, [_turn(1, user_text="가" * 2000)])
    sid2 = _ingest(store, org_id, mid, [_turn(1)], ext="ext-2")
    for s in (sid, sid2):
        _fix_connector(store, s, conn_id)
    _exec(
        store,
        "UPDATE conversation_turns SET updated_at='2099-01-01T00:00:00+00:00'"
        " WHERE agent_session_id=?",
        (sid,),
    )
    r = client.get(URL, params={"limit": 10}, headers=owner_h)
    assert r.status_code == 200
    items = r.json()["items"]
    assert [i["agent_session_id"] for i in items] == [sid, sid2]
    assert len(items[0]["user_text"]) <= 301
    assert items[0]["session_title"] == "작업"
    assert items[0]["client_name"] == "claude-code"


def test_bad_limit_and_cursor_are_422(env):
    store, client = env
    org_id, _, _, owner_h = _org_with_owner(store)
    assert client.get(URL, params={"limit": "0"}, headers=owner_h).status_code == 422
    assert client.get(URL, params={"cursor": "!!"}, headers=owner_h).status_code == 422


def test_huge_turn_no_cursor_is_422_not_500(env):
    """turn_no 파트가 SQLite INTEGER를 넘는 거대 숫자여도 500이 아니라 422 —
    Python int는 무제한 정밀도라 isdigit 검사만으로는 overflow를 막지 못한다."""
    store, client = env
    org_id, mid, conn_id, owner_h = _org_with_owner(store)
    sid = _ingest(store, org_id, mid, [_turn(1)])
    _fix_connector(store, sid, conn_id)
    import base64 as _b64
    import json as _json

    huge = "9" * 512
    raw = _b64.urlsafe_b64encode(_json.dumps([huge, "x"]).encode()).decode().rstrip("=")
    r = client.get(URL, params={"session_id": sid, "cursor": raw}, headers=owner_h)
    assert r.status_code == 422, r.status_code
    # 유니코드 숫자도 isdigit은 True지만 int()가 ValueError — 역시 422여야 한다.
    raw = _b64.urlsafe_b64encode(_json.dumps(["²", "x"]).encode()).decode().rstrip("=")
    r = client.get(URL, params={"session_id": sid, "cursor": raw}, headers=owner_h)
    assert r.status_code == 422, r.status_code


def test_limit_is_clamped(env):
    store, client = env
    org_id, mid, conn_id, owner_h = _org_with_owner(store)
    sid = _ingest(store, org_id, mid, [_turn(i) for i in range(1, 8)])
    _fix_connector(store, sid, conn_id)
    r = client.get(URL, params={"session_id": sid, "limit": 100000}, headers=owner_h)
    assert r.status_code == 200
    assert len(r.json()["items"]) == 7
