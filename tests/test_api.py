"""API 스모크 테스트 — health·인증 게이트·오류 계약."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.store.db import Store


@pytest.fixture()
def client(tmp_path):
    store = Store(tmp_path / "api.db")
    settings = Settings(mode="debug", db_path=tmp_path / "api.db")
    app = create_app(settings=settings, store=store)
    with TestClient(app) as c:
        yield c
    store.close()


def test_health_public(client: TestClient) -> None:
    r = client.get("/api/v1/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_health_live_ready(client: TestClient) -> None:
    assert client.get("/health/live").status_code == 200
    r = client.get("/health/ready")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_me_requires_session(client: TestClient) -> None:
    r = client.get("/api/v1/me")
    assert r.status_code == 401
    body = r.json()
    # 06_API §1.1 오류 계약 — {error:{code,message,request_id,details}}
    assert set(body["error"]) >= {"code", "message", "request_id", "details"}
    assert body["error"]["code"] == "unauthorized"
    assert r.headers.get("x-request-id") == body["error"]["request_id"]


def test_oidc_login_disabled_without_config(client: TestClient) -> None:
    # AGENTCENTER_OIDC_* 미설정 — 501 not_configured
    r = client.get("/api/v1/auth/oidc/login", follow_redirects=False)
    assert r.status_code == 501
    assert r.json()["error"]["code"] == "not_configured"


def test_logout_without_session(client: TestClient) -> None:
    # POST /api/v1/auth/logout — auth/* 는 미들웨어 인증 면제, 세션 없어도 302
    r = client.post("/api/v1/auth/logout", follow_redirects=False)
    assert r.status_code == 302


def test_request_id_propagates(client: TestClient) -> None:
    r = client.get("/api/v1/me", headers={"x-request-id": "test-rid-1"})
    assert r.headers.get("x-request-id") == "test-rid-1"
    assert r.json()["error"]["request_id"] == "test-rid-1"
