"""spec 014 — GET /api/v1/runs/{run_id}/tasks API 의미론."""

from __future__ import annotations

import secrets

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.security import SESSION_COOKIE, hash_token
from agentcenter.store.db import Store

TASKS_URL = "/api/v1/runs/{run_id}/tasks"


@pytest.fixture()
def api_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "api.db")
    app = create_app(settings=Settings(mode="debug", db_path=tmp_path / "api.db"), store=store)
    yield store, app
    store.close()


def _cookie(token: str) -> dict[str, str]:
    return {"Cookie": f"{SESSION_COOKIE}={token}"}


def _seed_viewer(store: Store, org_name: str = "TasksOrg") -> tuple[str, str]:
    org = store.create_organization(org_name)
    oid = str(org["id"])
    user = store.upsert_oidc_user(
        "https://idp.test", f"tasks-viewer-{org_name}", display_name="viewer"
    )
    store.ensure_membership(oid, str(user["id"]), role="viewer")
    token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(user["id"], hash_token(token), org_id=oid)
    return oid, token


def _seed_run(
    store: Store,
    organization_id: str,
    *,
    client_name: str = "omp",
    external_run_id: str = "run-1",
) -> dict:
    agent = store.create_agent(
        organization_id,
        machine_id="machine-1",
        client_name=client_name,
        registration_mode="connector",
    )
    session = store.create_agent_session(
        organization_id,
        agent_id=str(agent["id"]),
        external_session_id=f"session-{external_run_id}",
    )
    return store.create_run(
        organization_id,
        session_id=str(session["id"]),
        external_run_id=external_run_id,
        status="running",
    )


def _upsert_tasks(
    store: Store,
    organization_id: str,
    run_id: str,
    *,
    phases: list[dict],
    agent_vocab: str = "omp",
) -> None:
    store.upsert_run_task_state(
        organization_id,
        run_id=run_id,
        agent_vocab=agent_vocab,
        fingerprint="a" * 64,
        phases=phases,
        truncated=False,
        occurred_at="2026-12-12T05:14:03Z",
        source_observed_at="2026-12-12T05:14:03Z",
    )


def _get_tasks(client: TestClient, token: str, run_id: str):
    return client.get(TASKS_URL.format(run_id=run_id), headers=_cookie(token))


def test_tasks_collected_response_contract(api_env) -> None:
    store, app = api_env
    oid, token = _seed_viewer(store)
    run = _seed_run(store, oid, client_name="omp")
    phases = [
        {
            "name": "Backend",
            "tasks": [
                {"content": "Enforce verified email", "status": "completed"},
                {"content": "Ship tasks API", "status": "in_progress"},
            ],
        }
    ]
    _upsert_tasks(store, oid, str(run["id"]), phases=phases)

    with TestClient(app) as client:
        response = _get_tasks(client, token, str(run["id"]))

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {
        "collection_state",
        "agent_client",
        "phases",
        "progress",
        "truncated",
        "fingerprint",
        "source_observed_at",
        "updated_at",
    }
    assert body["collection_state"] == "collected"
    assert body["agent_client"] == "omp"
    assert body["phases"] == phases
    assert body["progress"] == {"done": 1, "total": 2}
    assert body["truncated"] is False
    assert body["fingerprint"] == "a" * 64
    assert body["source_observed_at"] == "2026-12-12T05:14:03Z"
    assert body["updated_at"]


def test_tasks_empty_phases_is_collected_not_not_available(api_env) -> None:
    store, app = api_env
    oid, token = _seed_viewer(store)
    run = _seed_run(store, oid)
    _upsert_tasks(store, oid, str(run["id"]), phases=[])

    with TestClient(app) as client:
        response = _get_tasks(client, token, str(run["id"]))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["collection_state"] == "collected"
    assert body["phases"] == []
    assert body["progress"] == {"done": 0, "total": 0}


