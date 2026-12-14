"""runtime runs API 계약 테스트 — evaluate/cancel/resume 포함."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from agentcenter.config import Settings

from ._helpers import (  # noqa: F401
    RUNS_URL,
    _cookie,
    _create_agent,
    _idem,
    _seed,
    _seed_eval_run,
)


def test_run_create_202_and_idempotency(api_env) -> None:
    store, app, svc = api_env
    _oid, op, vw = _seed(store)
    with TestClient(app) as c:
        agent = _create_agent(c, op)
        body = {"agent_id": agent["id"], "task": "문서 검색해줘"}
        # Idempotency-Key 누락 → 422.
        r = c.post(RUNS_URL, json=body, headers=_cookie(op))
        assert r.status_code == 422
        assert r.json()["error"]["code"] == "idempotency_key_required"
        # 정상 → 202.
        r = c.post(RUNS_URL, json=body, headers={**_cookie(op), **_idem("run-1")})
        assert r.status_code == 202, r.text
        data = r.json()
        assert data["status"] == "queued"
        assert data["run_id"]
        # 동일 키+본문 재시도 → 저장된 응답 재생(새 run 없음).
        r2 = c.post(RUNS_URL, json=body, headers={**_cookie(op), **_idem("run-1")})
        assert r2.status_code == 202
        assert r2.json()["run_id"] == data["run_id"]
        assert len(svc.runs) == 1
        # 동일 키+다른 본문 → 409.
        r3 = c.post(
            RUNS_URL,
            json={"agent_id": agent["id"], "task": "다른 작업"},
            headers={**_cookie(op), **_idem("run-1")},
        )
        assert r3.status_code == 409
        # viewer는 run 생성 불가.
        assert (
            c.post(RUNS_URL, json=body, headers={**_cookie(vw), **_idem("run-2")}).status_code
            == 403
        )
        # D11: 다른 생성자의 run은 viewer에게 숨긴다.
        r = c.get(f"{RUNS_URL}/{data['run_id']}", headers=_cookie(vw))
        assert r.status_code == 404
        assert c.get(f"{RUNS_URL}/{data['run_id']}", headers=_cookie(op)).status_code == 200
        # 미존재 run → 404.
        assert c.get(f"{RUNS_URL}/nope", headers=_cookie(vw)).status_code == 404


def test_personal_agent_run_and_creator_boundary(api_env, monkeypatch) -> None:
    """D11 / SV04-V12·V13·V16: 개인 런만 실행하고 서로의 결과는 숨긴다."""
    import secrets

    from agentcenter.security import hash_token

    store, app, svc = api_env
    oid, op, viewer_a = _seed(store)
    user_b = store.upsert_oidc_user("https://idp.test", "rt-viewer-b")
    store.ensure_membership(oid, str(user_b["id"]), role="viewer")
    viewer_b = "sess_" + secrets.token_urlsafe(24)
    store.create_session(user_b["id"], hash_token(viewer_b), org_id=oid)
    approver_user = store.upsert_oidc_user("https://idp.test", "rt-approver")
    store.ensure_membership(oid, str(approver_user["id"]), role="approver")
    approver_token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(approver_user["id"], hash_token(approver_token), org_id=oid)
    with TestClient(app) as c:
        personal = _create_agent(
            c, op, name="Conversation Assistant", tools=["conversation_read_own"]
        )
        admin = _create_agent(
            c, op, name="Conversation Administrator", tools=["conversation_read_admin"]
        )
        ordinary = _create_agent(c, op, name="other-agent", tools=["conversation_read_own"])
        for agent in (admin, ordinary):
            denied = c.post(
                RUNS_URL,
                json={"agent_id": agent["id"], "task": "secret"},
                headers={**_cookie(viewer_a), **_idem()},
            )
            assert denied.status_code in (403, 404), denied.text
        response = c.post(
            RUNS_URL,
            json={"agent_id": personal["id"], "task": "private"},
            headers={**_cookie(viewer_a), **_idem()},
        )
        assert response.status_code == 202, response.text
        approver_run = c.post(
            RUNS_URL,
            json={"agent_id": personal["id"], "task": "approver private"},
            headers={**_cookie(approver_token), **_idem()},
        )
        assert approver_run.status_code == 202, approver_run.text
        assert (
            c.post(
                RUNS_URL,
                json={"agent_id": admin["id"], "task": "forbidden"},
                headers={**_cookie(approver_token), **_idem()},
            ).status_code
            == 403
        )
        rid = response.json()["run_id"]
        assert c.get(f"{RUNS_URL}/{rid}", headers=_cookie(viewer_a)).status_code == 200
        assert c.get(f"{RUNS_URL}/{rid}", headers=_cookie(viewer_b)).status_code == 404
        assert c.get(f"{RUNS_URL}/{rid}", headers=_cookie(op)).status_code == 200
        assert svc.runs[rid]["created_by"].startswith("user:")
        observed_agent = store.create_agent(oid, client_name="personal", registration_mode="manual")
        observed_session = store.create_agent_session(
            oid, agent_id=str(observed_agent["id"]), external_session_id="personal-1"
        )
        observed_run = store.create_run(
            oid, session_id=str(observed_session["id"]), external_run_id="personal-1"
        )
        with store.tx() as db:
            db.execute(
                "UPDATE runs SET created_by=? WHERE id=?",
                (svc.runs[rid]["created_by"], observed_run["id"]),
            )
        store.insert_event(
            organization_id=oid,
            connector_id="",
            event_id="private-event",
            resolved_run_id=str(observed_run["id"]),
            type="runtime.tool_result",
            occurred_at="2026-01-01T00:00:00+00:00",
            received_at="2026-01-01T00:00:00+00:00",
            payload=json.dumps({"secret": "viewer-a-only"}),
        )
        # SV04-V16: 타인 런에는 피드백도 남길 수 없다(404), 본인·operator는 가능.
        fb = {"message_id": "m1", "rating": 1}
        fb_url = f"{RUNS_URL}/{observed_run['id']}/feedback"
        assert c.post(fb_url, json=fb, headers=_cookie(viewer_b)).status_code == 404
        assert c.post(fb_url, json=fb, headers=_cookie(viewer_a)).status_code == 200
        assert c.post(fb_url, json=fb, headers=_cookie(op)).status_code == 200
        event_url = f"{RUNS_URL}/{observed_run['id']}/events"
        assert c.get(event_url, headers=_cookie(viewer_a)).json()["items"]
        assert c.get(event_url, headers=_cookie(viewer_b)).status_code == 404
        assert c.get(event_url, headers=_cookie(op)).status_code == 200
        # D11 / SV04-V15: 머신 API 키에는 개인 사용자 신원이 없다.
        monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
        assert (
            c.post(
                RUNS_URL,
                json={"agent_id": personal["id"], "task": "private"},
                headers={"X-API-Key": "test-machine-key", **_idem()},
            ).status_code
            == 403
        )


def test_run_cancel_and_resume(api_env) -> None:
    store, app, svc = api_env
    _oid, op, _vw = _seed(store)
    with TestClient(app) as c:
        agent = _create_agent(c, op)
        r = c.post(
            RUNS_URL,
            json={"agent_id": agent["id"], "task": "t"},
            headers={**_cookie(op), **_idem("run-c")},
        )
        rid = r.json()["run_id"]
        # resume — queued 상태라 409.
        r = c.post(f"{RUNS_URL}/{rid}/resume", json={}, headers={**_cookie(op), **_idem("rs-1")})
        assert r.status_code == 409
        # cancel → cancelled.
        r = c.post(f"{RUNS_URL}/{rid}/cancel", json={}, headers={**_cookie(op), **_idem("cx-1")})
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "cancelled"
        # 취소된 run 재취소 → 409.
        r = c.post(f"{RUNS_URL}/{rid}/cancel", json={}, headers={**_cookie(op), **_idem("cx-2")})
        assert r.status_code == 409
        # 미존재 → 404.
        r_nope = c.post(
            f"{RUNS_URL}/nope/cancel",
            json={},
            headers={**_cookie(op), **_idem("cx-3")},
        )
        assert r_nope.status_code == 404


def test_run_events_pagination(api_env) -> None:
    """GET /runtime/runs/{id}/events — 실제 events 테이블 경로."""
    store, app, _svc = api_env
    oid, op, vw = _seed(store)
    # runs 행은 observability 경로로 직접 시드 — service.start_run이
    # 실제 구현되면 같은 행을 만든다.
    agent_row = store.create_agent(oid, client_name="rt", registration_mode="manual")
    sess = store.create_agent_session(
        oid, agent_id=str(agent_row["id"]), external_session_id="ext-1"
    )
    run = store.create_run(oid, session_id=str(sess["id"]), external_run_id="r1", status="running")
    rid = str(run["id"])
    now = "2026-01-01T00:00:00+00:00"
    for i in range(3):
        store.insert_event(
            organization_id=oid,
            connector_id="",
            event_id=f"{rid}:{i}",
            resolved_run_id=rid,
            type="runtime.llm_call",
            occurred_at=now,
            received_at=now,
            payload=json.dumps({"step": i}),
        )
    with TestClient(app) as c:
        assert c.get(f"{RUNS_URL}/{rid}/events", headers=_cookie(vw)).status_code == 404
        r = c.get(f"{RUNS_URL}/{rid}/events", headers=_cookie(op))
        assert r.status_code == 200, r.text
        body = r.json()
        assert len(body["items"]) == 3
        assert body["items"][0]["type"] == "runtime.llm_call"
        # limit=2 → next_cursor로 다음 페이지.
        r2 = c.get(f"{RUNS_URL}/{rid}/events", params={"limit": 2}, headers=_cookie(op))
        assert len(r2.json()["items"]) == 2
        nc = r2.json()["next_cursor"]
        assert nc
        r3 = c.get(
            f"{RUNS_URL}/{rid}/events",
            params={"limit": 2, "cursor": nc},
            headers=_cookie(op),
        )
        assert len(r3.json()["items"]) == 1
        # 다른 조직 run → 404.
        other = store.create_organization("Other")
        ooid = str(other["id"])
        oagent = store.create_agent(ooid, client_name="x", registration_mode="manual")
        osess = store.create_agent_session(
            ooid, agent_id=str(oagent["id"]), external_session_id="e"
        )
        orun = store.create_run(ooid, session_id=str(osess["id"]), external_run_id="or")
        assert c.get(f"{RUNS_URL}/{orun['id']}/events", headers=_cookie(vw)).status_code == 404


def test_evaluate_run_returns_judge_score(api_env, monkeypatch) -> None:
    """POST /runtime/runs/{id}/evaluate — judge 점수·배너를 정상 반환한다."""
    store, app, _svc = api_env
    oid, op, _vw = _seed(store)
    rid = _seed_eval_run(store, oid)

    def fast_judge(provider, *, context: str, claims: list[str]) -> dict:
        return {
            "score": 0.87,
            "verdict": {
                "supported_lines": ["서울의 인구는 약 940만 명이다"],
                "unsupported_lines": [],
                "reason": "컨텍스트에서 직접 확인됨",
            },
        }

    def fast_rubric(provider, *, task, answer, context="") -> dict:
        return {
            "criteria": {
                "correctness": 9,
                "completeness": 8,
                "clarity": 8,
                "format_compliance": 7,
            },
            "weighted_score": 8.25,
            "passed": True,
            "weakest": "format_compliance",
            "feedback": "형식 보완",
            "critical_fail": False,
        }

    monkeypatch.setattr("agentcenter.api.routers.runtime.runs.faithfulness_score", fast_judge)
    monkeypatch.setattr("agentcenter.api.routers.runtime.runs.rubric_score", fast_rubric)
    with TestClient(app) as c:
        # lifespan이 주입한 settings에 judge 모델만 지정한다(미지정 시 503).
        c.app.state.settings.llm_judge_model = "test-judge"
        r = c.post(
            f"{RUNS_URL}/{rid}/evaluate",
            headers={**_cookie(op), **_idem()},
            json={},
        )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["run_id"] == rid
    assert body["score"] == 0.87
    assert body["supported_lines"] == ["서울의 인구는 약 940만 명이다"]
    assert body["unsupported_lines"] == []
    assert body["reason"] == "컨텍스트에서 직접 확인됨"
    assert body["rubric"]["passed"] is True
    assert body["rubric"]["weighted_score"] == 8.25
    assert body["rubric"]["weakest"] == "format_compliance"


async def test_evaluate_run_judge_does_not_block_event_loop(api_env, tmp_path, monkeypatch) -> None:
    """B1-F1 재현 — 동기 judge가 이벤트 루프를 막아 전체 테넌트를 멈추는지.

    judge를 0.5s sleep 스텁으로 교체하고 evaluate 요청 도중 하트비트 tick을 센다.
    루프가 막히면 tick이 거의 0에 가깝고(수정 전), to_thread가 워커 스레드로
    judge를 넘기면 tick이 크게 증가한다(수정 후).
    """
    import asyncio
    import time

    import httpx

    store, app, _svc = api_env
    oid, op, _vw = _seed(store)
    rid = _seed_eval_run(store, oid)

    # AsyncClient 경로는 lifespan을 타지 않으므로 app.state를 직접 구성한다.
    app.state.store = store
    app.state.settings = Settings(
        mode="debug",
        db_path=tmp_path / "eval-liveness.db",
        llm_judge_model="test-judge",
    )

    def slow_judge(provider, *, context: str, claims: list[str]) -> dict:
        time.sleep(0.5)
        return {
            "score": 0.5,
            "verdict": {"supported_lines": [], "unsupported_lines": [], "reason": ""},
        }

    monkeypatch.setattr("agentcenter.api.routers.runtime.runs.faithfulness_score", slow_judge)

    def quick_rubric(provider, *, task, answer, context="") -> dict:
        return {
            "criteria": {},
            "weighted_score": 8.0,
            "passed": True,
            "weakest": "",
            "feedback": "",
            "critical_fail": False,
        }

    monkeypatch.setattr("agentcenter.api.routers.runtime.runs.rubric_score", quick_rubric)

    ticks = 0
    stop = asyncio.Event()

    async def heartbeat() -> None:
        nonlocal ticks
        while not stop.is_set():
            ticks += 1
            await asyncio.sleep(0.01)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as ac:
        hb = asyncio.create_task(heartbeat())
        await asyncio.sleep(0.05)  # 하트비트 워밍업
        t0 = ticks
        r = await ac.post(
            f"{RUNS_URL}/{rid}/evaluate",
            headers={**_cookie(op), **_idem()},
            json={},
        )
        delta = ticks - t0
        stop.set()
        await hb

    assert r.status_code == 200, r.text
    assert delta >= 12, f"judge 동안 이벤트 루프 차단: tick {delta}회"
