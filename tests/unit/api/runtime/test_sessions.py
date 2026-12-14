"""runtime sessions API 계약 테스트."""

from __future__ import annotations

from fastapi.testclient import TestClient

from ._helpers import (  # noqa: F401
    SESSIONS_URL,
    _cookie,
    _create_agent,
    _idem,
    _seed,
)


def test_session_create_and_messages(api_env) -> None:
    store, app, svc = api_env
    _oid, op, vw = _seed(store)
    with TestClient(app) as c:
        agent = _create_agent(c, op)
        r = c.post(
            SESSIONS_URL,
            json={"agent_id": agent["id"], "title": "t1"},
            headers={**_cookie(op), **_idem()},
        )
        assert r.status_code == 201, r.text
        sid = r.json()["id"]
        # 존재하지 않는 agent → 404.
        r_bad = c.post(
            SESSIONS_URL,
            json={"agent_id": "nope"},
            headers={**_cookie(op), **_idem("k-s2")},
        )
        assert r_bad.status_code == 404
        # messages — 비어 있음.
        r = c.get(f"{SESSIONS_URL}/{sid}/messages", headers=_cookie(vw))
        assert r.status_code == 404
        assert c.get(f"{SESSIONS_URL}/{sid}/messages", headers=_cookie(op)).status_code == 200
        # 존재하지 않는 session → 404.
        assert c.get(f"{SESSIONS_URL}/nope/messages", headers=_cookie(vw)).status_code == 404
        # 세션 목록.
        r = c.get(SESSIONS_URL, headers=_cookie(vw))
        assert r.json()["items"] == []
        assert [i["id"] for i in c.get(SESSIONS_URL, headers=_cookie(op)).json()["items"]] == [sid]


def test_foreign_session_looks_like_missing_session(api_env) -> None:
    store, app, _svc = api_env
    _oid, op, viewer = _seed(store)
    with TestClient(app) as client:
        agent = _create_agent(client, op)
        created = client.post(
            SESSIONS_URL,
            json={"agent_id": agent["id"]},
            headers={**_cookie(op), **_idem()},
        )
        sid = created.json()["id"]
        foreign = client.get(f"{SESSIONS_URL}/{sid}/messages", headers=_cookie(viewer))
        missing = client.get(f"{SESSIONS_URL}/missing/messages", headers=_cookie(viewer))
        assert foreign.status_code == missing.status_code == 404
        assert foreign.json()["error"]["code"] == missing.json()["error"]["code"]
        assert foreign.json()["error"]["message"] == missing.json()["error"]["message"]


def test_messages_attach_citations_to_answers_with_evidence_lines(api_env) -> None:
    # 2026-12-11 — 답의 근거 줄을 화면용 원문 근거 목록(citations)으로 함께 내보낸다.
    store, app, svc = api_env
    _oid, op, _vw = _seed(store)
    with TestClient(app) as c:
        agent = _create_agent(c, op)
        sid = c.post(
            SESSIONS_URL, json={"agent_id": agent["id"]}, headers={**_cookie(op), **_idem()}
        ).json()["id"]
        svc.messages[sid] = [
            {"id": "m1", "seq": 1, "role": "assistant", "created_at": "2026-12-11T00:00:00Z",
             "content": '본문입니다.\n\n근거: 세션 s-1 · 턴 3 · "인용한 원문 문장입니다."'},
            {"id": "m2", "seq": 2, "role": "assistant", "created_at": "2026-12-11T00:00:01Z",
             "content": "근거 없는 답"},
        ]  # fmt: skip
        items = c.get(f"{SESSIONS_URL}/{sid}/messages", headers=_cookie(op)).json()["items"]
    with_cite, plain = items
    assert with_cite["citations"][0]["quote"] == "인용한 원문 문장입니다."
    assert with_cite["citations"][0]["turn_no"] == 3
    assert "citations" not in plain
