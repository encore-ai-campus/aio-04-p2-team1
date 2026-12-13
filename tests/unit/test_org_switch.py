"""POST /api/v1/me/current-org — 세션 조직 전환 단위 테스트.

계약:
- active 멤버십 + active 조직 → 200, 이후 /me의 current_org_id가 바뀐다.
- 비멤버·미존재·suspended 조직·비활성 멤버십 → 403 (구분 노출 없음).
- 세션 없음 → 401, org_id 누락/비JSON → 422.
- 감사 org_switch 기록.
"""

from __future__ import annotations

import secrets

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.security import SESSION_COOKIE, hash_token
from agentcenter.store.db import Store


@pytest.fixture()
def api_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "api.db")
    app = create_app(settings=Settings(mode="debug", db_path=tmp_path / "api.db"), store=store)
    # lifespan이 app.state.store를 세팅하려면 TestClient를 context로 열어야 한다.
    with TestClient(app):
        yield store, app
    store.close()


def _seed_user(store: Store, orgs: list[str]):
    """사용자 1명 + 각 조직 멤버십(operator) + 세션(첫 조직)."""
    user = store.upsert_oidc_user(
        "https://idp.test", "u-switch", display_name="sw", email="sw@example.com"
    )
    uid = str(user["id"])
    ids = []
    for name in orgs:
        org = store.create_organization(name)
        store.ensure_membership(str(org["id"]), uid, role="operator")
        ids.append(str(org["id"]))
    token = "sess_" + secrets.token_hex(12)
    store.create_session(uid, hash_token(token), org_id=ids[0])
    return uid, ids, token


def _session(token: str) -> dict[str, str]:
    return {"Cookie": f"{SESSION_COOKIE}={token}"}


def test_switch_to_member_org_succeeds(api_env):
    store, app = api_env
    client = TestClient(app)
    uid, orgs, token = _seed_user(store, ["OrgA", "OrgB"])
    r = client.post(
        "/api/v1/me/current-org",
        json={"org_id": orgs[1]},
        headers=_session(token),
    )
    assert r.status_code == 200, r.text
    assert r.json()["current_org_id"] == orgs[1]
    # /me가 새 조직을 반영한다
    me = client.get("/api/v1/me", headers=_session(token))
    assert me.status_code == 200
    assert me.json()["current_org_id"] == orgs[1]
    # 감사 로그
    rows = store._conn.execute(
        "SELECT action, organization_id, actor_id FROM audit_logs WHERE action='org_switch'"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0][1] == orgs[1]
    assert rows[0][2] == uid


def test_switch_to_nonmember_org_is_forbidden(api_env):
    store, app = api_env
    client = TestClient(app)
    _, orgs, token = _seed_user(store, ["OrgA"])
    other = store.create_organization("NotMine")
    r = client.post(
        "/api/v1/me/current-org",
        json={"org_id": str(other["id"])},
        headers=_session(token),
    )
    assert r.status_code == 403
    # 기존 조직이 유지된다
    me = client.get("/api/v1/me", headers=_session(token))
    assert me.json()["current_org_id"] == orgs[0]


def test_switch_to_nonexistent_org_is_forbidden(api_env):
    store, app = api_env
    client = TestClient(app)
    _, _, token = _seed_user(store, ["OrgA"])
    r = client.post(
        "/api/v1/me/current-org",
        json={"org_id": "does-not-exist"},
        headers=_session(token),
    )
    assert r.status_code == 403


def test_switch_to_suspended_org_is_forbidden(api_env):
    store, app = api_env
    client = TestClient(app)
    uid, orgs, token = _seed_user(store, ["OrgA", "OrgB"])
    with store.tx() as c:
        c.execute("UPDATE organizations SET status='suspended' WHERE id=?", (orgs[1],))
    r = client.post(
        "/api/v1/me/current-org",
        json={"org_id": orgs[1]},
        headers=_session(token),
    )
    assert r.status_code == 403


def test_switch_with_inactive_membership_is_forbidden(api_env):
    store, app = api_env
    client = TestClient(app)
    uid, orgs, token = _seed_user(store, ["OrgA", "OrgB"])
    with store.tx() as c:
        c.execute(
            "UPDATE memberships SET status='inactive' WHERE organization_id=? AND user_id=?",
            (orgs[1], uid),
        )
    r = client.post(
        "/api/v1/me/current-org",
        json={"org_id": orgs[1]},
        headers=_session(token),
    )
    assert r.status_code == 403


def test_switch_requires_session(api_env):
    store, app = api_env
    client = TestClient(app)
    r = client.post("/api/v1/me/current-org", json={"org_id": "x"})
    assert r.status_code == 401


def test_switch_validates_body(api_env):
    store, app = api_env
    client = TestClient(app)
    _, _, token = _seed_user(store, ["OrgA"])
    r = client.post("/api/v1/me/current-org", json={}, headers=_session(token))
    assert r.status_code == 422
    r2 = client.post(
        "/api/v1/me/current-org",
        content=b"not json",
        headers={**_session(token), "Content-Type": "application/json"},
    )
    assert r2.status_code == 422
