"""챗 카드 조작 API 계약 — 독립 검토에서 추가한 시험.

서버 권한·선택 대상 확인·중복 요청·접수와 완료의 구분을 고정한다.
애플리케이션 코드는 바꾸지 않는다.
"""

from __future__ import annotations

import contextlib
import secrets

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.security import SESSION_COOKIE, hash_token
from agentcenter.store.db import Store


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "chat.db")
    app = create_app(settings=Settings(mode="debug", db_path=tmp_path / "chat.db"), store=store)
    yield store, app
    with contextlib.suppress(Exception):
        store.close()


def _session(store, user_id, org_id, role):
    store.ensure_membership(org_id, user_id, role=role)
    token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(user_id, hash_token(token), org_id=org_id)
    return {"Cookie": f"{SESSION_COOKIE}={token}"}


def _world(store):
    org = str(store.create_organization("ChatOrg")["id"])
    op = str(store.upsert_oidc_user("https://idp.test", "chat-op")["id"])
    viewer = str(store.upsert_oidc_user("https://idp.test", "chat-vw")["id"])
    op_h = _session(store, op, org, "operator")
    vw_h = _session(store, viewer, org, "viewer")
    mine = store.create_machine(org, "mine", owner_user_id=viewer)
    empty = store.create_machine(org, "empty")
    cred = "conn-" + secrets.token_urlsafe(12)
    store.create_connector(org, str(mine["id"]), hash_token(cred))
    foreign = str(store.create_machine(str(store.create_organization("Other")["id"]), "far")["id"])
    return {"org": org, "mid": str(mine["id"]), "empty": str(empty["id"]),
            "foreign": foreign, "cred": cred, "op": op_h, "vw": vw_h}


SYNC = {"sources": [{"id": "agents", "path": "~/.agents/skills/agents", "reachable": True,
                     "skills": [{"name": "alpha", "relpath": "alpha", "enabled": True,
                                 "description": "a", "version": "1", "allowed_tools": ["read"],
                                 "frontmatter": {"tags": []}, "file_count": 1,
                                 "size_bytes": 10, "mtime": "2026-01-01T00:00:00Z",
                                 "has_skill_md": True, "parse_error": ""}]}]}


def _selected(store, org, mid):
    row = store.get_local_skill(org, machine_id=mid, source_id="agents", name="alpha")
    return {"enabled": bool(row["enabled"]), "package_sha256": row.get("package_sha256") or ""}


def _body(mid, selected, *, op="set_enabled", name="alpha"):
    payload = ({"source_id": "agents", "name": name, "enabled": False}
               if op == "set_enabled" else {"source_id": "agents", "name": name})
    return {"op": op, "machine_id": mid, "payload": payload, "selected": selected}


def test_viewer_owner_cannot_use_chat_ops_but_still_uses_ops(env):
    store, app = env
    w = _world(store)
    with TestClient(app) as c:
        assert c.post("/api/v1/connectors/self/skills/sync", json=SYNC,
                      headers={"Authorization": f"Bearer {w['cred']}"}).status_code == 200
        sel = _selected(store, w["org"], w["mid"])
        assert c.post("/api/v1/skills/chat-ops", json=_body(w["mid"], sel),
                      headers=w["vw"]).status_code == 403
        assert c.post("/api/v1/skills/ops", json=_body(w["mid"], sel),
                      headers=w["vw"]).status_code == 201


def _keyed(headers, key=None):
    return {**headers, "Idempotency-Key": key or secrets.token_hex(8)}


def _op_count(store):
    return store._conn.execute("SELECT COUNT(*) AS n FROM skill_ops").fetchone()["n"]


