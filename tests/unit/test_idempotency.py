"""UT-020 — Idempotency-Key 가드 단위 테스트.

작은 FastAPI 앱 안에 가드를 쓰는 더미 POST 라우트를 만들어 실제 HTTP
경로로 검증한다(본 앱 app.py는 건드리지 않는다). 핸들러 실행 횟수는
카운터로 확인해 "재생 시 재실행 없음"을 보장한다.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from agentcenter.api.idempotency import IdempotencyGuard
from agentcenter.store.db import Store


@pytest.fixture()
def env(tmp_path):
    store = Store(tmp_path / "idem.db")
    app = FastAPI()
    calls = {"n": 0}

    async def handle(request: Request) -> JSONResponse:
        # 테스트용 principal 주입 — 실제 라우터는 deps.resolve_scope 경유
        principal_id = request.headers.get("x-test-principal", "user:u1")
        body = await request.body()
        route = f"{request.method} {request.url.path}"
        guard = IdempotencyGuard.begin(
            request,
            store,
            principal_id=principal_id,
            route=route,
            body=body,
        )
        if isinstance(guard, JSONResponse):
            return guard
        if guard.replay_response is not None:
            return guard.replay_response
        calls["n"] += 1
        payload = {"id": f"w-{calls['n']}", "seq": calls["n"]}
        guard.store_response(status=201, payload=payload, resource_id=payload["id"])
        return JSONResponse(status_code=201, content=payload)

    app.post("/api/v1/widgets")(handle)
    app.post("/api/v1/gadgets")(handle)

    with TestClient(app) as client:
        yield client, calls
    store.close()


def test_missing_key_422(env) -> None:
    client, _ = env
    r = client.post("/api/v1/widgets", json={"name": "a"})
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "idempotency_key_required"
    assert err["request_id"]


def test_blank_key_422(env) -> None:
    client, _ = env
    r = client.post("/api/v1/widgets", json={"name": "a"}, headers={"Idempotency-Key": "   "})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "idempotency_key_required"


def test_same_key_body_replays_without_rerun(env) -> None:
    client, calls = env
    headers = {"Idempotency-Key": "key-1"}
    r1 = client.post("/api/v1/widgets", json={"name": "a"}, headers=headers)
    assert r1.status_code == 201
    first = r1.json()
    r2 = client.post("/api/v1/widgets", json={"name": "a"}, headers=headers)
    assert r2.status_code == 201
    assert r2.json() == first
    # 핸들러는 1회만 실행 — 두 번째는 저장 응답 재생
    assert calls["n"] == 1


def test_same_key_different_body_409(env) -> None:
    client, calls = env
    headers = {"Idempotency-Key": "key-2"}
    r1 = client.post("/api/v1/widgets", json={"name": "a"}, headers=headers)
    assert r1.status_code == 201
    r2 = client.post("/api/v1/widgets", json={"name": "b"}, headers=headers)
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "idempotency_conflict"
    assert calls["n"] == 1


def test_different_principal_independent(env) -> None:
    client, calls = env
    headers = {"Idempotency-Key": "key-3"}
    r1 = client.post(
        "/api/v1/widgets",
        json={"name": "a"},
        headers={**headers, "x-test-principal": "user:u1"},
    )
    assert r1.status_code == 201
    r2 = client.post(
        "/api/v1/widgets",
        json={"name": "a"},
        headers={**headers, "x-test-principal": "user:u2"},
    )
    assert r2.status_code == 201
    # 다른 principal은 독립 — 같은 키·본문이라도 재실행된다
    assert r2.json() != r1.json()
    assert calls["n"] == 2


def test_different_route_independent(env) -> None:
    # route 문자열이 다르면 같은 principal+key+body도 독립 레코드
    client, calls = env
    headers = {"Idempotency-Key": "key-4"}
    r1 = client.post("/api/v1/widgets", json={"name": "a"}, headers=headers)
    r2 = client.post("/api/v1/gadgets", json={"name": "a"}, headers=headers)
    assert r1.status_code == 201 and r2.status_code == 201
    assert r2.json() != r1.json()
    assert calls["n"] == 2


# ---- store 수준: 원자 선점·pending·만료 재사용 (리뷰 M2 회귀) ----


def _claim(store: Store, key: str = "k", body: str = '{"a":1}') -> dict:
    from agentcenter.security import hash_token

    return store.idempotency_claim(
        "user:u1",
        "/api/v1/widgets",
        hash_token(key),
        store.hash_request_body(body),
    )


def test_claim_pending_blocks_second_claim(tmp_path) -> None:
    """선점 후 응답 기록 전 — 두 번째 claim은 existing(pending)을 받는다."""
    store = Store(tmp_path / "c.db")
    try:
        first = _claim(store)
        assert first["state"] == "claimed"
        assert first["row"]["response_status"] is None
        second = _claim(store)
        assert second["state"] == "existing"
        assert second["row"]["id"] == first["row"]["id"]
        assert second["row"]["response_status"] is None
    finally:
        store.close()


def test_claim_complete_then_replay(tmp_path) -> None:
    """pending 완성 후 같은 키는 existing(응답 있음)을 받는다."""
    from agentcenter.security import hash_token

    store = Store(tmp_path / "c.db")
    try:
        first = _claim(store)
        assert first["state"] == "claimed"
        store.idempotency_store(
            "user:u1",
            "/api/v1/widgets",
            hash_token("k"),
            store.hash_request_body('{"a":1}'),
            response_status=201,
            redacted_response='{"id":"w-1"}',
        )
        second = _claim(store)
        assert second["state"] == "existing"
        assert second["row"]["response_status"] == 201
        assert '"w-1"' in str(second["row"]["redacted_response"])
    finally:
        store.close()


def test_claim_replaces_expired_record(tmp_path) -> None:
    """TTL 만료 레코드는 claim이 제거하고 키 재사용을 허용한다 —
    예전 구현은 만료 후 INSERT가 UNIQUE에 영구 충돌했다."""
    from datetime import timedelta

    from agentcenter.security import hash_token
    from agentcenter.store.util import _iso, _now

    store = Store(tmp_path / "c.db")
    try:
        # 과거에 만료된 완료 레코드를 직접 심는다.
        store.idempotency_store(
            "user:u1",
            "/api/v1/widgets",
            hash_token("old"),
            store.hash_request_body('{"a":1}'),
            response_status=200,
            redacted_response="{}",
            ttl_hours=1,
        )
        with store.tx() as c:
            c.execute(
                "UPDATE idempotency_records SET expires_at=?",
                (_iso(_now() - timedelta(hours=1)),),
            )
        # 만료 행은 lookup에 안 잡히고, claim은 삭제 후 새로 선점한다.
        assert store.idempotency_lookup("user:u1", "/api/v1/widgets", hash_token("old")) is None
        res = _claim(store, key="old")
        assert res["state"] == "claimed"
        # 재사용된 키도 정상 완성된다.
        store.idempotency_store(
            "user:u1",
            "/api/v1/widgets",
            hash_token("old"),
            store.hash_request_body('{"a":1}'),
            response_status=201,
            redacted_response='{"id":"w-2"}',
        )
        rec = store.idempotency_lookup("user:u1", "/api/v1/widgets", hash_token("old"))
        assert rec is not None and rec["response_status"] == 201
    finally:
        store.close()


def test_claim_reclaims_stale_pending(tmp_path) -> None:
    """pending 행이 stale 임계(600s)를 넘기면 크래시로 보고 재선점한다."""
    from datetime import timedelta

    from agentcenter.store.util import _iso, _now

    store = Store(tmp_path / "c.db")
    try:
        first = _claim(store)
        assert first["state"] == "claimed"
        with store.tx() as c:
            c.execute(
                "UPDATE idempotency_records SET created_at=?",
                (_iso(_now() - timedelta(seconds=700)),),
            )
        second = _claim(store)
        assert second["state"] == "claimed"
        assert second["row"]["id"] != first["row"]["id"]
    finally:
        store.close()
