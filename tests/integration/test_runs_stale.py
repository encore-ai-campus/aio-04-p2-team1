"""GET /api/v1/runs?stale=1 — 정체 작업 큐 필터 통합 테스트.

판정 규칙(routers/observability/runs.py 주석과 동일):
- status ∈ {unknown, idle, queued, running} — terminal과 명시적 대기
  상태(waiting_input/waiting_approval)는 제외.
- 마지막 활동 = COALESCE(NULLIF(last_observed_at,''), updated_at)이
  now - 30분 이전.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agentcenter.api.app import create_app  # noqa: E402
from agentcenter.config import Settings  # noqa: E402
from agentcenter.security import SESSION_COOKIE, hash_token  # noqa: E402
from agentcenter.store.db import Store  # noqa: E402

OLD = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
RECENT = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()


@pytest.fixture()
def env(tmp_path):
    settings = Settings(
        mode="debug",
        db_path=tmp_path / "agentcenter.db",
        artifact_root=tmp_path / "artifacts",
        sse_poll_seconds=0.01,
        sse_keepalive_seconds=0.02,
    )
    store = Store(tmp_path / "agentcenter.db")
    app = create_app(settings=settings, store=store)
    yield store, app, settings
    store.close()


def _viewer(store, org_name: str, sub: str):
    user = store.upsert_oidc_user(
        "https://idp.test", sub, display_name=sub, email=f"{sub}@example.com"
    )
    org = store.create_organization(org_name)
    store.ensure_membership(str(org["id"]), str(user["id"]), role="viewer")
    token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(str(user["id"]), hash_token(token), org_id=str(org["id"]))
    return org, {"Cookie": f"{SESSION_COOKIE}={token}"}


def _session_with_runs(store, org_id: str) -> None:
    machine = store.create_machine(org_id, "dev-box", os="linux")
    agent = store.create_agent(org_id, machine_id=str(machine["id"]), client_name="claude-code")
    sess = store.create_agent_session(
        org_id, agent_id=str(agent["id"]), external_session_id="sess-1"
    )
    # 정체: running + 2시간 무활동.
    store.create_run(
        org_id,
        session_id=str(sess["id"]),
        external_run_id="stale-run",
        status="running",
        last_observed_at=OLD,
    )
    # 정상: running + 최근 활동.
    store.create_run(
        org_id,
        session_id=str(sess["id"]),
        external_run_id="fresh-run",
        status="running",
        last_observed_at=RECENT,
    )
    # 대기 상태는 무활동이어도 정체가 아니다(승인·입력 대기 = 정상 대기).
    store.create_run(
        org_id,
        session_id=str(sess["id"]),
        external_run_id="waiting-run",
        status="waiting_approval",
        last_observed_at=OLD,
    )
    # terminal 제외.
    store.create_run(
        org_id,
        session_id=str(sess["id"]),
        external_run_id="done-run",
        status="completed",
        last_observed_at=OLD,
    )
    # last_observed_at 미기록('') → updated_at 폴백. 방금 생성돼 fresh 취급.
    store.create_run(
        org_id,
        session_id=str(sess["id"]),
        external_run_id="unobserved-run",
        status="queued",
        last_observed_at="",
    )


def _ids(body: dict[str, Any]) -> set[str]:
    return {str(i.get("external_run_id")) for i in body["items"]}


def test_runs_stale_filter(env) -> None:
    store, app, _ = env
    org, headers = _viewer(store, "OrgStale", "u-stale")
    _session_with_runs(store, str(org["id"]))

    with TestClient(app) as c:
        r = c.get("/api/v1/runs?stale=1&limit=50", headers=headers)
        assert r.status_code == 200, r.text
        assert _ids(r.json()) == {"stale-run"}
        item = r.json()["items"][0]
        assert item["status"] == "running"
        assert item["client_name"] == "claude-code"
        assert item["last_observed_at"] == OLD

        # stale 미지정 시 기존 동작 — 필터 없이 전체 반환.
        r2 = c.get("/api/v1/runs?limit=50", headers=headers)
        assert len(r2.json()["items"]) == 5

        # stale=1 + 명시 status 조합 — running만 정체 대상.
        r3 = c.get("/api/v1/runs?stale=1&status=queued&limit=50", headers=headers)
        assert r3.json()["items"] == []


def test_runs_stale_excludes_session_ended(env) -> None:
    store, app, _ = env
    org, headers = _viewer(store, "OrgStaleEnded", "u-stale-ended")
    agent = store.create_agent(
        str(org["id"]), client_name="claude-code", display_name="claude-code",
        provider_family="anthropic", model_label="claude", registration_mode="connector",
    )
    sess = store.create_agent_session(
        str(org["id"]), agent_id=str(agent["id"]), external_session_id="sess-ended",
    )
    store.create_run(
        str(org["id"]), session_id=str(sess["id"]), external_run_id="ended-run",
        status="running", last_observed_at=OLD,
    )
    store.touch_agent_session(str(sess["id"]), ended_at=OLD)
    with TestClient(app) as c:
        r = c.get("/api/v1/runs?stale=1&limit=50", headers=headers)
        assert r.status_code == 200, r.text
        assert _ids(r.json()) == set()