def test_chat_ops_rejects_stale_missing_and_foreign_targets(env):
    store, app = env
    w = _world(store)
    with TestClient(app) as c:
        c.post("/api/v1/connectors/self/skills/sync", json=SYNC,
               headers={"Authorization": f"Bearer {w['cred']}"})
        sel = _selected(store, w["org"], w["mid"])
        stale = c.post("/api/v1/skills/chat-ops",
                       json=_body(w["mid"], {**sel, "enabled": not sel["enabled"]}),
                       headers=_keyed(w["op"]))
        assert stale.status_code == 409
        assert c.post("/api/v1/skills/chat-ops",
                      json=_body(w["mid"], {**sel, "package_sha256": "0" * 64}),
                      headers=_keyed(w["op"])).status_code == 409
        missing = _body(w["mid"], sel)
        missing.pop("selected")
        assert c.post("/api/v1/skills/chat-ops", json=missing,
                      headers=_keyed(w["op"])).status_code == 422
        assert c.post("/api/v1/skills/chat-ops", json=_body(w["mid"], sel, name="missing"),
                      headers=_keyed(w["op"])).status_code == 409
        assert c.post("/api/v1/skills/chat-ops", json=_body(w["empty"], sel),
                      headers=_keyed(w["op"])).status_code == 409
        assert c.post("/api/v1/skills/chat-ops", json=_body(w["foreign"], sel),
                      headers=_keyed(w["op"])).status_code == 422
        for op in ("install_git", "read_file", "upload", "backup"):
            assert c.post("/api/v1/skills/chat-ops", json=_body(w["mid"], sel, op=op),
                          headers=_keyed(w["op"])).status_code == 422


def test_chat_ops_acceptance_is_not_completion_and_same_key_replays(env):
    store, app = env
    w = _world(store)
    with TestClient(app) as c:
        c.post("/api/v1/connectors/self/skills/sync", json=SYNC,
               headers={"Authorization": f"Bearer {w['cred']}"})
        sel = _selected(store, w["org"], w["mid"])
        headers = _keyed(w["op"])
        first = c.post("/api/v1/skills/chat-ops", json=_body(w["mid"], sel), headers=headers)
        assert first.status_code == 201 and not first.json()["op"]["completed"]
        assert first.json()["op"]["inventory_state"] == "pending"
        row = store.get_local_skill(w["org"], machine_id=w["mid"], source_id="agents",
                                    name="alpha")
        assert row["enabled"] == 1  # 접수만으로 인벤토리가 바뀌지 않는다
        replay = c.post("/api/v1/skills/chat-ops", json=_body(w["mid"], sel), headers=headers)
        assert replay.status_code == 201
        assert replay.json()["op"]["id"] == first.json()["op"]["id"]
        assert _op_count(store) == 1
        conflict = c.post("/api/v1/skills/chat-ops",
                          json=_body(w["mid"], sel, op="uninstall"), headers=headers)
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "idempotency_conflict"
        assert _op_count(store) == 1
        other = c.post("/api/v1/skills/chat-ops", json=_body(w["mid"], sel),
                       headers=_keyed(w["op"]))
        assert other.status_code == 201
        assert other.json()["op"]["id"] != first.json()["op"]["id"]
        assert _op_count(store) == 2


def test_chat_ops_requires_idempotency_key(env):
    store, app = env
    w = _world(store)
    with TestClient(app) as c:
        c.post("/api/v1/connectors/self/skills/sync", json=SYNC,
               headers={"Authorization": f"Bearer {w['cred']}"})
        sel = _selected(store, w["org"], w["mid"])
        missing = c.post("/api/v1/skills/chat-ops", json=_body(w["mid"], sel), headers=w["op"])
        assert missing.status_code == 422
        assert missing.json()["error"]["code"] == "idempotency_key_required"
        assert _op_count(store) == 0


def test_chat_ops_rejected_request_releases_the_key(env):
    store, app = env
    w = _world(store)
    with TestClient(app) as c:
        c.post("/api/v1/connectors/self/skills/sync", json=SYNC,
               headers={"Authorization": f"Bearer {w['cred']}"})
        sel = _selected(store, w["org"], w["mid"])
        headers = _keyed(w["op"])
        body = _body(w["mid"], {**sel, "enabled": not sel["enabled"]})
        for _ in range(2):
            stale = c.post("/api/v1/skills/chat-ops", json=body, headers=headers)
            assert stale.status_code == 409
            assert stale.json()["error"]["code"] == "skill_changed"
        assert _op_count(store) == 0
