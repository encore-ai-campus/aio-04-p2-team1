"""runtime 사용자 피드백 API 테스트 (migration 12)."""

from __future__ import annotations

from fastapi.testclient import TestClient

from ._helpers import (  # noqa: F401
    _cookie,
    _seed,
)

FEEDBACK_URL = "/api/v1/runtime/feedback"


def _seed_run(store, oid: str) -> dict:
    agent_row = store.create_agent(oid, client_name="rt", registration_mode="manual")
    sess = store.create_agent_session(
        oid, agent_id=str(agent_row["id"]), external_session_id="ext-fb"
    )
    return store.create_run(
        oid, session_id=str(sess["id"]), external_run_id="r-fb", status="running"
    )


def test_post_feedback_ok_and_idempotent_upsert(api_env) -> None:
    store, app, _svc = api_env
    oid, op, _vw = _seed(store)
    run = _seed_run(store, oid)
    rid = str(run["id"])
    with TestClient(app) as c:
        body = {
            "rating": 1,
            "message_id": "m1",
            "reason": "helpful",
            "comment": "좋아요",
            "latency_ms": 42,
        }
        r1 = c.post(f"/api/v1/runtime/runs/{rid}/feedback", json=body, headers=_cookie(op))
        assert r1.status_code == 200, r1.text
        first = r1.json()
        assert first["rating"] == 1
        assert first["run_id"] == rid
        assert first["message_id"] == "m1"
        assert first["session_id"] == str(run["session_id"])

        # 동일 메시지 재전송 — 행 1개, rating 갱신.
        body["rating"] = -1
        r2 = c.post(f"/api/v1/runtime/runs/{rid}/feedback", json=body, headers=_cookie(op))
        assert r2.status_code == 200, r2.text
        second = r2.json()
        assert second["id"] == first["id"]
        assert second["rating"] == -1
        assert second["created_at"] == first["created_at"]

        rows = store.list_runtime_feedback(organization_id=oid, run_id=rid)
        assert len(rows) == 1


def test_post_feedback_invalid_rating_422(api_env) -> None:
    store, app, _svc = api_env
    oid, op, _vw = _seed(store)
    rid = str(_seed_run(store, oid)["id"])
    with TestClient(app) as c:
        r = c.post(
            f"/api/v1/runtime/runs/{rid}/feedback",
            json={"rating": 0, "message_id": "m1"},
            headers=_cookie(op),
        )
        assert r.status_code == 422, r.text
        assert r.json()["error"]["code"] == "validation_failed"


def test_get_feedback_requires_operator_and_filters(api_env) -> None:
    store, app, _svc = api_env
    oid, op, vw = _seed(store)
    rid = str(_seed_run(store, oid)["id"])
    store.upsert_runtime_feedback(organization_id=oid, run_id=rid, message_id="m1", rating=1)
    store.upsert_runtime_feedback(organization_id=oid, run_id=rid, message_id="m2", rating=-1)
    with TestClient(app) as c:
        denied = c.get(FEEDBACK_URL, headers=_cookie(vw))
        assert denied.status_code == 403

        ok = c.get(FEEDBACK_URL, headers=_cookie(op))
        assert ok.status_code == 200, ok.text
        body = ok.json()
        assert body["next_cursor"] is None
        assert len(body["items"]) == 2

        up = c.get(FEEDBACK_URL, params={"rating": 1, "run_id": rid}, headers=_cookie(op))
        assert up.status_code == 200
        items = up.json()["items"]
        assert len(items) == 1 and items[0]["message_id"] == "m1"


def test_post_feedback_other_org_run_404(api_env) -> None:
    store, app, _svc = api_env
    oid, op, _vw = _seed(store)
    other = store.create_organization("OtherOrg")
    other_oid = str(other["id"])
    other_run = _seed_run(store, other_oid)
    rid = str(other_run["id"])
    with TestClient(app) as c:
        r = c.post(
            f"/api/v1/runtime/runs/{rid}/feedback",
            json={"rating": 1, "message_id": "m1"},
            headers=_cookie(op),
        )
        assert r.status_code == 404, r.text
        assert r.json()["error"]["code"] == "not_found"
        # org 스코프 run이 아니므로 아무 행도 생기지 않는다.
        assert store.list_runtime_feedback(organization_id=oid) == []
    assert oid
