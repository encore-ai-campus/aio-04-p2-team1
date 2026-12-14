"""US1~US5 통합 테스트 — 관제·이력 API (spec 005).

검증:
- POST /heartbeats: connector 전용, last_seen_at만 갱신, Run 상태 불변,
  Idempotency-Key 불요구(선택 적용 결정), revoked connector 차단.
- POST /events/batch: Idempotency-Key 필수, 부분 수용, (connector,event_id)
  중복 제거·충돌 감사, receive_cursor 독립, payload org/machine 주장 거부.
- GET /agents·/runs·/runs/{id}·/events: 조직 격리(404/빈 목록), 커서 페이지.
- POST/PATCH /manual-agents: 서버 provenance 강제, CAS 409, Run 미생성.
- GET /events/stream: Last-Event-ID 재개, 410 cursor_expired.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agentcenter.api.app import create_app  # noqa: E402
from agentcenter.config import Settings  # noqa: E402
from agentcenter.security import SESSION_COOKIE, hash_token  # noqa: E402
from agentcenter.store.db import Store  # noqa: E402

CONNECTOR_CREDENTIAL = "conn-cred-obs"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    from agentcenter.api.routers.observability import usage as usage_api

    # Each test has its own database/price table. Do not inherit a previous
    # app's process-wide price cache when verifying an isolated API instance.
    monkeypatch.setattr(usage_api, "_PRICE_TABLE_CACHE", None)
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


def _org_user(store, *, org_name: str, role: str, sub: str):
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


def _machine(store, org_id: str, name: str = "dev-box"):
    return store.create_machine(org_id, name, os="linux")


def _connector(store, org_id: str, machine_id: str,
               credential: str = CONNECTOR_CREDENTIAL):
    return store.create_connector(org_id, machine_id, hash_token(credential))


def _auth(credential: str = CONNECTOR_CREDENTIAL) -> dict[str, str]:
    return {"Authorization": f"Bearer {credential}"}


def _event(eid: str, etype: str = "run_state_changed", **over: Any) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "id": eid,
        "occurred_at": "2026-12-02T01:00:00Z",
        "session_id": "sess-ext-1",
        "run_id": "run-ext-1",
        "type": etype,
        "source_epoch": "proc-1",
        "source_sequence": 1,
        "payload": {"status": "running", "client_name": "claude-code"},
    }
    ev.update(over)
    return ev


def _batch(events: list[dict[str, Any]]) -> dict[str, Any]:
    return {"events": events}


@pytest.mark.parametrize("stage", ["before", "after"])
@pytest.mark.parametrize("retry_key", ["same", "new"])
def test_usage_write_failure_api_retry_and_restart(env, monkeypatch, stage, retry_key):
    store, app, settings = env
    org, _ = _org_user(store, org_name="Atomic usage", role="viewer", sub="atomic-user")
    oid = str(org["id"])
    machine = _machine(store, oid)
    _connector(store, oid, str(machine["id"]))
    original = store.insert_usage_record
    good = _event("atomic-good", etype="usage_reported", payload={
        "client_name": "atomic-client", "usage": {"input_tokens": 3, "output_tokens": 1},
    })
    failed = _event("atomic-failed", etype="usage_reported", session_id="retry-s",
                    run_id="retry-r", payload={"client_name": "retry-client", "usage": {
                        "input_tokens": 11, "output_tokens": 6, "cached_tokens": 2,
                    }})
    body = _batch([good, failed])

    def fail(**kwargs):
        if kwargs.get("input_tokens") == 11:
            if stage == "after":
                original(**kwargs)
            raise RuntimeError("synthetic usage storage failure")
        return original(**kwargs)

    with TestClient(app) as client:
        monkeypatch.setattr(store, "insert_usage_record", fail)
        first = client.post("/api/v1/events/batch", json=body,
                            headers={**_auth(), "Idempotency-Key": "atomic-retry"})
        assert first.status_code == 200
        assert first.json()["summary"] == {
            "accepted": 1, "duplicate": 0, "conflict": 0, "rejected": 1, "unresolved": 0,
        }
        assert store.get_event_by_connector_event(
            str(store._conn.execute("SELECT id FROM connectors").fetchone()[0]),
            "atomic-failed",
        ) is None
        assert store._conn.execute(
            "SELECT COUNT(*) FROM agents WHERE client_name='retry-client'",
        ).fetchone()[0] == 0
        assert store._conn.execute("SELECT COUNT(*) FROM usage_records").fetchone()[0] == 1
        monkeypatch.setattr(store, "insert_usage_record", original)
        key = "atomic-retry" if retry_key == "same" else "atomic-new-key"
        second = client.post("/api/v1/events/batch", json=body,
                             headers={**_auth(), "Idempotency-Key": key})
        assert second.status_code == 200
        assert [row["status"] for row in second.json()["results"]] == ["duplicate", "accepted"]
        replay = client.post("/api/v1/events/batch", json=body,
                             headers={**_auth(), "Idempotency-Key": key})
        assert replay.json() == second.json()
        before = {
            table: [dict(row) for row in store._conn.execute(
                f"SELECT * FROM {table}",  # noqa: S608 — fixed test table names
            )]
            for table in ("agent_sessions", "runs", "events", "usage_records")
        }

    # Reopen the database and construct a new app, without a listening server.
    store.close()
    restored = Store(settings.db_path)
    try:
        with TestClient(create_app(settings=settings, store=restored)) as client:
            third = client.post("/api/v1/events/batch", json=body,
                                headers={**_auth(), "Idempotency-Key": "atomic-after-restart"})
            assert [row["status"] for row in third.json()["results"]] == [
                "duplicate", "duplicate",
            ]
            cached = client.post("/api/v1/events/batch", json=body,
                                 headers={**_auth(), "Idempotency-Key": key})
            assert cached.json() == second.json()
            changed = dict(failed, payload={"client_name": "retry-client", "usage": {
                "input_tokens": 12, "output_tokens": 6,
            }})
            conflict = client.post("/api/v1/events/batch", json=_batch([changed]),
                                   headers={**_auth(), "Idempotency-Key": "atomic-conflict"})
            assert conflict.json()["results"][0]["status"] == "conflict"
            after = {
                table: [dict(row) for row in restored._conn.execute(
                    f"SELECT * FROM {table}",  # noqa: S608 — fixed test table names
                )]
                for table in before
            }
            assert after == before
            assert sum(row["input_tokens"] for row in after["usage_records"]) == 14
            assert sum(row["output_tokens"] for row in after["usage_records"]) == 7
    finally:
        restored.close()


def test_legacy_partial_usage_copy_recovers_only_reconciled_delta(env, tmp_path, monkeypatch):
    """기존 누락은 원문 재투영 대신 후속 집계를 뺀 고정 차액 ID로 복구한다."""
    from agentcenter.services import ingestion

    master, _, settings = env
    org, _ = _org_user(master, org_name="Legacy repair", role="viewer", sub="legacy-user")
    oid = str(org["id"])
    machine = _machine(master, oid)
    connector = _connector(master, oid, str(machine["id"]))
    scope = {"organization_id": oid, "machine_id": str(machine["id"]),
             "connector_id": str(connector["id"]), "max_payload_bytes": 4096}
    originals, corrections = [], []
    insert_usage = master.insert_usage_record
    # Construct legacy partial storage explicitly; this is synthetic fixture setup.
    for index in range(12):
        common = {"session_id": f"legacy-s-{index}", "run_id": f"legacy-r-{index}"}
        missing = _event(f"legacy-missing-{index}", etype="usage_reported", **common,
                         payload={"client_name": "legacy-client", "response_model": "test-model",
                                  "usage": {"input_tokens": 100, "output_tokens": 20,
                                            "cached_tokens": 60}})
        with monkeypatch.context() as patch:
            patch.setattr(master, "insert_usage_record", lambda **kwargs: None)
            assert ingestion.process_event(master, item=missing, **scope)["status"] == "accepted"
        followup = _event(f"legacy-followup-{index}", etype="usage_reported", **common,
                          payload={"client_name": "legacy-client", "response_model": "test-model",
                                   "usage": {"input_tokens": 90, "output_tokens": 15,
                                             "cached_tokens": 50}})
        ingestion.process_event(master, item=followup, **scope)
        originals.append(missing)
        corrections.append(_event(f"reconciled-gap-v1-{index}", etype="usage_reported", **common,
                                  payload={"client_name": "legacy-client",
                                           "response_model": "test-model", "usage": {
                                               "input_tokens": 10, "output_tokens": 5,
                                               "cached_tokens": 10,
                                           }}))
    assert master.insert_usage_record == insert_usage
    path = Path(settings.db_path)
    master.close()  # close/checkpoint this synthetic fixture before copying
    source_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    copied = tmp_path / "legacy-copy.sqlite"
    shutil.copy2(path, copied)
    settings = settings.model_copy(update={"db_path": copied})
    store = Store(copied)
    try:
        with TestClient(create_app(settings=settings, store=store)) as client:
            stable = {
                table: [dict(row) for row in store._conn.execute(
                    f"SELECT * FROM {table}",  # noqa: S608 — fixed test table names
                )] for table in ("agent_sessions", "runs", "usage_records", "events")
            }
            replay = client.post("/api/v1/events/batch", json=_batch(originals),
                                 headers={**_auth(), "Idempotency-Key": "legacy-originals"})
            assert replay.json()["summary"]["duplicate"] == 12
            assert store._conn.execute("SELECT COUNT(*) FROM usage_records").fetchone()[0] == 12
            repaired = client.post("/api/v1/events/batch", json=_batch(corrections),
                                   headers={**_auth(), "Idempotency-Key": "legacy-corrections"})
            assert repaired.json()["summary"]["accepted"] == 12
            cached = client.post("/api/v1/events/batch", json=_batch(corrections),
                                 headers={**_auth(), "Idempotency-Key": "legacy-corrections"})
            assert cached.json() == repaired.json()
            totals = store._conn.execute(
                "SELECT SUM(input_tokens),SUM(output_tokens),SUM(cached_tokens) FROM usage_records",
            ).fetchone()
            assert tuple(totals) == (1200, 240, 720)
            for table in ("agent_sessions", "runs"):
                assert [dict(row) for row in store._conn.execute(
                    f"SELECT * FROM {table}",  # noqa: S608 — fixed test table names
                )] == stable[table]
            for table in ("usage_records", "events"):
                current = {row["id"]: dict(row) for row in store._conn.execute(
                    f"SELECT * FROM {table}",  # noqa: S608 — fixed test table names
                )}
                assert all(current[row["id"]] == row for row in stable[table])
    finally:
        store.close()
    restored = Store(copied)
    try:
        with TestClient(create_app(settings=settings, store=restored)) as client:
            replay = client.post("/api/v1/events/batch", json=_batch(corrections),
                                 headers={**_auth(), "Idempotency-Key": "legacy-restart"})
            assert replay.json()["summary"]["duplicate"] == 12
            assert restored._conn.execute(
                "SELECT COUNT(*) FROM usage_records",
            ).fetchone()[0] == 24
            assert restored._conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        restored.close()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == source_hash


# ---------------- US1: heartbeat + events/batch ----------------


def test_linux_cli_observations_do_not_replace_windows_desktops(env):
    store, app, _ = env
    org, user = _org_user(store, org_name="OS runtime", role="viewer", sub="os-runtime")
    oid = str(org["id"])
    windows = store.create_machine(oid, "Windows", os="windows")
    linux = store.create_machine(oid, "WSL", os="linux")
    _connector(store, oid, str(windows["id"]))
    _connector(store, oid, str(linux["id"]), credential="linux-runtime")
    token = _session_token(store, str(user["id"]), oid)
    with TestClient(app) as client:
        for prefix, credential, names in [
            ("windows", CONNECTOR_CREDENTIAL,
             ("codex-desktop", "claude-desktop", "antigravity-desktop")),
            ("linux", "linux-runtime", ("codex", "claude-code", "antigravity")),
        ]:
            events = [_event(f"{prefix}-{i}", session_id=f"{prefix}-s-{i}",
                             run_id=f"{prefix}-r-{i}", payload={"client_name": name})
                      for i, name in enumerate(names)]
            response = client.post("/api/v1/events/batch", json=_batch(events),
                                   headers={**_auth(credential), "Idempotency-Key": prefix})
            assert response.status_code == 200
            assert response.json()["summary"]["accepted"] == 3
            report = dict.fromkeys(names, "running")
            if prefix == "linux":
                report.update(dict.fromkeys(
                    ("codex-desktop", "claude-desktop", "antigravity-desktop"), "unknown",
                ))
            assert client.post("/api/v1/heartbeats", json={"runtime_observations": report},
                               headers=_auth(credential)).status_code == 200
        agents = client.get("/api/v1/agents", headers={
            "Cookie": f"{SESSION_COOKIE}={token}",
        }).json()["items"]
        assert len(agents) == 6
        assert all(a["runtime_state"] == "running" for a in agents)


def test_legacy_step_replay_ignores_only_volatile_metadata(env):
    """구형 단계와 새 단계가 공존해도 원본 보존·진짜 충돌 거부를 유지한다."""
    store, app, _ = env
    org, _ = _org_user(store, org_name="Step replay", role="viewer", sub="step-replay")
    machine = _machine(store, str(org["id"]))
    connector = _connector(store, str(org["id"]), str(machine["id"]))
    eid = "step:sess-ext-1:call-1"
    payload = {
        "client_name": "codex-desktop", "surface": "desktop-app",
        "step_key": "call-1", "name": "test_tool", "status": "completed",
        "kind": "tool", "started_at": "2026-12-08T00:00:00Z",
        "ended_at": "2026-12-08T00:00:01Z", "duration_ms": 1000,
        "error": None, "result_summary": "synthetic OK", "attempt": 8,
        "title": "old title", "response_model": "old-model", "project": "old",
    }
    with TestClient(app) as client:
        def post(item, key):
            response = client.post(
                "/api/v1/events/batch", json=_batch([item]),
                headers={**_auth(), "Idempotency-Key": key},
            )
            assert response.status_code == 200
            return response.json()["results"][0]["status"]

        first = _event(eid, "run_step", payload=payload)
        assert post(first, "step-first") == "accepted"
        prior = store.get_event_by_connector_event(str(connector["id"]), eid)
        stable = {k: v for k, v in payload.items()
                  if k not in {"title", "response_model", "project"}}
        stable["attempt"] = None
        replay = _event(eid, "run_step", payload=stable, source_epoch="after-restart")
        assert post(replay, "step-replay") == "duplicate"
        # 구형 수집기가 그대로 남아 순번·모델을 바꿔 보내도 같은 핵심 단계다.
        assert post(_event(eid, "run_step", payload={
            **payload, "attempt": 3, "response_model": "new-model",
        }), "step-old-client") == "duplicate"
        for index, change in enumerate([
            {"status": "failed"}, {"result_summary": "changed result"},
            {"ended_at": "2026-12-08T00:00:02Z"}, {"duration_ms": 2000},
            {"name": "other_tool"}, {"client_name": "claude-code"},
            {"surface": "cli"}, {"step_key": "different"},
            {"extra_unrecognized": True}, {"error": "changed error"},
        ]):
            assert post(_event(eid, "run_step", payload={**stable, **change}),
                        f"step-conflict-{index}") == "conflict"
        assert post({**replay, "session_id": "other-session"}, "step-session") == "conflict"
        assert post({**replay, "run_id": "other-run"}, "step-run") == "conflict"
        assert post(_event(eid, "run_state_changed", payload={"status": "idle"}),
                    "step-other-type") == "conflict"
        assert store.get_event_by_connector_event(str(connector["id"]), eid) == prior


def test_runtime_observations_are_per_tool_and_expire_independently(env):
    store, app, _ = env
    org, user = _org_user(store, org_name="Runtime", role="viewer", sub="runtime")
    oid = str(org["id"])
    machine = _machine(store, oid)
    conn = _connector(store, oid, str(machine["id"]))
    with TestClient(app) as client:
        for index, name in enumerate((
            "codex", "codex-desktop", "claude-desktop", "antigravity", "antigravity-desktop",
        )):
            response = client.post(
                "/api/v1/events/batch",
                json=_batch([_event(
                    f"runtime-{index}", session_id=f"s-{index}", run_id=f"r-{index}",
                    payload={"status": "idle", "client_name": name},
                )]),
                headers={**_auth(), "Idempotency-Key": f"runtime-{index}"},
            )
            assert response.status_code == 200
        token = _session_token(store, str(user["id"]), oid)

        def read_agents():
            return client.get("/api/v1/agents", headers={
                "Cookie": f"{SESSION_COOKIE}={token}",
            }).json()["items"]

        assert client.post("/api/v1/heartbeats", json={}, headers=_auth()).status_code == 200
        assert all(a["runtime_state"] == "unknown"
                   for a in read_agents())
        report = {"runtime_observations": {"codex": "running", "codex-desktop": "stopped"}}
        assert client.post("/api/v1/heartbeats", json=report, headers=_auth()).status_code == 200
        agents = {a["client_name"]: a for a in read_agents()}
        assert agents["codex"]["runtime_state"] == "running"
        report["runtime_observations"].update({
            "antigravity": "stopped", "antigravity-desktop": "running",
        })
        assert client.post("/api/v1/heartbeats", json=report, headers=_auth()).status_code == 200
        agents = {a["client_name"]: a for a in read_agents()}
        assert agents["antigravity"]["runtime_state"] == "stopped"
        assert agents["antigravity-desktop"]["runtime_state"] == "running"
        assert agents["codex-desktop"]["runtime_state"] == "stopped"
        assert agents["claude-desktop"]["runtime_state"] == "unknown"
        assert agents["claude-desktop"]["runtime_observed_at"] is None
        report["runtime_observations"].update({
            "claude-code": "stopped", "claude-desktop": "running",
        })
        assert client.post("/api/v1/heartbeats", json=report, headers=_auth()).status_code == 200
        agents = {a["client_name"]: a for a in read_agents()}
        assert agents["claude-desktop"]["runtime_state"] == "running"
        assert agents["codex"]["runtime_state"] == "running"
        assert {a["connection_state"] for a in agents.values()} == {"online"}
        # 구형 수집기의 빈 하트비트는 도구 관측의 시각을 갱신하지 않는다.
        store.update_runtime_observations(str(conn["id"]), report["runtime_observations"],
                                          "2020-01-01T00:00:00+00:00")
        client.post("/api/v1/heartbeats", json={}, headers=_auth())
        assert all(a["runtime_state"] == "unknown"
                   for a in read_agents())
        for invalid in ({"codex": "online"}, {"other-tool": "running"}, ["codex"]):
            assert client.post("/api/v1/heartbeats", json={"runtime_observations": invalid},
                               headers=_auth()).status_code == 422


def test_agent_cards_include_machine_and_latest_observed_model(env) -> None:
    store, app, _ = env
    org, user = _org_user(store, org_name="Cards", role="viewer", sub="cards")
    oid = str(org["id"])
    machine = _machine(store, oid, "WSL Ubuntu")
    _connector(store, oid, str(machine["id"]))
    with TestClient(app) as client:
        event = _event("card-model", payload={
            "status": "completed", "client_name": "codex",
            "surface": "codex-cli", "response_model": "observed-model",
            "requested_model": "configured-model", "evidence": "observed",
        })
        response = client.post(
            "/api/v1/events/batch", json=_batch([event]),
            headers={**_auth(), "Idempotency-Key": "card-model"},
        )
        assert response.status_code == 200
        client.cookies.set(SESSION_COOKIE, _session_token(store, str(user["id"]), oid))
        cards = client.get("/api/v1/agents").json()["items"]
        card = cards[0]
        assert card["machine_name"] == "WSL Ubuntu"
        assert card["surface"] == "codex-cli"
        assert card["last_observed_model"] == "observed-model"
        assert card["model_observed_at"]
        assert card["response_model"] is None
        assert store.latest_observed_model_for_agent("other-org", card["id"]) is None


def test_heartbeat_updates_seen_only(env) -> None:
    store, app, _ = env
    org, user = _org_user(store, org_name="OrgA", role="viewer", sub="u1")
    machine = _machine(store, str(org["id"]))
    conn = _connector(store, str(org["id"]), str(machine["id"]))

    with TestClient(app) as c:
        r = c.post("/api/v1/heartbeats", json={}, headers=_auth())
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["connection_state"] == "online"
        assert body["machine_id"] == str(machine["id"])

        # connector.last_seen_at 갱신, Run은 생성되지 않는다.
        fresh = store.get_connector(str(conn["id"]))
        assert fresh["last_seen_at"]
        assert store._conn.execute("SELECT COUNT(*) c FROM runs").fetchone()["c"] == 0

        # session credential은 거부 — 커넥터 전용.
        token = _session_token(store, str(user["id"]), str(org["id"]))
        r2 = c.post(
            "/api/v1/heartbeats", json={},
            headers={"Cookie": f"{SESSION_COOKIE}={token}"},
        )
        assert r2.status_code == 403


def test_events_batch_dedupe_conflict_and_cursor(env) -> None:
    store, app, _ = env
    org, _ = _org_user(store, org_name="OrgB", role="viewer", sub="u2")
    machine = _machine(store, str(org["id"]))
    _connector(store, str(org["id"]), str(machine["id"]))

    with TestClient(app) as c:
        headers = {**_auth(), "Idempotency-Key": "batch-1"}
        r = c.post("/api/v1/events/batch", json=_batch([_event("e1")]), headers=headers)
        assert r.status_code == 200, r.text
        res = r.json()["results"][0]
        assert res["status"] == "accepted"
        cursor1 = res["receive_cursor"]
        assert cursor1 and cursor1 > 0

        # 같은 event_id + 같은 payload → duplicate, 커서 재사용.
        headers2 = {**_auth(), "Idempotency-Key": "batch-2"}
        r2 = c.post("/api/v1/events/batch", json=_batch([_event("e1")]), headers=headers2)
        res2 = r2.json()["results"][0]
        assert res2["status"] == "duplicate"
        assert res2["receive_cursor"] == cursor1

        # 같은 event_id + 다른 payload → conflict + 감사 로그.
        headers3 = {**_auth(), "Idempotency-Key": "batch-3"}
        bad = _event("e1", payload={"status": "failed", "client_name": "claude-code"})
        r3 = c.post("/api/v1/events/batch", json=_batch([bad]), headers=headers3)
        res3 = r3.json()["results"][0]
        assert res3["status"] == "conflict"
        audits = store.list_audit_logs(str(org["id"]))
        assert any(a["action"] == "observability.event_conflict" for a in audits)

        # 멱등키 없으면 422.
        r4 = c.post("/api/v1/events/batch", json=_batch([_event("e2")]), headers=_auth())
        assert r4.status_code == 422
        assert r4.json()["error"]["code"] == "idempotency_key_required"


def test_events_batch_partial_accept_and_binding_claim(env) -> None:
    store, app, _ = env
    org, _ = _org_user(store, org_name="OrgC", role="viewer", sub="u3")
    machine = _machine(store, str(org["id"]))
    _connector(store, str(org["id"]), str(machine["id"]))

    with TestClient(app) as c:
        good = _event("ok-1")
        bad = {"type": "run_state_changed"}  # id/occurred_at 누락
        r = c.post(
            "/api/v1/events/batch", json=_batch([good, bad]),
            headers={**_auth(), "Idempotency-Key": "batch-partial"},
        )
        assert r.status_code == 200, r.text
        results = r.json()["results"]
        assert results[0]["status"] == "accepted"
        assert results[1]["status"] == "rejected"

        # 본문의 organization_id 주장이 바인딩과 다르면 403.
        forged = _batch([_event("ok-2")]) | {"organization_id": "other-org"}
        r2 = c.post(
            "/api/v1/events/batch", json=forged,
            headers={**_auth(), "Idempotency-Key": "batch-forged"},
        )
        assert r2.status_code == 403


def test_events_batch_run_projection_end_to_end(env) -> None:
    """events/batch → agent/session/run 생성 + 상태 투영 → GET /runs 조회."""
    store, app, _ = env
    org, user = _org_user(store, org_name="OrgD", role="operator", sub="u4")
    machine = _machine(store, str(org["id"]))
    _connector(store, str(org["id"]), str(machine["id"]))
    token = _session_token(store, str(user["id"]), str(org["id"]))

    with TestClient(app) as c:
        # heartbeat로 connector.last_seen_at을 갱신 — 이후 agent의
        # connection_state는 online으로 계산된다.
        hb = c.post("/api/v1/heartbeats", json={}, headers=_auth())
        assert hb.status_code == 200

        ev1 = _event("p1", source_sequence=1,
                     payload={"status": "running", "client_name": "claude-code",
                              "requested_model": "alias-x", "response_model": None})
        r = c.post("/api/v1/events/batch", json=_batch([ev1]),
                   headers={**_auth(), "Idempotency-Key": "p-1"})
        assert r.json()["results"][0]["status"] == "accepted"

        ev2 = _event("p2", source_sequence=2,
                     payload={"status": "completed", "client_name": "claude-code"})
        c.post("/api/v1/events/batch", json=_batch([ev2]),
               headers={**_auth(), "Idempotency-Key": "p-2"})

        # GET /runs — 세션 사용자가 조회.
        rr = c.get("/api/v1/runs", headers={"Cookie": f"{SESSION_COOKIE}={token}"})
        assert rr.status_code == 200, rr.text
        items = rr.json()["items"]
        assert len(items) == 1
        run = items[0]
        assert run["status"] == "completed"
        assert run["external_run_id"] == "run-ext-1"
        assert run["requested_model"] == "alias-x"
        assert run["response_model"] is None  # null≠0 보존

        # GET /runs/{id} — history에 두 이벤트.
        rd = c.get(f"/api/v1/runs/{run['id']}",
                   headers={"Cookie": f"{SESSION_COOKIE}={token}"})
        assert rd.status_code == 200
        detail = rd.json()
        assert detail["run"]["status"] == "completed"
        assert len(detail["history"]) == 2
        assert detail["agent"]["client_name"] == "claude-code"
        assert detail["agent"]["registration_mode"] == "connector"
        assert detail["agent"]["evidence"] == "observed"

        # GET /agents — connector-mode agent 1건, connection_state online.
        ra = c.get("/api/v1/agents", headers={"Cookie": f"{SESSION_COOKIE}={token}"})
        agents = ra.json()["items"]
        assert len(agents) == 1
        assert agents[0]["connection_state"] == "online"
        assert agents[0]["machine_id"] == str(machine["id"])

        # GET /events — 최신 먼저.
        re_ = c.get("/api/v1/events", headers={"Cookie": f"{SESSION_COOKIE}={token}"})
        evs = re_.json()["items"]
        assert len(evs) == 2
        assert evs[0]["event_id"] == "p2"  # receive_cursor DESC


def test_codex_verified_turn_replay_preserves_observed_fields(env) -> None:
    """실제 Codex 검증 기록의 계량값을 수신 API와 Run 조회에 대조한다."""
    store, app, _ = env
    org, user = _org_user(store, org_name="Codex verification", role="viewer", sub="codex-check")
    machine = store.create_machine(str(org["id"]), "windows-demo", os="windows")
    _connector(store, str(org["id"]), str(machine["id"]))
    token = _session_token(store, str(user["id"]), str(org["id"]))
    source_time = "2026-12-03T03:44:19Z"
    external_run_id = "20261203T034419Z-fd281df6"
    common = {"session_id": external_run_id, "run_id": external_run_id,
              "occurred_at": source_time, "source_epoch": "codex-verification"}
    state = _event("codex-state", source_sequence=1, **common,
                   payload={"client_name": "codex", "status": "completed",
                            "requested_model": "gpt-6.2-sol",
                            "response_model": "gpt-6.2-sol", "evidence": "observed"})
    usage = _event("codex-usage", etype="usage_reported", source_sequence=2,
                   **common, payload={"client_name": "codex", "usage": {
                       "input_tokens": 19205, "output_tokens": 5,
                       "cached_tokens": 15488}})

    with TestClient(app) as client:
        result = client.post("/api/v1/events/batch", json=_batch([state, usage]),
                             headers={**_auth(), "Idempotency-Key": "codex-replay-1"})
        assert result.status_code == 200, result.text
        assert [item["status"] for item in result.json()["results"]] == ["accepted", "accepted"]
        runs = client.get("/api/v1/runs", headers={"Cookie": f"{SESSION_COOKIE}={token}"})
        assert runs.status_code == 200, runs.text
        assert len(runs.json()["items"]) == 1
        run_id = runs.json()["items"][0]["id"]
        detail = client.get(f"/api/v1/runs/{run_id}",
                            headers={"Cookie": f"{SESSION_COOKIE}={token}"})
        assert detail.status_code == 200, detail.text
        body = detail.json()
        assert body["run"]["requested_model"] == body["run"]["response_model"] == "gpt-6.2-sol"
        assert body["run"]["status"] == "completed"
        assert body["agent"]["client_name"] == "codex"
        assert body["agent"]["machine_id"] == str(machine["id"])
        assert len(body["usage"]) == 1
        assert (body["usage"][0]["input_tokens"], body["usage"][0]["output_tokens"],
                body["usage"][0]["cached_tokens"]) == (19205, 5, 15488)
        assert all(event["occurred_at"].startswith("2026-12-03T03:44:19")
                   for event in body["history"])


def test_usage_summary_does_not_double_count_cached_tokens(env) -> None:
    """cached_tokens는 input_tokens의 부분집합 — 총 토큰에 다시 더하지 않는다.

    실측 Claude Desktop 표본(입력 63,256·캐시 40,817·출력 4)은 총 63,260이어야
    하며 이전 구현은 104,077로 중복 계산했다."""
    store, app, _ = env
    org, user = _org_user(store, org_name="Usage total", role="viewer", sub="usage-total")
    machine = store.create_machine(str(org["id"]), "windows-demo", os="windows")
    _connector(store, str(org["id"]), str(machine["id"]))
    token = _session_token(store, str(user["id"]), str(org["id"]))
    now = datetime.now(UTC).replace(microsecond=0).isoformat()
    common = {"session_id": "usage-total", "run_id": "usage-total",
              "occurred_at": now, "source_epoch": "usage-total"}
    state = _event("ut-state", source_sequence=1, **common,
                   payload={"client_name": "claude-desktop", "status": "completed"})
    usage = _event("ut-usage", etype="usage_reported", source_sequence=2, **common,
                   payload={"client_name": "claude-desktop", "usage": {
                       "input_tokens": 63256, "output_tokens": 4, "cached_tokens": 40817}})

    with TestClient(app) as client:
        result = client.post("/api/v1/events/batch", json=_batch([state, usage]),
                             headers={**_auth(), "Idempotency-Key": "usage-total-1"})
        assert result.status_code == 200, result.text
        assert [i["status"] for i in result.json()["results"]] == ["accepted", "accepted"]
        res = client.get("/api/v1/usage/summary?days=7",
                         headers={"Cookie": f"{SESSION_COOKIE}={token}"})
        assert res.status_code == 200, res.text
        body = res.json()

    totals = body["totals"]
    assert (totals["input_tokens"], totals["output_tokens"], totals["cached_tokens"]) == (
        63256, 4, 40817)
    assert totals["total_tokens"] == 63260
    assert [g["total_tokens"] for g in body["by_provider"]] == [63260]
    assert [g["share"] for g in body["by_provider"]] == [1.0]
    assert [g["total_tokens"] for g in body["by_model"]] == [63260]
    chart_total = sum(sum(d["tokens"].values()) + d["other"] for d in body["providers_daily"])
    assert chart_total == 63260


@pytest.mark.parametrize("surface,client_name", [
    ("antigravity", "antigravity-desktop"), ("antigravity-cli", "antigravity"),
])
def test_antigravity_mixed_model_accounting_reaches_usage_api(env, tmp_path, surface, client_name):
    """Synthetic source DB -> scanner -> engine -> real temporary API/DB.

    Changing the session's most recent model must not relabel older usage.
    No production credentials, database, collector state or model calls.
    """
    import sqlite3
    import time

    from connector.gemini_collector import GeminiCollector

    def varint(value):
        result = bytearray()
        while value >= 128:
            result.append((value & 127) | 128)
            value >>= 7
        result.append(value)
        return bytes(result)

    def text(number, value):
        return varint(number * 8 + 2) + varint(len(value)) + value

    def row(model, rid, ti, cached, out):
        usage = b"".join(varint(n * 8) + varint(v) for n, v in (
            (2, ti), (3, out), (5, cached), (9, 2), (10, out - 2),
        )) + text(11, rid.encode())
        return text(1, text(4, usage) + text(19, model.encode()))

    root = tmp_path / ".gemini" / surface / "conversations"
    root.mkdir(parents=True)
    db = root / "mixed.db"
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE gen_metadata(idx INTEGER PRIMARY KEY,data BLOB)")
        con.execute("INSERT INTO gen_metadata VALUES(0,?)", (
            row("gemini-4-hydrogen", "g1", 100, 60, 20),
        ))
    store, app, _ = env
    org, user = _org_user(store, org_name="Antigravity mixed", role="viewer", sub="agy-mixed")
    # 합성 가격표: 캐시 포함 입력을 일반 입력과 캐시로 한 번만 나눠 계산한다.
    store.upsert_price_table({
        model: {"input": 0.01, "output": 0.02, "cache_read": 0.003}
        for model in ("gemini-4-hydrogen", "claude-sonnet-5-5-medium")
    })
    oid = str(org["id"])
    machine = _machine(store, oid)
    _connector(store, oid, str(machine["id"]))
    token = _session_token(store, str(user["id"]), oid)

    with TestClient(app) as client:
        class HTTP:
            def __init__(self):
                self.calls = 0
                self.first = None

            def post_batch(self, events):
                self.calls += 1
                self.first = self.first or events
                response = client.post("/api/v1/events/batch", json=_batch(events), headers={
                    **_auth(), "Idempotency-Key": f"agy-models-{self.calls}",
                })
                assert response.status_code == 200, response.text
                assert response.json()["summary"].get("rejected", 0) == 0
                return response.json()

        http = HTTP()
        collector = GeminiCollector(
            base_url="http://unused.test", token="test", data_dir=root,
            state_path=tmp_path / "collector-state.json", http=http, clock=time.time,
        )
        collector.cycle()
        with sqlite3.connect(db) as con:
            con.execute("INSERT INTO gen_metadata VALUES(1,?)", (
                row("claude-sonnet-5-5-medium", "c1", 10, 30, 7),
            ))
        collector.cycle()
        # Recreate the collector from persisted state; usage must not repeat.
        GeminiCollector(
            base_url="http://unused.test", token="test", data_dir=root,
            state_path=tmp_path / "collector-state.json", http=http, clock=time.time,
        ).cycle()
        # Server dedupe also protects an accepted batch replay.
        http.post_batch(http.first)
        response = client.get("/api/v1/usage/summary?days=1",
                              headers={"Cookie": f"{SESSION_COOKIE}={token}"})
        assert response.status_code == 200, response.text
        result = response.json()
        models = {g["key"]: g for g in result["by_model"]}
        assert models["gemini-4-hydrogen"]["total_tokens"] == 180
        assert models["claude-sonnet-5-5-medium"]["total_tokens"] == 47
        assert result["totals"]["total_tokens"] == 227
        assert result["totals"]["cached_tokens"] == 90
        assert result["totals"]["records"] == 2
        for model, expected_cost in (("gemini-4-hydrogen", 1.58),
                                     ("claude-sonnet-5-5-medium", 0.33)):
            assert float(models[model]["cost_by_currency"]["USD"]) == pytest.approx(expected_cost)
        assert {g["key"] for g in result["by_provider"]} == {client_name}
        # The existing 'provider' dimension is the tool; no T19 provider policy change.
        assert all(g["family"] == "google" for g in result["by_provider"])
        runs = client.get("/api/v1/runs?limit=200", headers={
            "Cookie": f"{SESSION_COOKIE}={token}",
        }).json()["items"]
        assert len(runs) == 1  # Only the actual session Run, no accounting tasks.
        assert runs[0]["response_model"] == "claude-sonnet-5-5-medium"
        saved = store._conn.execute(
            "SELECT response_model FROM usage_records ORDER BY response_model"
        ).fetchall()
        assert [r[0] for r in saved] == ["claude-sonnet-5-5-medium", "gemini-4-hydrogen"]


def test_accounting_baseline_does_not_change_work_counts_or_success(env, tmp_path):
    from connector.collector_common import SessionSnapshot, TurnSnapshot
    from connector.gemini_collector import GeminiCollector

    store, app, _ = env
    org, user = _org_user(store, org_name="Work counts", role="viewer", sub="work-counts")
    oid = str(org["id"])
    machine = _machine(store, oid)
    _connector(store, oid, str(machine["id"]))
    token = _session_token(store, str(user["id"]), oid)
    now = datetime.now(UTC).isoformat()
    groups = [
        TurnSnapshot("g-bucket", status="completed", model="gemini-4-hydrogen",
                     is_accounting=True, tokens_in=160, tokens_out=20, tokens_cached=60),
        TurnSnapshot("c-bucket", status="completed", model="claude-sonnet-5-5",
                     is_accounting=True, tokens_in=40, tokens_out=7, tokens_cached=30),
    ]
    state = SessionSnapshot(
        session_key="mixed", status="working", model="claude-sonnet-5-5",
        client_name="antigravity-desktop", surface="desktop-app", event_at=now,
        turns=groups, tokens_in=200, tokens_out=27, tokens_cached=90,
    )
    with TestClient(app) as client:
        class HTTP:
            n = 0

            def post_batch(self, events):
                self.n += 1
                response = client.post("/api/v1/events/batch", json=_batch(events), headers={
                    **_auth(), "Idempotency-Key": f"count-check-{self.n}",
                })
                assert response.status_code == 200, response.text
                assert response.json()["summary"].get("rejected", 0) == 0
                return response.json()

        http = HTTP()
        http.post_batch([_event(f"real-{i}", session_id=sid, run_id=sid, occurred_at=now,
                               payload={"client_name": "antigravity-desktop", "status": status})
                         for i, (sid, status) in enumerate([
                             ("success", "completed"), ("failure", "failed"), ("mixed", "running"),
                         ])])
        headers = {"Cookie": f"{SESSION_COOKIE}={token}"}

        def check_counts():
            runs = client.get("/api/v1/runs?limit=200", headers=headers).json()["items"]
            assert len(runs) == 3
            assert sum(r["status"] == "completed" for r in runs) == 1
            assert sum(r["status"] == "failed" for r in runs) == 1
            sessions = client.get("/api/v1/sessions", headers=headers).json()["items"]
            assert len(sessions) == 3
            assert all(s["run_count"] == 1 for s in sessions)

        collector = GeminiCollector(base_url="http://unused.test", token="test", data_dir=tmp_path,
                                    state_path=tmp_path / "copy.json", http=http)
        collector._scan_sessions = lambda _: [state]
        collector.seed_accounting_baseline([state])
        check_counts()
        collector.cycle()
        check_counts()
        assert store._conn.execute("SELECT COUNT(*) FROM usage_records").fetchone()[0] == 0
        groups[0].tokens_in += 11
        groups[0].tokens_out += 6
        groups[0].tokens_cached += 2
        collector.cycle()
        check_counts()
        result = client.get("/api/v1/usage/summary?days=1", headers=headers).json()
        assert result["totals"]["records"] == 1
        assert result["totals"]["total_tokens"] == 17
        assert result["by_model"][0]["key"] == "gemini-4-hydrogen"


def test_usage_model_column_migration_preserves_legacy_rows(tmp_path):
    path = tmp_path / "old-schema.db"
    store = Store(path)
    row = store.insert_usage_record(organization_id="old", run_id="run", event_id="event",
                                    input_tokens=123, output_tokens=4, cached_tokens=50)
    # Simulate a real v10 database, not an already-recorded v11 migration.
    with store.tx() as con:
        con.execute("ALTER TABLE usage_records DROP COLUMN response_model")
        con.execute("DELETE FROM schema_migrations WHERE name='usage_response_model'")
    store.close()
    restored = Store(path)
    saved = restored._conn.execute("SELECT * FROM usage_records").fetchone()
    assert saved["id"] == row["id"]
    assert saved["input_tokens"] == 123 and saved["response_model"] is None
    assert sum(m["name"] == "usage_response_model" for m in restored.schema_migrations()) == 1
    restored.close()


def test_codex_live_turn_evidence_reaches_run_view(env) -> None:
    """실제 App Server 턴 증거 파일을 API에 전송해 모델·토큰을 대조한다."""
    evidence_path = os.environ.get("AGENTCENTER_CODEX_EVIDENCE_PATH")
    if not evidence_path:
        pytest.skip("live Codex evidence path is not configured")
    evidence = json.loads(Path(evidence_path).read_text(encoding="utf-8"))
    assert evidence["status"] == "completed"
    assert evidence["requested_model"] == evidence["observed_model"]
    usage = evidence["usage"]["last"]
    assert usage["inputTokens"] + usage["outputTokens"] == usage["totalTokens"]

    store, app, _ = env
    org, user = _org_user(
        store, org_name="Live Codex verification", role="viewer", sub="live-codex"
    )
    machine = store.create_machine(str(org["id"]), "windows-demo", os="windows")
    _connector(store, str(org["id"]), str(machine["id"]))
    token = _session_token(store, str(user["id"]), str(org["id"]))
    source_at = evidence.get("source_at") or evidence["observed_at"]
    common = {"session_id": evidence["thread_id"], "run_id": evidence["turn_id"],
              "occurred_at": source_at, "source_epoch": evidence["thread_id"]}
    state = _event(f"{evidence['turn_id']}-state", source_sequence=1, **common,
                   payload={"client_name": "codex", "status": evidence["status"],
                            "requested_model": evidence["requested_model"],
                            "response_model": evidence["observed_model"],
                            "evidence": "observed"})
    usage_event = _event(f"{evidence['turn_id']}-usage", etype="usage_reported",
                         source_sequence=2, **common,
                         payload={"client_name": "codex", "usage": {
                             "input_tokens": usage["inputTokens"],
                             "output_tokens": usage["outputTokens"],
                             "cached_tokens": usage["cachedInputTokens"]}})
    with TestClient(app) as client:
        accepted = client.post("/api/v1/events/batch", json=_batch([state, usage_event]),
                               headers={**_auth(), "Idempotency-Key": evidence["turn_id"]})
        assert accepted.status_code == 200, accepted.text
        assert [row["status"] for row in accepted.json()["results"]] == ["accepted", "accepted"]
        runs = client.get("/api/v1/runs", headers={"Cookie": f"{SESSION_COOKIE}={token}"})
        assert len(runs.json()["items"]) == 1
        run_id = runs.json()["items"][0]["id"]
        detail = client.get(f"/api/v1/runs/{run_id}",
                            headers={"Cookie": f"{SESSION_COOKIE}={token}"})
        assert detail.status_code == 200, detail.text
        body = detail.json()
        assert body["run"]["status"] == evidence["status"]
        assert body["run"]["requested_model"] == evidence["requested_model"]
        assert body["run"]["response_model"] == evidence["observed_model"]
        assert body["usage"][0]["input_tokens"] == usage["inputTokens"]
        assert body["usage"][0]["output_tokens"] == usage["outputTokens"]
        assert body["usage"][0]["cached_tokens"] == usage["cachedInputTokens"]
        assert body["history"][0]["occurred_at"].startswith(source_at[:19])
        assert all(event["received_at"] for event in body["history"])
        assert all(event["received_at"] != event["occurred_at"]
                   for event in body["history"])


def test_sessions_list_viewer_scoped(env) -> None:
    """GET /api/v1/sessions — 조직 스코프 목록, agents 조인, run_count,
    status/client_name 필터, 커서 검증."""
    store, app, _ = env
    org, user = _org_user(store, org_name="OrgSess", role="viewer", sub="u-sess")
    org_b, _ = _org_user(store, org_name="OrgSessB", role="viewer", sub="u-sess-b")
    machine = _machine(store, str(org["id"]))
    agent = store.create_agent(
        str(org["id"]), machine_id=str(machine["id"]),
        client_name="claude-code", display_name="Claude",
    )
    sess = store.create_agent_session(
        str(org["id"]), agent_id=str(agent["id"]),
        external_session_id="sess-ext-1", project_id="proj-1",
    )
    store.create_run(
        str(org["id"]), session_id=str(sess["id"]),
        external_run_id="run-1", status="running",
    )
    store.create_run(
        str(org["id"]), session_id=str(sess["id"]),
        external_run_id="run-2", status="completed",
    )
    # 다른 조직 세션 — 목록에 섞이지 않아야 한다.
    machine_b = _machine(store, str(org_b["id"]))
    agent_b = store.create_agent(str(org_b["id"]), machine_id=str(machine_b["id"]))
    store.create_agent_session(
        str(org_b["id"]), agent_id=str(agent_b["id"]),
        external_session_id="sess-ext-b",
    )
    token = _session_token(store, str(user["id"]), str(org["id"]))

    with TestClient(app) as c:
        headers = {"Cookie": f"{SESSION_COOKIE}={token}"}
        r = c.get("/api/v1/sessions", headers=headers)
        assert r.status_code == 200, r.text
        items = r.json()["items"]
        assert len(items) == 1
        item = items[0]
        assert item["external_session_id"] == "sess-ext-1"
        assert item["client_name"] == "claude-code"
        assert item["display_name"] == "Claude"
        assert item["project_id"] == "proj-1"
        assert item["status"] == "active"
        assert item["run_count"] == 2

        # status=ended → 빈 목록(세션은 아직 활성).
        r2 = c.get("/api/v1/sessions?status=ended", headers=headers)
        assert r2.json()["items"] == []
        # 잘못된 status → 422.
        r3 = c.get("/api/v1/sessions?status=bogus", headers=headers)
        assert r3.status_code == 422
        # client_name 필터.
        r4 = c.get("/api/v1/sessions?client_name=nope", headers=headers)
        assert r4.json()["items"] == []
        # 커서 형식 오류 → 422.
        r5 = c.get("/api/v1/sessions?cursor=!!!", headers=headers)
        assert r5.status_code == 422


# ---------------- US3/US4: 조회 스코프 + 수동 등록 ----------------


def test_cross_org_isolation(env) -> None:
    """타 조직 run/agent/events는 404 또는 빈 목록 — 존재 비공개."""
    store, app, _ = env
    org_a, user_a = _org_user(store, org_name="OrgA2", role="viewer", sub="a1")
    org_b, user_b = _org_user(store, org_name="OrgB2", role="viewer", sub="b1")
    m_a = _machine(store, str(org_a["id"]))
    _connector(store, str(org_a["id"]), str(m_a["id"]))
    _machine(store, str(org_b["id"]))
    tok_a = _session_token(store, str(user_a["id"]), str(org_a["id"]))
    tok_b = _session_token(store, str(user_b["id"]), str(org_b["id"]))

    with TestClient(app) as c:
        c.post("/api/v1/events/batch", json=_batch([_event("x1")]),
               headers={**_auth(), "Idempotency-Key": "x-1"})
        runs_a = c.get("/api/v1/runs", headers={"Cookie": f"{SESSION_COOKIE}={tok_a}"})
        assert len(runs_a.json()["items"]) == 1
        run_id = runs_a.json()["items"][0]["id"]

        # 조직 B 사용자는 조직 A의 run 상세를 볼 수 없다(404).
        rd = c.get(f"/api/v1/runs/{run_id}",
                   headers={"Cookie": f"{SESSION_COOKIE}={tok_b}"})
        assert rd.status_code == 404
        # 목록도 비어 있다.
        rb = c.get("/api/v1/runs", headers={"Cookie": f"{SESSION_COOKIE}={tok_b}"})
        assert rb.json()["items"] == []
        eb = c.get("/api/v1/events", headers={"Cookie": f"{SESSION_COOKIE}={tok_b}"})
        assert eb.json()["items"] == []


def test_manual_agents_lifecycle(env) -> None:
    """US4 — POST 201 서버 provenance 강제 + PATCH CAS + Run 미생성."""
    store, app, _ = env
    org, user = _org_user(store, org_name="OrgM", role="operator", sub="m1")
    machine = _machine(store, str(org["id"]))
    tok = _session_token(store, str(user["id"]), str(org["id"]))
    headers = {"Cookie": f"{SESSION_COOKIE}={tok}"}

    with TestClient(app) as c:
        # provenance 필드 주입 시도 → 422.
        bad = {"machine_id": str(machine["id"]), "client_name": "claude",
               "evidence": "observed"}
        r = c.post("/api/v1/manual-agents", json=bad,
                   headers={**headers, "Idempotency-Key": "man-bad"})
        assert r.status_code == 422

        body = {
            "machine_id": str(machine["id"]),
            "client_name": "claude",
            "client_version": "1.0.0",
            "provider_family": "anthropic",
            "surface": "cli",
            "model_label": "claude-x",
            "reported_work_status": "idle",
        }
        r = c.post("/api/v1/manual-agents", json=body,
                   headers={**headers, "Idempotency-Key": "man-1"})
        assert r.status_code == 201, r.text
        agent = r.json()
        assert agent["registration_mode"] == "manual"
        assert agent["evidence"] == "manual"
        assert agent["response_model"] is None
        assert agent["confirmed_by"]
        assert agent["connection_state"] == "unregistered"
        agent_id = agent["id"]

        # 멱등 재생.
        r2 = c.post("/api/v1/manual-agents", json=body,
                    headers={**headers, "Idempotency-Key": "man-1"})
        assert r2.json()["id"] == agent_id

        # PATCH — 잘못된 version → 409.
        p = c.patch(f"/api/v1/manual-agents/{agent_id}",
                    json={"expected_version": 99, "model_label": "y"},
                    headers={**headers, "Idempotency-Key": "man-p1"})
        assert p.status_code == 409

        # PATCH — 정상 CAS.
        p2 = c.patch(f"/api/v1/manual-agents/{agent_id}",
                     json={"expected_version": agent["version"],
                           "model_label": "claude-y",
                           "reported_work_status": "running"},
                     headers={**headers, "Idempotency-Key": "man-p2"})
        assert p2.status_code == 200, p2.text
        assert p2.json()["model_label"] == "claude-y"
        assert p2.json()["version"] == agent["version"] + 1
        assert p2.json()["evidence"] == "manual"  # 서버 소유 필드 불변

        # 수동 등록은 Run·이벤트를 만들지 않는다.
        assert store._conn.execute("SELECT COUNT(*) c FROM runs").fetchone()["c"] == 0
        assert store._conn.execute("SELECT COUNT(*) c FROM events").fetchone()["c"] == 0

        # viewer는 등록 불가.
        org2, viewer = _org_user(store, org_name="OrgV", role="viewer", sub="v1")
        m2 = _machine(store, str(org2["id"]))
        tok_v = _session_token(store, str(viewer["id"]), str(org2["id"]))
        rv = c.post("/api/v1/manual-agents",
                    json={"machine_id": str(m2["id"]), "client_name": "x"},
                    headers={"Cookie": f"{SESSION_COOKIE}={tok_v}",
                             "Idempotency-Key": "man-v"})
        assert rv.status_code == 403


# ---------------- US5: SSE ----------------


def test_events_stream_resume_and_expiry(env) -> None:
    """UT-029 — Last-Event-ID 이후만 스트리밍, 만료 커서는 410."""
    store, app, _ = env
    org, user = _org_user(store, org_name="OrgS", role="viewer", sub="s1")
    machine = _machine(store, str(org["id"]))
    _connector(store, str(org["id"]), str(machine["id"]))
    tok = _session_token(store, str(user["id"]), str(org["id"]))
    headers = {"Cookie": f"{SESSION_COOKIE}={tok}"}

    with TestClient(app) as c:
        c.post("/api/v1/events/batch", json=_batch([_event("s1", source_sequence=1)]),
               headers={**_auth(), "Idempotency-Key": "s-1"})
        c.post("/api/v1/events/batch", json=_batch([_event("s2", source_sequence=2)]),
               headers={**_auth(), "Idempotency-Key": "s-2"})
        min_cursor = store.min_receive_cursor(str(org["id"]))
        max_cursor = store.max_receive_cursor(str(org["id"]))
        assert min_cursor is not None and max_cursor is not None

        # Last-Event-ID=min → 두 번째 이벤트만 스트림.
        with c.stream(
            "GET", "/api/v1/events/stream",
            headers={**headers, "Last-Event-ID": str(min_cursor)},
        ) as r:
            assert r.status_code == 200
            assert "text/event-stream" in r.headers["content-type"]
            # 첫 데이터 이벤트를 읽고 연결 종료 — TestClient stream은
            # generator가 계속 돌므로 첫 프레임만 검증한다.
            body = b""
            for chunk in r.iter_bytes():
                body += chunk
                if b"\n\n" in body:
                    break
            text = body.decode()
            assert "id: " in text
            assert '"event_id": "s2"' in text or '"event_id":"s2"' in text

        # 만료 커서(min-1) → 410 cursor_expired.
        r_exp = c.get("/api/v1/events/stream",
                      headers={**headers, "Last-Event-ID": str(min_cursor - 1)})
        assert r_exp.status_code == 410
        assert r_exp.json()["error"]["code"] == "cursor_expired"


def test_manual_and_connector_agents_coexist(env) -> None:
    """T039 — 같은 머신·클라이언트에 manual+connector agent가 공존하고
    connector 실측이 생겨도 manual 확인 기록이 보존된다."""
    store, app, _ = env
    org, user = _org_user(store, org_name="OrgCo", role="operator", sub="co1")
    machine = _machine(store, str(org["id"]))
    _connector(store, str(org["id"]), str(machine["id"]))
    tok = _session_token(store, str(user["id"]), str(org["id"]))
    headers = {"Cookie": f"{SESSION_COOKIE}={tok}"}

    with TestClient(app) as c:
        # manual 등록 (client_name 동일).
        r = c.post("/api/v1/manual-agents",
                   json={"machine_id": str(machine["id"]),
                         "client_name": "claude-code",
                         "reported_work_status": "idle"},
                   headers={**headers, "Idempotency-Key": "co-man"})
        assert r.status_code == 201
        manual_id = r.json()["id"]

        # connector 실측 이벤트 — 같은 client_name.
        ev = _event("co-1", payload={"status": "running",
                                     "client_name": "claude-code"})
        c.post("/api/v1/events/batch", json=_batch([ev]),
               headers={**_auth(), "Idempotency-Key": "co-ev"})

        ra = c.get("/api/v1/agents", headers=headers)
        agents = ra.json()["items"]
        modes = {a["registration_mode"] for a in agents}
        assert modes == {"manual", "connector"}
        manual = next(a for a in agents if a["id"] == manual_id)
        # manual 확인 기록 보존 — evidence/confirmed_at 그대로.
        assert manual["evidence"] == "manual"
        assert manual["confirmed_by"]


@pytest.mark.parametrize(("client_name", "surface"), [
    ("claude-unknown", "unknown"), ("claude-conflict", "conflict"),
])
def test_claude_uncertain_origin_survives_db_and_api(env, client_name, surface):
    store, app, _ = env
    org, user = _org_user(store, org_name="Origin", role="viewer", sub="origin")
    oid = str(org["id"])
    machine = _machine(store, oid)
    _connector(store, oid, str(machine["id"]))
    legacy = store.create_agent(oid, machine_id=str(machine["id"]),
                                client_name="claude-code", surface="claude-code",
                                provider_family="anthropic", registration_mode="connector")
    before = dict(legacy)
    token = _session_token(store, str(user["id"]), oid)
    with TestClient(app) as c:
        ev = _event("origin", payload={
            "status": "running", "client_name": client_name, "surface": surface,
            "evidence": "claude-origin-conflict" if surface == "conflict" else "claude-local",
        })
        r = c.post("/api/v1/events/batch", json=_batch([ev]),
                   headers={**_auth(), "Idempotency-Key": "origin"})
        assert r.status_code == 200 and r.json()["summary"]["accepted"] == 1
        c.cookies.set("agentcenter_session", token)
        r = c.get("/api/v1/agents")
        assert r.status_code == 200
        item = next(a for a in r.json()["items"] if a["client_name"] == client_name)
        assert item["surface"] == surface
        assert item["runtime_state"] == "unknown"  # 출처 conflict를 실행 상태로 쓰지 않는다.
        assert store.get_agent(str(legacy["id"])) == before


def test_existing_connector_agent_surface_tracks_explicit_source(env) -> None:
    """기존 CLI agent도 새 원본 출처를 관측하면 surface를 갱신한다."""
    store, app, _ = env
    org, _ = _org_user(store, org_name="OrgSurface", role="viewer", sub="surf1")
    machine = _machine(store, str(org["id"]))
    _connector(store, str(org["id"]), str(machine["id"]))

    with TestClient(app) as c:
        for seq, surface in enumerate(("claude-code", "claude-cli", "claude-code"), start=1):
            ev = _event(
                f"surface-{seq}",
                payload={"status": "running", "client_name": "claude-code", "surface": surface},
            )
            response = c.post(
                "/api/v1/events/batch",
                json=_batch([ev]),
                headers={**_auth(), "Idempotency-Key": f"surface-{seq}"},
            )
            assert response.status_code == 200
        agent = store.get_connector_agent(str(org["id"]), str(machine["id"]), "claude-code")
        assert agent is not None
        assert agent["surface"] == "claude-cli"


def test_audit_masking_canary(env) -> None:
    """T051 — 이벤트 payload의 비밀성 키가 audit_logs·에러 응답에 새지 않는다.

    events.payload는 정규화된 관제 데이터로 원문 보존이 계약이다 —
    마스킹 대상은 감사 로그 details와 에러 응답이다(17 §8, UT-030)."""
    store, app, _ = env
    org, _ = _org_user(store, org_name="OrgMask", role="viewer", sub="mk1")
    machine = _machine(store, str(org["id"]))
    _connector(store, str(org["id"]), str(machine["id"]))
    canary = "sk-canary-9f8e7d6c5b"

    with TestClient(app) as c:
        ev = _event("mask-1", payload={
            "status": "running", "client_name": "claude-code",
            "api_key": canary, "headers": {"authorization": f"Bearer {canary}"},
        })
        r = c.post("/api/v1/events/batch", json=_batch([ev]),
                   headers={**_auth(), "Idempotency-Key": "mask-1"})
        assert r.status_code == 200
        # 충돌 감사도 발생시킨다.
        bad = _event("mask-1", payload={"status": "failed",
                                        "client_name": "claude-code",
                                        "api_key": canary})
        c.post("/api/v1/events/batch", json=_batch([bad]),
               headers={**_auth(), "Idempotency-Key": "mask-2"})

        # audit_logs의 redacted_details에 카나리아가 없어야 한다.
        for row in store.list_audit_logs(str(org["id"]), limit=200):
            details = row.get("redacted_details") or ""
            assert canary not in str(details), row["action"]


# ---------------- adversarial-review 수정 검증 ----------------


def test_agents_connection_state_filter_no_loss(env) -> None:
    """connection_state 필터 + 페이지네이션 — 필터 계산값 때문에 잘린
    매칭 행이 커서 뒤에 숨어 영구 누락되지 않는다."""
    store, app, _ = env
    org, user = _org_user(store, org_name="OrgF", role="viewer", sub="f1")
    tok = _session_token(store, str(user["id"]), str(org["id"]))
    headers = {"Cookie": f"{SESSION_COOKIE}={tok}"}
    m1 = _machine(store, str(org["id"]), "box1")
    m2 = _machine(store, str(org["id"]), "box2")
    _connector(store, str(org["id"]), str(m2["id"]))  # heartbeat 없음 → offline

    # 순서 제어: M1(manual) < X(connector/offline) < M2 < M3 — 필터
    # 매칭이 페이지 경계에 걸리는 배치.
    a_m1 = store.create_agent(str(org["id"]), machine_id=str(m1["id"]),
                              client_name="m1", registration_mode="manual")
    a_x = store.create_agent(str(org["id"]), machine_id=str(m2["id"]),
                             client_name="x", registration_mode="connector")
    a_m2 = store.create_agent(str(org["id"]), machine_id=str(m1["id"]),
                              client_name="m2", registration_mode="manual")
    a_m3 = store.create_agent(str(org["id"]), machine_id=str(m1["id"]),
                              client_name="m3", registration_mode="manual")
    # HTTP 요청 스레드는 별도 sqlite 연결을 쓰므로 커밋되는 tx로 갱신한다.
    with store.tx() as c:
        for i, aid in enumerate(
            [a_m1["id"], a_x["id"], a_m2["id"], a_m3["id"]]
        ):
            c.execute(
                "UPDATE agents SET created_at=? WHERE id=?",
                (f"2026-01-0{i + 1}T00:00:00+00:00", aid),
            )

    with TestClient(app) as c:
        seen: list[str] = []
        cursor: str | None = None
        for _ in range(10):
            url = "/api/v1/agents?connection_state=unregistered&limit=2"
            if cursor:
                url += f"&cursor={cursor}"
            r = c.get(url, headers=headers)
            assert r.status_code == 200, r.text
            body = r.json()
            seen.extend(a["client_name"] for a in body["items"])
            cursor = body.get("next_cursor")
            if not cursor:
                break
        # manual 3개 전부 회수 — M3이 페이지 경계에서 유실되면 안 된다.
        assert sorted(seen) == ["m1", "m2", "m3"]


def test_patch_manual_agent_null_not_null_field(env) -> None:
    """NOT NULL patchable 필드에 null → 422 (IntegrityError 500 방지)."""
    store, app, _ = env
    org, user = _org_user(store, org_name="OrgN", role="operator", sub="n1")
    machine = _machine(store, str(org["id"]))
    tok = _session_token(store, str(user["id"]), str(org["id"]))
    headers = {"Cookie": f"{SESSION_COOKIE}={tok}"}

    with TestClient(app) as c:
        r = c.post("/api/v1/manual-agents",
                   json={"machine_id": str(machine["id"]), "client_name": "claude"},
                   headers={**headers, "Idempotency-Key": "nn-1"})
        assert r.status_code == 201
        agent = r.json()

        p = c.patch(f"/api/v1/manual-agents/{agent['id']}",
                    json={"expected_version": agent["version"],
                          "client_name": None},
                    headers={**headers, "Idempotency-Key": "nn-2"})
        assert p.status_code == 422
        assert p.json()["error"]["code"] == "validation_failed"

        # nullable 필드(model_label)는 null 허용 — 명시 NULL로 지운다.
        p2 = c.patch(f"/api/v1/manual-agents/{agent['id']}",
                     json={"expected_version": agent["version"],
                           "model_label": "x", "reported_work_status": "idle"},
                     headers={**headers, "Idempotency-Key": "nn-3"})
        assert p2.status_code == 200
        ver = p2.json()["version"]
        p3 = c.patch(f"/api/v1/manual-agents/{agent['id']}",
                     json={"expected_version": ver, "model_label": None},
                     headers={**headers, "Idempotency-Key": "nn-4"})
        assert p3.status_code == 200
        assert p3.json()["model_label"] is None


def test_project_id_binding_and_runs_filter(env) -> None:
    """이벤트의 project_id가 조직 내 실제 프로젝트면 session에 바인딩되고
    GET /runs?project_id= 필터가 동작한다."""
    store, app, _ = env
    org, user = _org_user(store, org_name="OrgP", role="viewer", sub="p1")
    machine = _machine(store, str(org["id"]))
    _connector(store, str(org["id"]), str(machine["id"]))
    tok = _session_token(store, str(user["id"]), str(org["id"]))
    headers = {"Cookie": f"{SESSION_COOKIE}={tok}"}
    proj = store.create_project(str(org["id"]), "Proj-A")
    other_org, _ = _org_user(store, org_name="OrgP2", role="viewer", sub="p2")
    foreign = store.create_project(str(other_org["id"]), "Foreign")

    with TestClient(app) as c:
        ev = _event("pj-1", project_id=str(proj["id"]),
                    payload={"status": "running", "client_name": "claude-code"})
        r = c.post("/api/v1/events/batch", json=_batch([ev]),
                   headers={**_auth(), "Idempotency-Key": "pj-b1"})
        assert r.json()["results"][0]["status"] == "accepted"

        # 조직 외 프로젝트 주장은 바인딩하지 않는다.
        ev2 = _event("pj-2", session_id="sess-ext-2", run_id="run-ext-2",
                     project_id=str(foreign["id"]),
                     payload={"status": "running", "client_name": "claude-code"})
        c.post("/api/v1/events/batch", json=_batch([ev2]),
               headers={**_auth(), "Idempotency-Key": "pj-b2"})

        rr = c.get(f"/api/v1/runs?project_id={proj['id']}", headers=headers)
        assert rr.status_code == 200
        items = rr.json()["items"]
        assert len(items) == 1
        assert items[0]["external_run_id"] == "run-ext-1"
        assert items[0]["project_id"] == str(proj["id"])

        # foreign 프로젝트로는 아무것도 안 나온다.
        rr2 = c.get(f"/api/v1/runs?project_id={foreign['id']}", headers=headers)
        assert rr2.json()["items"] == []

        # 세션 행에도 project_id가 기록됐는지 직접 확인.
        sess = store._conn.execute(
            "SELECT project_id FROM agent_sessions WHERE external_session_id='sess-ext-1'"
        ).fetchone()
        assert sess["project_id"] == str(proj["id"])
        sess2 = store._conn.execute(
            "SELECT project_id FROM agent_sessions WHERE external_session_id='sess-ext-2'"
        ).fetchone()
        assert sess2["project_id"] == ""


def test_ingest_rate_limit_per_connector(env) -> None:
    """observability_batch_per_minute — 커넥터당 분당 요청 상한, 초과 시 429."""
    settings = Settings(
        mode="debug",
        db_path=env[0]._path,
        artifact_root=env[2].artifact_root,
        observability_batch_per_minute=2,
    )
    store = env[0]
    app = create_app(settings=settings, store=store)
    org, _ = _org_user(store, org_name="OrgR", role="viewer", sub="r1")
    machine = _machine(store, str(org["id"]))
    _connector(store, str(org["id"]), str(machine["id"]))

    with TestClient(app) as c:
        codes = [
            c.post("/api/v1/heartbeats", json={}, headers=_auth()).status_code
            for _ in range(3)
        ]
        assert codes == [200, 200, 429]
        # 다른 엔드포인트도 같은 카운터를 공유한다.
        r = c.post("/api/v1/events/batch", json=_batch([_event("rl-1")]),
                   headers={**_auth(), "Idempotency-Key": "rl-b1"})
        assert r.status_code == 429


def test_events_batch_validation_caps(env) -> None:
    """type CR/LF·occurred_at 비ISO·식별자 초과 → 해당 항목만 rejected."""
    store, app, _ = env
    org, _ = _org_user(store, org_name="OrgV2", role="viewer", sub="v2")
    machine = _machine(store, str(org["id"]))
    _connector(store, str(org["id"]), str(machine["id"]))

    with TestClient(app) as c:
        events = [
            _event("ok-1"),
            _event("bad-type", type="run_state_changed\ninject: x"),
            _event("bad-time", occurred_at="yesterday"),
            _event("bad-long", session_id="s" * 300),
        ]
        r = c.post("/api/v1/events/batch", json=_batch(events),
                   headers={**_auth(), "Idempotency-Key": "cap-1"})
        assert r.status_code == 200
        results = r.json()["results"]
        assert results[0]["status"] == "accepted"
        assert all(x["status"] == "rejected" for x in results[1:])


def test_sse_event_type_frame_injection_blocked(env) -> None:
    """직접 삽입된 악성 type도 SSE emit 측에서 프레임 분할이 안 된다."""
    store, app, _ = env
    org, user = _org_user(store, org_name="OrgI", role="viewer", sub="i1")
    tok = _session_token(store, str(user["id"]), str(org["id"]))
    headers = {"Cookie": f"{SESSION_COOKIE}={tok}"}

    # 정상 이벤트(커서 c0) → 악성 type 이벤트(c1) 순으로 삽입.
    c0 = store.next_domain_counter(store._EVENTS_CURSOR_COUNTER)
    c1 = store.next_domain_counter(store._EVENTS_CURSOR_COUNTER)
    store.insert_event(
        organization_id=str(org["id"]), connector_id="c-x", event_id="old",
        type="session_started", occurred_at="2026-01-01T00:00:00+00:00",
        received_at="2026-01-01T00:00:00+00:00", payload="{}",
        payload_hash="h", receive_cursor=c0,
    )
    store.insert_event(
        organization_id=str(org["id"]), connector_id="c-x", event_id="evil",
        type="a\nb: injected", occurred_at="2026-01-01T00:00:01+00:00",
        received_at="2026-01-01T00:00:01+00:00", payload="{}",
        payload_hash="h", receive_cursor=c1,
    )

    with TestClient(app) as c:
        with c.stream(
            "GET", "/api/v1/events/stream",
            headers={**headers, "Last-Event-ID": str(c0)},
        ) as r:
            assert r.status_code == 200
            body = b""
            for chunk in r.iter_bytes():
                body += chunk
                if b"\n\n" in body:
                    break
            text = body.decode()
            first = text.split("\n\n")[0]
            event_lines = [ln for ln in first.split("\n") if ln.startswith("event:")]
            # 악성 \n이 살아있었다면 event: 라인이 2개 이상 생긴다.
            assert len(event_lines) == 1
            assert event_lines[0] == "event: ab: injected"
            assert "\ninjected:" not in text


def test_idempotency_release_on_validation_error(env) -> None:
    """claim 이후 검증 오류는 pending 행을 해제 — 동일 키로 수정 본문
    재시도가 409 in_progress가 아니라 정상 처리된다."""
    store, app, _ = env
    org, _ = _org_user(store, org_name="OrgI2", role="viewer", sub="i2")
    machine = _machine(store, str(org["id"]))
    _connector(store, str(org["id"]), str(machine["id"]))

    with TestClient(app) as c:
        # 봉투 오류(events가 list가 아님) → 422 + claim 해제.
        r1 = c.post("/api/v1/events/batch", json={"events": "not-a-list"},
                    headers={**_auth(), "Idempotency-Key": "rel-1"})
        assert r1.status_code == 422
        # 동일 키 + 유효 본문 → 409가 아니라 200.
        r2 = c.post("/api/v1/events/batch", json=_batch([_event("rel-ok")]),
                    headers={**_auth(), "Idempotency-Key": "rel-1"})
        assert r2.status_code == 200, r2.text
        assert r2.json()["results"][0]["status"] == "accepted"


def test_heartbeat_hostname_syncs_machine_name(env) -> None:
    """커넥터가 hostname을 실어 보내면 머신 이름이 갱신된다 — 등록 시점의
    탐지 실패(unknown)로 저장된 이름이 하트비트로 자연 복구되는 경로."""
    store, app, _ = env
    org, _ = _org_user(store, org_name="OrgHost", role="viewer", sub="uhost")
    machine = _machine(store, str(org["id"]), name="unknown")
    _connector(store, str(org["id"]), str(machine["id"]))

    with TestClient(app) as c:
        r = c.post("/api/v1/heartbeats", json={"hostname": "Mac-Studio"}, headers=_auth())
        assert r.status_code == 200, r.text
        assert store.get_machine(str(machine["id"]))["name"] == "Mac-Studio"

        # 같은 값 재전송 — 멱등, 오류 없음.
        r2 = c.post("/api/v1/heartbeats", json={"hostname": "Mac-Studio"}, headers=_auth())
        assert r2.status_code == 200

        # 빈/공백/초과 길이 hostname은 무시 — 이름이 유지된다.
        for bad in ("", "   ", "a" * 200):
            rb = c.post("/api/v1/heartbeats", json={"hostname": bad}, headers=_auth())
            assert rb.status_code == 200, rb.text
        assert store.get_machine(str(machine["id"]))["name"] == "Mac-Studio"

        # 제어문자는 등록 계약과 같이 제거된 뒤 유효하면 반영된다.
        rc = c.post("/api/v1/heartbeats", json={"hostname": "bad\x00name"}, headers=_auth())
        assert rc.status_code == 200
        assert store.get_machine(str(machine["id"]))["name"] == "badname"
        c.post("/api/v1/heartbeats", json={"hostname": "Mac-Studio"}, headers=_auth())

        # hostname 미포함(구형 커넥터)도 계속 동작한다.
        r3 = c.post("/api/v1/heartbeats", json={}, headers=_auth())
        assert r3.status_code == 200
        assert store.get_machine(str(machine["id"]))["name"] == "Mac-Studio"


def test_machine_delete_revokes_connectors(env) -> None:
    store, app, _ = env
    org, user = _org_user(store, org_name="OrgDel", role="operator", sub="udel")
    machine = _machine(store, str(org["id"]))
    conn = _connector(store, str(org["id"]), str(machine["id"]))
    token = _session_token(store, str(user["id"]), str(org["id"]))

    with TestClient(app) as c:
        auth = {"Cookie": f"{SESSION_COOKIE}={token}"}
        r = c.delete(f"/api/v1/machines/{machine['id']}", headers=auth)
        assert r.status_code == 200, r.text
        assert store.get_machine(str(machine["id"])) is None
        # 자격증명은 폐기 — 이후 heartbeat는 거부돼야 한다.
        fresh = store.get_connector(str(conn["id"]))
        assert fresh is None or fresh.get("revoked_at")
        rb = c.post("/api/v1/heartbeats", json={}, headers=_auth())
        assert rb.status_code in (401, 403)
        # 재삭제는 404 — 멱등 자연 종결.
        r2 = c.delete(f"/api/v1/machines/{machine['id']}", headers=auth)
        assert r2.status_code == 404


def test_machine_delete_consumes_pending_enrollments(env) -> None:
    """삭제 전 발급된 미소비 등록 토큰은 무효화된다 — 삭제된 머신에 새
    자격증명이 발급되는 경로 차단."""
    store, app, _ = env
    org, user = _org_user(store, org_name="OrgDelEnroll", role="operator", sub="udel2")
    machine = _machine(store, str(org["id"]))
    _connector(store, str(org["id"]), str(machine["id"]))
    token_hash = hash_token("enroll-token-x")
    store.create_connector_enrollment(
        str(org["id"]), str(machine["id"]), token_hash, created_by="op"
    )
    token = _session_token(store, str(user["id"]), str(org["id"]))

    with TestClient(app) as c:
        auth = {"Cookie": f"{SESSION_COOKIE}={token}"}
        r = c.delete(f"/api/v1/machines/{machine['id']}", headers=auth)
        assert r.status_code == 200, r.text
        assert store.consume_connector_enrollment(token_hash) is None


_CASCADE_TABLES = (
    "client_installations",
    "personal_install_consents",
    "inventory_snapshots",
    "skill_actions",
    "skill_sources",
    "skills",
    "skill_inspection_decisions",
    "local_skill_korean_content",
    "skill_ops",
    "usage_provider_snapshots",
)


def _machine_row_count(store: Store, table: str, machine_id: str) -> int:
    if table not in _CASCADE_TABLES:
        raise AssertionError(f"unexpected cascade table: {table}")
    row = store._conn.execute(
        f"SELECT COUNT(*) AS n FROM {table} WHERE machine_id=?",  # noqa: S608 — 고정 테스트 테이블 allowlist
        (machine_id,),
    ).fetchone()
    return int(row["n"] if row else 0)


_CONNECTOR_CASCADE_SQL = {
    "usage_accounts": "SELECT COUNT(*) AS n FROM usage_accounts WHERE connector_id=?",
    "usage_billing_screens": "SELECT COUNT(*) AS n FROM usage_billing_screens WHERE connector_id=?",
    "usage_devstats": "SELECT COUNT(*) AS n FROM usage_devstats WHERE connector_id=?",
    "usage_alert_memory": "SELECT COUNT(*) AS n FROM usage_alert_memory WHERE connector_id=?",
    "usage_quota_samples": "SELECT COUNT(*) AS n FROM usage_quota_samples WHERE connector_id=?",
    "usage_provider_snapshots": (
        "SELECT COUNT(*) AS n FROM usage_provider_snapshots WHERE connector_id=?"
    ),
}


def _connector_row_count(store: Store, table: str, connector_id: str) -> int:
    sql = _CONNECTOR_CASCADE_SQL.get(table)
    if sql is None:
        raise AssertionError(f"unexpected connector cascade table: {table}")
    row = store._conn.execute(sql, (connector_id,)).fetchone()
    return int(row["n"] if row else 0)


def _seed_machine_dependent_rows(
    store: Store,
    organization_id: str,
    machine_id: str,
    connector_id: str,
    user_id: str,
    prefix: str,
) -> dict[str, str]:
    """머신 삭제 cascade 대상·보존 대상을 한 벌 심는다."""
    installation = store.create_client_installation(
        organization_id,
        machine_id=machine_id,
        client_name=f"{prefix}-client",
    )
    store.create_personal_install_consent(
        organization_id=organization_id,
        user_id=user_id,
        machine_id=machine_id,
        skill_source_id="claude",
        planned_folder_name=prefix,
        asset_version_id=f"{prefix}-asset-version",
        package_sha256=f"{prefix}-package",
        scan_report_id=f"{prefix}-scan",
        risk="low",
        completeness="complete",
        license_state="declared",
        acknowledged_at="2026-01-01T00:00:00+00:00",
        expires_at="2099-01-01T00:00:00+00:00",
    )
    snapshot = store.create_inventory_snapshot(
        organization_id=organization_id,
        machine_id=machine_id,
        client_id=str(installation["id"]),
        configuration_hash=f"{prefix}-cfg",
        entries=[],
    )
    installed = store.create_installed_assets(
        str(snapshot["id"]), [{"native_id": f"{prefix}-installed"}]
    )[0]
    store.replace_source_skills(
        organization_id,
        machine_id=machine_id,
        connector_id=connector_id,
        source_id="claude",
        path=f"/skills/{prefix}",
        reachable=True,
        skills_rows=[{"name": f"{prefix}-skill", "enabled": True}],
        synced_at="2026-01-01T00:00:00+00:00",
    )
    store.create_skill_inspection_decision(
        organization_id,
        machine_id=machine_id,
        source_id="claude",
        name=f"{prefix}-skill",
        package_sha256=f"{prefix}-package",
        rule_set_version="rules-v1",
        decision="keep",
        decided_by=user_id,
    )
    korean, read_op = store.create_local_korean_request(
        organization_id,
        machine_id=machine_id,
        source_id="claude",
        name=f"{prefix}-skill",
        package_sha256=f"{prefix}-package",
        config_version="cfg-v1",
        requested_by=user_id,
    )
    store.create_skill_op(
        organization_id,
        machine_id=machine_id,
        op="set_enabled",
        payload={"source_id": "claude", "name": f"{prefix}-skill", "enabled": False},
        created_by=user_id,
    )
    store.create_skill_action(
        organization_id,
        connector_id=connector_id,
        machine_id=machine_id,
        repo_full_name=f"acme/{prefix}",
        action="install",
        created_by=user_id,
    )
    store.upsert_usage_snapshot(
        organization_id,
        connector_id=connector_id,
        machine_id=machine_id,
        provider_instance=f"{prefix}-provider",
        provider_id="claude",
        state="ok",
        windows=[],
    )
    store.add_quota_samples(
        organization_id,
        connector_id,
        f"{prefix}-provider",
        [
            {
                "window_label": "5h",
                "sampled_at": "2026-01-01T00:00:00+00:00",
                "used_percent": 50.0,
            }
        ],
    )
    store.upsert_usage_account(
        organization_id, connector_id, f"{prefix}-provider", {"plan": "pro"}
    )
    store.upsert_usage_billing_screen(
        organization_id, connector_id, "claude", {"reading": prefix}
    )
    store.upsert_usage_devstats(organization_id, connector_id, {"merged_today": 1}, fx={})
    store.upsert_usage_alert_memory(organization_id, connector_id, {"sent": []})
    store.upsert_token_daily(
        organization_id,
        connector_id,
        "2026-01-01",
        "claude",
        "model-x",
        input_tokens=10,
    )
    usage_alert = store.insert_usage_alert(
        organization_id,
        connector_id=connector_id,
        kind="quota",
        provider_instance=f"{prefix}-provider",
        title=f"{prefix}-alert",
    )
    agent = store.create_agent(
        organization_id,
        machine_id=machine_id,
        client_id=str(installation["id"]),
        client_name=f"{prefix}-client",
        registration_mode="connector",
    )
    session = store.create_agent_session(
        organization_id,
        agent_id=str(agent["id"]),
        external_session_id=f"{prefix}-session",
    )
    run = store.create_run(
        organization_id,
        session_id=str(session["id"]),
        external_run_id=f"{prefix}-run",
        status="completed",
        last_observed_at="2026-01-01T00:00:00+00:00",
    )
    event = store.insert_event(
        organization_id=organization_id,
        connector_id=connector_id,
        event_id=f"{prefix}-event",
        session_id=f"{prefix}-session",
        run_id=f"{prefix}-run",
        resolved_session_id=str(session["id"]),
        resolved_run_id=str(run["id"]),
        type="run_state_changed",
        occurred_at="2026-01-01T00:00:00+00:00",
        received_at="2026-01-01T00:00:01+00:00",
    )
    operation = store.create_change_operation(
        organization_id=organization_id,
        action="install",
        plan_hash=f"{prefix}-plan",
        created_by=user_id,
    )
    target = store.create_operation_targets(
        str(operation["id"]),
        [{"machine_id": machine_id, "client_id": str(installation["id"]), "status": "succeeded"}],
    )[0]
    return {
        "installation_id": str(installation["id"]),
        "snapshot_id": str(snapshot["id"]),
        "installed_asset_id": str(installed["id"]),
        "korean_id": str(korean["id"]),
        "read_op_id": str(read_op["id"]),
        "agent_id": str(agent["id"]),
        "session_id": str(session["id"]),
        "run_id": str(run["id"]),
        "event_id": str(event["id"]),
        "usage_alert_id": str(usage_alert["id"]),
        "operation_id": str(operation["id"]),
        "target_id": str(target["id"]),
    }


def test_machine_delete_cascades_machine_state_and_preserves_history(env) -> None:
    """머신 삭제는 머신 스코프 인벤토리/큐를 지우되 관제·운영 감사 이력은 남긴다."""
    store, app, _ = env
    org, user = _org_user(store, org_name="OrgCascade", role="operator", sub="ucascade")
    oid = str(org["id"])
    victim = _machine(store, oid, name="victim")
    survivor = _machine(store, oid, name="survivor")
    victim_conn = _connector(store, oid, str(victim["id"]), credential="victim-cred")
    survivor_conn = _connector(store, oid, str(survivor["id"]), credential="survivor-cred")
    victim_rows = _seed_machine_dependent_rows(
        store, oid, str(victim["id"]), str(victim_conn["id"]), str(user["id"]), "victim"
    )
    survivor_rows = _seed_machine_dependent_rows(
        store, oid, str(survivor["id"]), str(survivor_conn["id"]), str(user["id"]), "survivor"
    )
    enrollment_hash = hash_token("victim-enrollment")
    store.create_connector_enrollment(
        oid, str(victim["id"]), enrollment_hash, created_by=str(user["id"])
    )
    token = _session_token(store, str(user["id"]), oid)

    with TestClient(app) as c:
        auth = {"Cookie": f"{SESSION_COOKIE}={token}"}
        r = c.delete(f"/api/v1/machines/{victim['id']}", headers=auth)
        assert r.status_code == 200, r.text
        assert r.json()["revoked_connectors"] == 1

        assert store.get_machine(str(victim["id"])) is None
        assert store.get_machine(str(survivor["id"])) is not None
        for table in _CASCADE_TABLES:
            assert _machine_row_count(store, table, str(victim["id"])) == 0, table
            assert _machine_row_count(store, table, str(survivor["id"])) > 0, table
        for table in _CONNECTOR_CASCADE_SQL:
            assert _connector_row_count(store, table, str(victim_conn["id"])) == 0, table
            assert _connector_row_count(store, table, str(survivor_conn["id"])) > 0, table
        assert store._conn.execute(
            "SELECT COUNT(*) AS n FROM installed_assets WHERE snapshot_id=?",
            (victim_rows["snapshot_id"],),
        ).fetchone()["n"] == 0
        assert store._conn.execute(
            "SELECT COUNT(*) AS n FROM installed_assets WHERE snapshot_id=?",
            (survivor_rows["snapshot_id"],),
        ).fetchone()["n"] == 1

        # credential/토큰은 삭제가 아니라 폐기·소비 흔적으로 남긴다.
        connector = store.get_connector(str(victim_conn["id"]))
        assert connector is not None and connector["revoked_at"]
        enrollment = store._conn.execute(
            "SELECT * FROM connector_enrollments WHERE token_hash=?", (enrollment_hash,)
        ).fetchone()
        assert enrollment is not None and enrollment["consumed_at"]

        # 관제·운영 이력은 머신 삭제로 과거를 지우지 않는다.
        assert store.get_agent(victim_rows["agent_id"]) is not None
        assert store.get_run(victim_rows["run_id"]) is not None
        assert store.get_event_by_connector_event(
            str(victim_conn["id"]), "victim-event"
        ) is not None
        assert store._conn.execute(
            "SELECT COUNT(*) AS n FROM operation_targets WHERE id=?",
            (victim_rows["target_id"],),
        ).fetchone()["n"] == 1
        assert store._conn.execute(
            "SELECT COUNT(*) AS n FROM usage_token_daily WHERE connector_id=?",
            (str(victim_conn["id"]),),
        ).fetchone()["n"] == 1
        assert store._conn.execute(
            "SELECT COUNT(*) AS n FROM usage_alerts WHERE id=?",
            (victim_rows["usage_alert_id"],),
        ).fetchone()["n"] == 1

        # API도 과거 관제 행을 깨지 않고 내린다 — revoked connector는 unregistered로 계산.
        agents = c.get("/api/v1/agents", headers=auth)
        assert agents.status_code == 200, agents.text
        agent_item = next(i for i in agents.json()["items"] if i["id"] == victim_rows["agent_id"])
        assert agent_item["machine_id"] == str(victim["id"])
        assert agent_item["connection_state"] == "unregistered"
        assert "machine_name" not in agent_item

        events = c.get("/api/v1/events", headers=auth)
        assert events.status_code == 200, events.text
        event_item = next(i for i in events.json()["items"] if i["id"] == victim_rows["event_id"])
        assert event_item["machine_id"] == str(victim["id"])

        runs = c.get("/api/v1/runs", headers=auth)
        assert runs.status_code == 200, runs.text
        run_item = next(i for i in runs.json()["items"] if i["id"] == victim_rows["run_id"])
        assert run_item["machine_id"] == str(victim["id"])


def test_machine_delete_is_atomic_when_step_fails(env, monkeypatch) -> None:
    """cascade 중간 실패는 머신 행 삭제까지 롤백한다."""
    store, _app, _settings = env
    org, _user = _org_user(store, org_name="OrgAtomic", role="operator", sub="uatomic")
    machine = _machine(store, str(org["id"]))
    connector = _connector(store, str(org["id"]), str(machine["id"]), credential="atomic-cred")
    store.replace_source_skills(
        str(org["id"]),
        machine_id=str(machine["id"]),
        connector_id=str(connector["id"]),
        source_id="claude",
        path="/skills/live",
        reachable=True,
        skills_rows=[{"name": "live", "enabled": True}],
        synced_at="2026-01-01T00:00:00+00:00",
    )

    def fail_revoke(_c: Any, _machine_id: str, _now: str) -> int:
        raise RuntimeError("injected cascade failure")

    monkeypatch.setattr(
        Store, "_revoke_machine_connectors_tx", staticmethod(fail_revoke)
    )
    with pytest.raises(RuntimeError, match="injected cascade failure"):
        store.delete_machine(str(machine["id"]))

    assert store.get_machine(str(machine["id"])) is not None
    assert store.get_connector(str(connector["id"])) is not None
    assert store.get_connector(str(connector["id"]))["revoked_at"] is None
    assert _machine_row_count(store, "skills", str(machine["id"])) == 1


def test_events_include_machine_id(env) -> None:
    """events 목록 항목에 machine_id — 관제 사용자 필터의 귀속 매핑."""
    store, app, _ = env
    org, user = _org_user(store, org_name="OrgEvMid", role="viewer", sub="uevmid")
    machine = _machine(store, str(org["id"]))
    _connector(store, str(org["id"]), str(machine["id"]))

    with TestClient(app) as c:
        headers = {**_auth(), "Idempotency-Key": "batch-mid"}
        r = c.post("/api/v1/events/batch", json=_batch([_event("emid1")]), headers=headers)
        assert r.status_code == 200
        token = _session_token(store, str(user["id"]), str(org["id"]))
        lr = c.get("/api/v1/events", headers={"Cookie": f"{SESSION_COOKIE}={token}"})
        assert lr.status_code == 200
        items = lr.json()["items"]
        assert items and items[0].get("machine_id") == str(machine["id"])
