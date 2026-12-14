"""IT-001/IT-002 — 인증·역할·조직 격리 통합 테스트 (06_API §1~§2).

- IT-001: 세션 없음 401, 역할 부족 403, CSRF Origin 거부, api_key operator.
- IT-002: 교차 조직 자원 404·목록 제외, 본문 project_ids로 타 조직 자원 참조 불가.

인증을 엄격하게 만들기 위해 AGENTCENTER_API_KEY를 설정한다 — 미설정 시
loopback 오픈 모드로 모든 요청이 통과해 401 경로를 검증할 수 없다.
"""

from __future__ import annotations

import secrets

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agentcenter.api.app import create_app  # noqa: E402
from agentcenter.config import Settings  # noqa: E402
from agentcenter.security import SESSION_COOKIE, hash_token  # noqa: E402
from agentcenter.store.db import Store  # noqa: E402


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """API 키를 설정한 엄격 인증 환경 — (store, app) 반환."""
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "agentcenter.db")
    app = create_app(
        settings=Settings(mode="debug", db_path=tmp_path / "agentcenter.db"),
        store=store,
    )
    yield store, app
    store.close()


def _user_org(store, *, org_name: str, role: str, sub: str):
    """OIDC 사용자 + 조직 + 멤버십 생성 — (org, user) 반환."""
    user = store.upsert_oidc_user(
        "https://idp.test", sub, display_name=sub, email=f"{sub}@example.com"
    )
    org = store.create_organization(org_name)
    store.ensure_membership(str(org["id"]), str(user["id"]), role=role)
    return org, user


def _session_token(store, user_id: str, org_id: str) -> str:
    token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(user_id, hash_token(token), org_id=org_id)
    return token


def test_unauthenticated_get_projects_401(env) -> None:
    """자격증명 없음 → 401 + 표준 오류 봉투 + request_id 전파."""
    _store, app = env
    with TestClient(app) as c:
        r = c.get("/api/v1/projects", headers={"x-request-id": "rid-noauth-1"})
        assert r.status_code == 401
        body = r.json()
        assert body["error"]["code"] == "unauthorized"
        assert body["error"]["request_id"] == "rid-noauth-1"
        assert r.headers["x-request-id"] == "rid-noauth-1"


def test_session_viewer_reads_but_cannot_write(env) -> None:
    """viewer는 GET 가능, 상태 변경 POST는 403."""
    store, app = env
    org, user = _user_org(store, org_name="OrgViewer", role="viewer", sub="viewer1")
    token = _session_token(store, str(user["id"]), str(org["id"]))
    with TestClient(app) as c:
        c.cookies.set(SESSION_COOKIE, token)
        r = c.get("/api/v1/projects")
        assert r.status_code == 200
        assert r.json() == {"items": [], "next_cursor": None}
        r = c.post(
            "/api/v1/projects",
            json={"name": "P1"},
            headers={"Idempotency-Key": "viewer-post-1"},
        )
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "forbidden"


def test_csrf_bad_origin_rejected(env) -> None:
    """세션 쿠키 unsafe 요청에 불일치 Origin → 403 origin_not_allowed."""
    store, app = env
    org, user = _user_org(store, org_name="OrgCsrf", role="operator", sub="op-csrf")
    token = _session_token(store, str(user["id"]), str(org["id"]))
    with TestClient(app) as c:
        c.cookies.set(SESSION_COOKIE, token)
        r = c.post(
            "/api/v1/projects",
            json={"name": "P"},
            headers={
                "Idempotency-Key": "csrf-1",
                "Origin": "https://evil.example.com",
            },
        )
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "origin_not_allowed"


def test_operator_session_create_project(env) -> None:
    """operator 세션 + Idempotency-Key → 201, 재생은 같은 id."""
    store, app = env
    org, user = _user_org(store, org_name="OrgOp", role="operator", sub="op1")
    token = _session_token(store, str(user["id"]), str(org["id"]))
    with TestClient(app) as c:
        c.cookies.set(SESSION_COOKIE, token)
        headers = {"Idempotency-Key": "create-p-1"}
        r1 = c.post("/api/v1/projects", json={"name": "Alpha"}, headers=headers)
        assert r1.status_code == 201
        pid = r1.json()["id"]
        # 동일 키+본문 재생 — 핸들러 재실행 없이 같은 응답
        r2 = c.post("/api/v1/projects", json={"name": "Alpha"}, headers=headers)
        assert r2.status_code == 201
        assert r2.json()["id"] == pid
        # 목록에 반영
        r3 = c.get("/api/v1/projects")
        assert any(i["id"] == pid for i in r3.json()["items"])