def test_tasks_not_available_when_run_has_no_projection(api_env) -> None:
    store, app = api_env
    oid, token = _seed_viewer(store)
    run = _seed_run(store, oid, client_name="omp")

    with TestClient(app) as client:
        response = _get_tasks(client, token, str(run["id"]))

    assert response.status_code == 200, response.text
    assert response.json() == {
        "collection_state": "not_available",
        "phases": None,
        "progress": None,
    }


@pytest.mark.parametrize(
    "client_name",
    ["gemini", "gemini-desktop", "antigravity", "antigravity-desktop"],
)
def test_tasks_unsupported_agent_family(api_env, client_name: str) -> None:
    store, app = api_env
    oid, token = _seed_viewer(store)
    run = _seed_run(store, oid, client_name=client_name)

    with TestClient(app) as client:
        response = _get_tasks(client, token, str(run["id"]))

    assert response.status_code == 200, response.text
    assert response.json() == {
        "collection_state": "unsupported",
        "phases": None,
        "progress": None,
    }


def test_tasks_collected_wins_even_for_unsupported_agent(api_env) -> None:
    """3치 판정은 투영 행 존재가 최우선 — 수집된 사실을 unsupported로 되돌리지 않는다."""
    store, app = api_env
    oid, token = _seed_viewer(store)
    run = _seed_run(store, oid, client_name="antigravity")
    _upsert_tasks(store, oid, str(run["id"]), phases=[], agent_vocab="antigravity")

    with TestClient(app) as client:
        response = _get_tasks(client, token, str(run["id"]))

    assert response.status_code == 200, response.text
    assert response.json()["collection_state"] == "collected"


def test_tasks_unregistered_run_is_404(api_env) -> None:
    store, app = api_env
    _oid, token = _seed_viewer(store)

    with TestClient(app) as client:
        response = _get_tasks(client, token, "missing-run")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_tasks_other_organization_run_is_404(api_env) -> None:
    store, app = api_env
    oid, token = _seed_viewer(store)
    other = store.create_organization("OtherTasksOrg")
    other_oid = str(other["id"])
    other_run = _seed_run(store, other_oid)
    own_run = _seed_run(store, oid, external_run_id="own-run")

    with TestClient(app) as client:
        assert _get_tasks(client, token, str(other_run["id"])).status_code == 404
        assert _get_tasks(client, token, str(own_run["id"])).status_code == 200


def test_runs_list_includes_task_progress_with_one_batch_lookup(api_env, monkeypatch) -> None:
    """UT-TASK-13 — 투영 Run만 진행 수치를 싣고, 미투영 Run은 null이며 N+1이 없다."""
    store, app = api_env
    oid, token = _seed_viewer(store)
    projected = _seed_run(store, oid, external_run_id="with-task-progress")
    unprojected = _seed_run(
        store, oid, client_name="opencode", external_run_id="without-task-progress"
    )
    phases = [
        {
            "name": "Backend",
            "tasks": [
                {"content": "completed item", "status": "completed"},
                {"content": "abandoned item", "status": "abandoned"},
                {"content": "pending item", "status": "pending"},
            ],
        }
    ]
    _upsert_tasks(store, oid, str(projected["id"]), phases=phases)

    lookups: list[list[str]] = []
    original = store.list_run_task_progress

    def spy(organization_id: str, run_ids: list[str]):
        lookups.append(list(run_ids))
        return original(organization_id, run_ids)

    monkeypatch.setattr(store, "list_run_task_progress", spy)

    with TestClient(app) as client:
        response = client.get("/api/v1/runs", headers=_cookie(token))

    assert response.status_code == 200, response.text
    assert len(lookups) == 1
    assert {str(projected["id"]), str(unprojected["id"])} <= set(lookups[0])
    items = {str(item["id"]): item for item in response.json()["items"]}
    assert items[str(projected["id"])]["task_progress"] == {"done": 2, "total": 3}
    assert items[str(unprojected["id"])]["task_progress"] is None
