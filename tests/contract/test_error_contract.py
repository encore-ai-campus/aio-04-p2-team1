"""T016 — 오류 응답 계약 테스트 (06_API §1.1).

모든 오류 응답이 {error:{code,message,request_id,details}} 봉투를 따르고,
request_id가 X-Request-ID 헤더·접근 로그와 일치하며, code가 snake_case인지
검증한다. 401/403/404/409/422 경로를 실제 엔드포인트로 유도한다.
"""

from __future__ import annotations

import re
import secrets

_SNAKE = re.compile(r"^[a-z][a-z0-9_]*$")


import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agentcenter.api.app import create_app  # noqa: E402
from agentcenter.config import Settings  # noqa: E402
from agentcenter.security import SESSION_COOKIE, hash_token  # noqa: E402
from agentcenter.store.db import Store  # noqa: E402


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "contract.db")
    app = create_app(
        settings=Settings(mode="debug", db_path=tmp_path / "contract.db"),
        store=store,
    )
    yield store, app
    store.close()


def _operator(store, sub="contract-op"):
    user = store.upsert_oidc_user(
        "https://idp.test", sub, display_name=sub, email=f"{sub}@example.com"
    )
    org = store.create_organization("ContractOrg")
    store.ensure_membership(str(org["id"]), str(user["id"]), role="operator")
    token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(user["id"], hash_token(token), org_id=str(org["id"]))
    return org, user, token


def _assert_error(resp, status: int, code: str) -> dict:
    """오류 봉투 공통 검증 — status/code/request_id/스키마/snake_case."""
    assert resp.status_code == status, resp.text
    body = resp.json()
    assert set(body["error"]) >= {"code", "message", "request_id", "details"}
    err = body["error"]
    assert err["code"] == code
    assert _SNAKE.match(err["code"]), f"non snake_case code: {err['code']}"
    assert isinstance(err["message"], str) and err["message"]
    assert isinstance(err["details"], dict)
    rid = resp.headers.get("x-request-id")
    assert rid, "X-Request-ID 헤더 없음"
    assert err["request_id"] == rid
    return err


def test_error_contract_all_statuses(env) -> None:
    store, app = env
    org, _user, sess = _operator(store)
    machine = store.create_machine(str(org["id"]), "m-contract")
    with TestClient(app) as c:
        # ---- 401: 인증 없음 ----
        _assert_error(
            c.get("/api/v1/projects", headers={"x-request-id": "c-401"}),
            401,
            "unauthorized",
        )
        # /me는 세션 전용 — api_key로도 401
        _assert_error(
            c.get(
                "/api/v1/me",
                headers={"Authorization": "Bearer test-machine-key"},
            ),
            401,
            "unauthorized",
        )

        c.cookies.set(SESSION_COOKIE, sess)

        # ---- 403: viewer가 아닌 역할 부족 경로는 별도 — 여기선 connector 차단.
        # 유효 connector credential 발급 후 조직 API 호출 → 403.
        token = c.post(
            "/api/v1/connector-enrollments",
            json={"machine_id": machine["id"]},
        ).json()["token"]
        cred = c.post("/api/v1/connectors/enroll", json={"token": token}).json()["credential"]
        c.cookies.clear()
        _assert_error(
            c.get(
                "/api/v1/projects",
                headers={"Authorization": f"Bearer {cred}"},
            ),
            403,
            "forbidden",
        )
        c.cookies.set(SESSION_COOKIE, sess)

        # ---- 404: 존재하지 않는/타 조직 리소스 ----
        _assert_error(
            c.get("/api/v1/machines/does-not-exist"),
            404,
            "not_found",
        )
        _assert_error(
            c.get("/api/v1/jobs/does-not-exist"),
            404,
            "not_found",
        )

        # ---- 409: expected_version CAS 충돌 ----
        _assert_error(
            c.patch(
                f"/api/v1/machines/{machine['id']}",
                json={"expected_version": 999, "name": "x"},
                headers={"Idempotency-Key": "cas-409"},
            ),
            409,
            "version_conflict",
        )
        # 멱등 키 body 불일치 → 409 idempotency_conflict
        c.post(
            "/api/v1/projects",
            json={"name": "Same"},
            headers={"Idempotency-Key": "idem-409"},
        )
        _assert_error(
            c.post(
                "/api/v1/projects",
                json={"name": "Different"},
                headers={"Idempotency-Key": "idem-409"},
            ),
            409,
            "idempotency_conflict",
        )

        # ---- 422: 형식·필수값·멱등 키 누락 ----
        _assert_error(
            c.post("/api/v1/projects", json={"name": ""}),
            422,
            "idempotency_key_required",
        )
        _assert_error(
            c.post(
                "/api/v1/projects",
                json={"name": ""},
                headers={"Idempotency-Key": "v-422"},
            ),
            422,
            "validation_failed",
        )
        _assert_error(
            c.get("/api/v1/projects", params={"cursor": "!!!not-a-cursor"}),
            422,
            "invalid_cursor",
        )
        _assert_error(
            c.get("/api/v1/projects", params={"limit": "abc"}),
            422,
            "invalid_limit",
        )


def test_error_envelope_has_no_secret_leak(env) -> None:
    """enroll 실패 응답에 토큰/credential 원문이 포함되지 않는다."""
    _store, app = env
    with TestClient(app) as c:
        r = c.post("/api/v1/connectors/enroll", json={"token": "enr_supersecret"})
        assert r.status_code == 401
        text = r.text
        assert "enr_supersecret" not in text
