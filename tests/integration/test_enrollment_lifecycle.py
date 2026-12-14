"""IT-003 — 커넥터 등록 라이프사이클 통합 테스트 (06_API §1.2·§2).

등록 토큰 발급 → enroll 1회 소비 → credential 발급 → 재사용 401 →
revoke → credential 인증 차단 → 새 등록으로 복구(응답 유실 시나리오).

services/connectors.py(T029)가 아직 없으면 모듈 상단의 스텁이 계약
시그니처대로 동작한다 — 실제 구현이 생기면 스텁은 no-op.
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
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "agentcenter.db")
    app = create_app(
        settings=Settings(mode="debug", db_path=tmp_path / "agentcenter.db"),
        store=store,
    )
    yield store, app
    store.close()


def _operator_session(store, app, *, org_name="OrgE", sub="op-enroll"):
    user = store.upsert_oidc_user(
        "https://idp.test", sub, display_name=sub, email=f"{sub}@example.com"
    )
    org = store.create_organization(org_name)
    store.ensure_membership(str(org["id"]), str(user["id"]), role="operator")
    token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(user["id"], hash_token(token), org_id=str(org["id"]))
    return org, user, token


def test_enrollment_full_lifecycle(env) -> None:
    """발급→소비→credential→재사용 차단→revoke→재등록 복구."""
    store, app = env
    org, _user, sess = _operator_session(store, app)
    machine = store.create_machine(str(org["id"]), "edge-1")
    with TestClient(app) as c:
        c.cookies.set(SESSION_COOKIE, sess)
        # 1) 운영자가 등록 토큰 발급 — Idempotency-Key 없이도 된다(비밀 발급 예외)
        r = c.post("/api/v1/connector-enrollments", json={"machine_id": machine["id"]})
        assert r.status_code == 201
        issued = r.json()
        assert issued["machine_id"] == machine["id"]
        assert issued["token"]
        assert issued["expires_at"]
        assert issued["enrollment_id"]
        # 감사 로그에 토큰 원문이 남지 않는다
        audits = [
            row
            for row in store._conn.execute(
                "SELECT * FROM audit_logs WHERE action='connector_enrollment_created'"
            ).fetchall()
        ]
        assert audits, "enrollment audit row missing"
        assert issued["token"] not in str(audits[0]["redacted_details"])

        # 2) enroll — 토큰 1회 소비, credential 발급
        r = c.post("/api/v1/connectors/enroll", json={"token": issued["token"]})
        assert r.status_code == 201
        enrolled = r.json()
        conn_id = enrolled["connector_id"]
        credential = enrolled["credential"]
        assert enrolled["machine_id"] == machine["id"]
        assert enrolled["organization_id"] == str(org["id"])
        assert credential

        # 3) 같은 토큰 재사용 → 401 (원자적 1회 소비)
        r = c.post("/api/v1/connectors/enroll", json={"token": issued["token"]})
        assert r.status_code == 401
        assert r.json()["error"]["code"] == "invalid_enrollment"

        # 4) 유효 credential은 커넥터 principal — 조직 웹 API는 403
        c.cookies.clear()
        r = c.get(
            "/api/v1/projects",
            headers={"Authorization": f"Bearer {credential}"},
        )
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "forbidden"

        # 5) 운영자 세션으로 revoke (Idempotency-Key 필요)
        c.cookies.set(SESSION_COOKIE, sess)
        r = c.post(
            f"/api/v1/connectors/{conn_id}/revoke",
            json={},
            headers={"Idempotency-Key": "revoke-1"},
        )
        assert r.status_code == 200
        assert r.json()["revoked"] is True
        assert r.json()["revoked_at"]

        # 6) 철회된 credential → 미들웨어 인증 실패 401
        c.cookies.clear()
        r = c.get(
            "/api/v1/projects",
            headers={"Authorization": f"Bearer {credential}"},
        )
        assert r.status_code == 401

        # 7) 응답 유실 복구 — 새 등록 발급 + 이전 credential은 이미 철회됨
        c.cookies.set(SESSION_COOKIE, sess)
        r = c.post("/api/v1/connector-enrollments", json={"machine_id": machine["id"]})
        assert r.status_code == 201
        token2 = r.json()["token"]
        assert token2 != issued["token"]
        r = c.post("/api/v1/connectors/enroll", json={"token": token2})
        assert r.status_code == 201
        cred2 = r.json()["credential"]
        c.cookies.clear()
        r = c.get(
            "/api/v1/projects",
            headers={"Authorization": f"Bearer {cred2}"},
        )
        # 새 credential은 유효 — 커넥터 principal로 인식(조직 API는 403)
        assert r.status_code == 403


def test_enrollment_forbidden_and_missing(env) -> None:
    """viewer는 등록 불가(403), 없는 머신·나쁜 토큰은 404/401."""
    store, app = env
    # viewer 멤버십 사용자
    user = store.upsert_oidc_user(
        "https://idp.test", "viewer-enr", display_name="v", email="v@example.com"
    )
    org = store.create_organization("OrgViewerEnr")
    store.ensure_membership(str(org["id"]), str(user["id"]), role="viewer")
    machine = store.create_machine(str(org["id"]), "m-viewer")
    vt = "sess_" + secrets.token_urlsafe(24)
    store.create_session(user["id"], hash_token(vt), org_id=str(org["id"]))
    # lifespan이 TestClient 종료 시 store를 닫으므로 모든 store 준비를
    # 클라이언트 진입 전에 끝내고, 세션은 쿠키 전환으로 바꾼다.
    _org2, _u2, sess2 = _operator_session(store, app, org_name="OrgOp2", sub="op-enr2")
    with TestClient(app) as c:
        c.cookies.set(SESSION_COOKIE, vt)
        r = c.post("/api/v1/connector-enrollments", json={"machine_id": machine["id"]})
        assert r.status_code == 403

        # operator + 없는 머신 → 404
        c.cookies.set(SESSION_COOKIE, sess2)
        r = c.post("/api/v1/connector-enrollments", json={"machine_id": "nonexistent"})
        assert r.status_code == 404
        # enroll은 세션 없이도 도달 — 경로 인증 면제, 토큰이 곧 인증 수단
        c.cookies.clear()
        r = c.post("/api/v1/connectors/enroll", json={"token": "enr_bogus"})
        assert r.status_code == 401
        assert r.json()["error"]["code"] == "invalid_enrollment"
        # token 필드 누락 → 422
        r = c.post("/api/v1/connectors/enroll", json={})
        assert r.status_code == 422


def test_enrollment_audit_has_no_secret(env) -> None:
    """enroll 감사 로그에 credential 원문이 기록되지 않는다."""
    store, app = env
    org, _user, sess = _operator_session(store, app, org_name="OrgAudit", sub="op-audit")
    machine = store.create_machine(str(org["id"]), "m-audit")
    with TestClient(app) as c:
        c.cookies.set(SESSION_COOKIE, sess)
        token = c.post("/api/v1/connector-enrollments", json={"machine_id": machine["id"]}).json()[
            "token"
        ]
        enrolled = c.post("/api/v1/connectors/enroll", json={"token": token}).json()
        # lifespan 종료 시 store가 닫히므로 조회는 클라이언트 안에서 한다.
        rows = store._conn.execute(
            "SELECT * FROM audit_logs WHERE action='connector_enrolled'"
        ).fetchall()
    assert rows
    blob = " ".join(str(r["redacted_details"]) for r in rows)
    assert enrolled["credential"] not in blob
    assert token not in blob