def test_cross_org_isolation(env) -> None:
    """조직 B 사용자는 조직 A의 project/machine/job을 보거나 참조할 수 없다."""
    store, app = env
    org_a, user_a = _user_org(store, org_name="OrgA", role="operator", sub="alice")
    org_b, user_b = _user_org(store, org_name="OrgB", role="operator", sub="bob")
    proj_a = store.create_project(str(org_a["id"]), "SecretProject")
    mach_a = store.create_machine(str(org_a["id"]), "secret-machine")
    job_a = store.create_job("scan.run", organization_id=str(org_a["id"]), resource_id="r1")
    tok_a = _session_token(store, str(user_a["id"]), str(org_a["id"]))
    tok_b = _session_token(store, str(user_b["id"]), str(org_b["id"]))
    with TestClient(app) as c:
        c.cookies.set(SESSION_COOKIE, tok_b)
        # 목록에서 조직 A 자원 제외
        r = c.get("/api/v1/projects")
        assert r.status_code == 200
        assert all(i["id"] != proj_a["id"] for i in r.json()["items"])
        r = c.get("/api/v1/machines")
        assert all(i["id"] != mach_a["id"] for i in r.json()["items"])
        # 단건 조회·job 조회는 존재 자체를 숨기는 404
        assert c.get(f"/api/v1/machines/{mach_a['id']}").status_code == 404
        assert c.get(f"/api/v1/jobs/{job_a['id']}").status_code == 404
        # 본문의 project_ids로 타 조직 프로젝트 참조 → 404
        r = c.post(
            "/api/v1/machines",
            json={"name": "m-b", "project_ids": [proj_a["id"]]},
            headers={"Idempotency-Key": "cross-org-1"},
        )
        assert r.status_code == 404
        assert r.json()["error"]["code"] == "not_found"
        # 조직 B 컨텍스트에서 조직 A 머신 PATCH → 404
        r = c.patch(
            f"/api/v1/machines/{mach_a['id']}",
            json={"expected_version": 1, "name": "hijack"},
            headers={"Idempotency-Key": "cross-org-2"},
        )
        assert r.status_code == 404
        # sanity — 조직 A 세션에서는 같은 리소스가 보인다
        c.cookies.set(SESSION_COOKIE, tok_a)
        assert c.get(f"/api/v1/machines/{mach_a['id']}").status_code == 200
        assert c.get(f"/api/v1/jobs/{job_a['id']}").status_code == 200


def test_api_key_scope_is_first_active_org(env) -> None:
    """env API 키 principal은 첫 번째 active 조직에 귀속·operator 권한."""
    store, app = env
    org_first, _u1 = _user_org(store, org_name="OrgFirst", role="viewer", sub="first")
    org_second, _u2 = _user_org(store, org_name="OrgSecond", role="viewer", sub="second")
    p_first = store.create_project(str(org_first["id"]), "FirstProj")
    p_second = store.create_project(str(org_second["id"]), "SecondProj")
    with TestClient(app) as c:
        headers = {"Authorization": "Bearer test-machine-key"}
        r = c.get("/api/v1/projects", headers=headers)
        assert r.status_code == 200
        ids = {i["id"] for i in r.json()["items"]}
        assert p_first["id"] in ids
        assert p_second["id"] not in ids
        # api_key는 operator — 생성 가능
        r = c.post(
            "/api/v1/projects",
            json={"name": "ViaKey"},
            headers={**headers, "Idempotency-Key": "apikey-1"},
        )
        assert r.status_code == 201
        assert r.json()["organization_id"] == str(org_first["id"])


def test_org_members_listing(env) -> None:
    """GET /api/v1/org/members — 조직 멤버 동적 목록(관제 사용자 필터용).

    viewer도 조회 가능, 타 조직 멤버는 포함하지 않는다."""
    store, app = env
    org, user = _user_org(store, org_name="OrgMembers", role="viewer", sub="member1")
    _org2, user2 = _user_org(store, org_name="OrgMembers2", role="operator", sub="member2")
    store.ensure_membership(str(org["id"]), str(user2["id"]), role="operator")
    token = _session_token(store, str(user["id"]), str(org["id"]))
    with TestClient(app) as c:
        c.cookies.set(SESSION_COOKIE, token)
        r = c.get("/api/v1/org/members")
        assert r.status_code == 200, r.text
        items = r.json()["items"]
        ids = {m["user_id"] for m in items}
        assert str(user["id"]) in ids
        assert str(user2["id"]) in ids  # 같은 조직 멤버
        assert len(ids) == 2  # 타 조직만의 멤버는 없음
        for m in items:
            assert m["display_name"]
            assert m["role"] in ("viewer", "operator", "approver")
