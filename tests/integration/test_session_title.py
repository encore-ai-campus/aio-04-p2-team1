"""CV-14 통합 테스트 — agent_sessions.title 저장·갱신·API 반환 및 마이그레이션."""

from __future__ import annotations

import secrets
import sqlite3

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.security import SESSION_COOKIE, hash_token
from agentcenter.store.db import Store

CONNECTOR_CREDENTIAL = "conn-cred-title"


@pytest.fixture()
def env(tmp_path):
    settings = Settings(
        mode="debug",
        db_path=tmp_path / "agentcenter.db",
        artifact_root=tmp_path / "artifacts",
    )
    store = Store(tmp_path / "agentcenter.db")
    app = create_app(settings=settings, store=store)
    try:
        # context 진입이 앱 시작 절차(lifespan)와 app.state.store를 준비한다.
        with TestClient(app) as client:
            yield store, client
    finally:
        store.close()


def _setup_client(store: Store, client: TestClient):
    user = store.upsert_oidc_user(
        "https://idp.test", "title-user", display_name="title-user", email="t@example.com"
    )
    org = store.create_organization("title-org")
    store.ensure_membership(str(org["id"]), str(user["id"]), role="operator")
    token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(user["id"], hash_token(token), org_id=org["id"])
    machine = store.create_machine(org["id"], "dev-box", os="linux")
    store.create_connector(org["id"], machine["id"], hash_token(CONNECTOR_CREDENTIAL))
    # 수집 POST는 커넥터 인증, 화면 조회 GET은 사용자 세션 인증을 사용한다.
    # 공통 cookie jar에 넣으면 POST도 사용자 권한으로 판정된다.
    return client, {"Cookie": f"{SESSION_COOKIE}={token}"}


def test_session_title_persisted_updated_and_returned_by_api(env):
    store, client = env
    client, session_headers = _setup_client(store, client)
    headers = {
        "Authorization": f"Bearer {CONNECTOR_CREDENTIAL}",
        "Idempotency-Key": "idem-title-1",
    }
    res = client.post(
        "/api/v1/events/batch",
        headers=headers,
        json={
            "events": [
                {
                    "id": "ev-title-1",
                    "type": "session_started",
                    "occurred_at": "2026-12-09T00:00:00Z",
                    "session_id": "codex-sess-1",
                    "payload": {"client_name": "codex", "title": "Initial Codex Title"},
                }
            ]
        },
    )
    assert res.status_code == 200, res.text
    assert res.json()["results"][0]["status"] == "accepted"

    sessions_res = client.get("/api/v1/sessions", headers=session_headers)
    assert sessions_res.status_code == 200
    items = sessions_res.json()["items"]
    assert len(items) == 1
    assert items[0]["title"] == "Initial Codex Title"

    # 사용자가 이름을 바꾸면 최신 유효 타이틀로 갱신된다
    res2 = client.post(
        "/api/v1/events/batch",
        headers={
            "Authorization": f"Bearer {CONNECTOR_CREDENTIAL}",
            "Idempotency-Key": "idem-title-2",
        },
        json={
            "events": [
                {
                    "id": "ev-title-2",
                    "type": "run_state_changed",
                    "occurred_at": "2026-12-09T00:01:00Z",
                    "session_id": "codex-sess-1",
                    "run_id": "codex-run-1",
                    "payload": {
                        "client_name": "codex",
                        "status": "running",
                        "title": "Renamed Codex Title",
                    },
                }
            ]
        },
    )
    assert res2.status_code == 200, res2.text
    assert res2.json()["results"][0]["status"] == "accepted"

    sessions_res2 = client.get("/api/v1/sessions", headers=session_headers)
    assert sessions_res2.status_code == 200
    assert sessions_res2.json()["items"][0]["title"] == "Renamed Codex Title"


def test_agent_session_title_migration_adds_column_to_legacy_db(tmp_path):
    db_path = tmp_path / "legacy.db"
    con = sqlite3.connect(db_path)
    con.execute(
        "CREATE TABLE agent_sessions ("
        "id TEXT PRIMARY KEY, organization_id TEXT NOT NULL, agent_id TEXT NOT NULL,"
        " project_id TEXT NOT NULL DEFAULT '', external_session_id TEXT NOT NULL,"
        " started_at TEXT, ended_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    con.commit()
    con.close()

    store = Store(db_path)
    try:
        cols = {
            r[1]
            for r in store._conn.execute("PRAGMA table_info(agent_sessions)").fetchall()
        }
        assert "title" in cols
    finally:
        store.close()


def test_session_title_backfilled_from_event_payloads(env):
    """title 컬럼 도입 전에 수집된 세션은 이벤트 payload의 최신 title로 채운다."""
    store, client = env
    client, session_headers = _setup_client(store, client)
    headers = {"Authorization": f"Bearer {CONNECTOR_CREDENTIAL}", "Idempotency-Key": "idem-bf-1"}
    events = [
        {"id": f"ev-bf-{i}", "type": "run_state_changed", "occurred_at": f"2026-12-09T00:0{i}:00Z",
         "session_id": "codex-sess-bf", "run_id": "codex-run-bf",
         "payload": {"client_name": "codex", "status": "running", "title": t}}
        for i, t in enumerate(["First Title", "Latest Title"])
    ] + [
        {"id": "ev-bf-notitle", "type": "run_state_changed", "occurred_at": "2026-12-09T00:09:00Z",
         "session_id": "codex-sess-nt", "run_id": "codex-run-nt",
         "payload": {"client_name": "codex", "status": "running"}},
    ]
    res = client.post("/api/v1/events/batch", headers=headers, json={"events": events})
    assert res.status_code == 200
    store._conn.execute("UPDATE agent_sessions SET title=''")
    store._conn.commit()

    assert store._migrate_session_title_backfill() is True

    titles = {
        s["external_session_id"]: s["title"]
        for s in client.get("/api/v1/sessions", headers=session_headers).json()["items"]
    }
    assert titles == {"codex-sess-bf": "Latest Title", "codex-sess-nt": ""}

    # 이미 제목이 있는 세션은 덮어쓰지 않는다.
    store._conn.execute(
        "UPDATE agent_sessions SET title='User Renamed' WHERE external_session_id='codex-sess-bf'"
    )
    store._conn.commit()
    store._migrate_session_title_backfill()
    row = store._conn.execute(
        "SELECT title FROM agent_sessions WHERE external_session_id='codex-sess-bf'"
    ).fetchone()
    assert row["title"] == "User Renamed"
