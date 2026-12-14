"""collector_status 단위 테스트 — spec 009 US3.

POST /api/v1/connectors/self/status(커넥터 전용 상태 보고)와
GET /api/v1/machines(+목록)의 collector_status/staleness 확장을 검증한다.
"""

from __future__ import annotations

import json
import secrets
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.security import SESSION_COOKIE, hash_token
from agentcenter.store.db import Store

STATUS_URL = "/api/v1/connectors/self/status"


@pytest.fixture()
def api_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "api.db")
    app = create_app(settings=Settings(mode="debug", db_path=tmp_path / "api.db"), store=store)
    yield store, app
    store.close()


def _seed(store: Store):
    """org + operator 세션 + 머신 + 커넥터 credential."""
    org = store.create_organization("StatusOrg")
    oid = str(org["id"])
    user = store.upsert_oidc_user(
        "https://idp.test", "st-op", display_name="op", email="st-op@example.com"
    )
    store.ensure_membership(oid, str(user["id"]), role="operator")
    token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(user["id"], hash_token(token), org_id=oid)
    machine = store.create_machine(oid, "studio-mac", os="macos")
    mid = str(machine["id"])
    cred = "conn-status-" + secrets.token_urlsafe(16)
    conn = store.create_connector(oid, mid, hash_token(cred))
    cid = str(conn["id"])
    return oid, mid, cid, cred, token


def _bearer(cred: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {cred}"}


def _payload(**over) -> dict:
    body = {
        "agent_version": "0.2.0",
        "sources": {
            "claude": {"state": "active", "sessions": 3, "last_error": None},
            "codex": {"state": "disabled", "sessions": 0, "last_error": None},
            "local_agent": {"state": "active", "sessions": 2, "last_error": None},
        },
        "skill_actions": {"pending": 1, "running": 0, "last_error": None},
        "host_label": "studio-mac",
    }
    body.update(over)
    return body


def _report(c: TestClient, cred: str, body: dict | None = None):
    return c.post(STATUS_URL, json=body if body is not None else _payload(), headers=_bearer(cred))


def _set_status_at(store: Store, connector_id: str, when: datetime) -> None:
    """staleness 경계 테스트용 — collector_status_at을 직접 과거로 되돌린다."""
    store._conn.execute(
        "UPDATE connectors SET collector_status_at=? WHERE id=?",
        (when.isoformat(), connector_id),
    )
    store._conn.commit()


# ---------------- POST /connectors/self/status ----------------


def test_status_report_happy_path(api_env) -> None:
    store, app = api_env
    oid, mid, cid, cred, _ = _seed(store)
    with TestClient(app) as c:
        r = _report(c, cred)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ok"] is True
        assert body["received_at"]

        row = store.get_connector(cid)
        assert row["agent_version"] == "0.2.0"
        assert row["collector_status_at"]
        doc = json.loads(row["collector_status"])
        # 서버 수신 시각이 reported_at — 클라이언트 주장 시각은 없다.
        assert doc["reported_at"] == row["collector_status_at"]
        assert doc["agent_version"] == "0.2.0"
        assert doc["host_label"] == "studio-mac"
        assert doc["sources"]["claude"]["sessions"] == 3
        assert doc["skill_actions"]["pending"] == 1

        # 최신 스냅샷 덮어쓰기 — 두 번째 보고가 첫 번째를 대체한다.
        r2 = _report(c, cred, _payload(agent_version="0.3.0"))
        assert r2.status_code == 200
        row2 = store.get_connector(cid)
        assert row2["agent_version"] == "0.3.0"
        assert json.loads(row2["collector_status"])["agent_version"] == "0.3.0"


def test_status_requires_connector_credential(api_env) -> None:
    store, app = api_env
    _, _, _, cred, token = _seed(store)
    with TestClient(app) as c:
        # 자격증명 없음 → 401
        assert c.post(STATUS_URL, json=_payload()).status_code == 401
        # 조직 세션 쿠키 → 커넥터 전용이라 401
        r = c.post(
            STATUS_URL,
            json=_payload(),
            headers={"Cookie": f"{SESSION_COOKIE}={token}"},
        )
        assert r.status_code == 401
        # 잘못된 Bearer → 401
        assert c.post(STATUS_URL, json=_payload(), headers=_bearer("bogus")).status_code == 401
        # 유효 credential은 200
        assert _report(c, cred).status_code == 200


def test_status_revoked_connector_rejected(api_env) -> None:
    store, app = api_env
    _, _, cid, cred, _ = _seed(store)
    store.revoke_connector(cid)
    with TestClient(app) as c:
        assert _report(c, cred).status_code == 401


def test_status_source_whitelist_and_state_normalize(api_env) -> None:
    store, app = api_env
    _, _, cid, cred, _ = _seed(store)
    body = _payload(
        sources={
            "claude": {"state": "ACTIVE", "sessions": 5, "last_error": "boom"},
            "evil_source": {"state": "active", "sessions": 9},
            "codex": {"state": "bogus-state", "sessions": "x", "last_error": 123},
            "devin": "not-a-dict",
            "gemini": {"state": None, "sessions": -3, "last_error": None},
        }
    )
    with TestClient(app) as c:
        r = _report(c, cred, body)
        assert r.status_code == 200, r.text
        doc = json.loads(store.get_connector(cid)["collector_status"])
    sources = doc["sources"]
    # 알려진 5종 중 dict 엔트리만 — evil_source·devin(비dict)은 버림.
    assert set(sources) == {"claude", "codex", "gemini"}
    # state: 대소문자 무시 정규화, enum 외 → unknown, 비문자열 → unknown.
    assert sources["claude"]["state"] == "active"
    assert sources["codex"]["state"] == "unknown"
    assert sources["gemini"]["state"] == "unknown"
    # sessions: 음수·비int → null 유지(0 변환 금지).
    assert sources["codex"]["sessions"] is None
    assert sources["gemini"]["sessions"] is None
    # last_error: 비문자열 → null.
    assert sources["codex"]["last_error"] is None
    assert sources["claude"]["last_error"] == "boom"


def test_status_sessions_null_preserved(api_env) -> None:
    store, app = api_env
    _, _, cid, cred, _ = _seed(store)
    body = _payload(sources={"devin": {"state": "unknown", "sessions": None, "last_error": None}})
    with TestClient(app) as c:
        assert _report(c, cred, body).status_code == 200
        doc = json.loads(store.get_connector(cid)["collector_status"])
    assert doc["sources"]["devin"]["sessions"] is None


def test_status_string_clamp(api_env) -> None:
    store, app = api_env
    _, _, cid, cred, _ = _seed(store)
    long_err = "e" * 500
    body = _payload(
        agent_version="v" * 300,
        host_label="h" * 300,
        sources={"claude": {"state": "error", "sessions": 1, "last_error": long_err}},
    )
    with TestClient(app) as c:
        assert _report(c, cred, body).status_code == 200
        row = store.get_connector(cid)
    assert len(row["agent_version"]) == 128
    doc = json.loads(row["collector_status"])
    assert len(doc["host_label"]) == 256
    assert len(doc["sources"]["claude"]["last_error"]) == 256


def test_status_body_size_limit(api_env) -> None:
    store, app = api_env
    _, _, _, cred, _ = _seed(store)
    with TestClient(app) as c:
        # 64KB 초과 본문 → 413.
        big = _payload(host_label="x" * (70 * 1024))
        r = c.post(STATUS_URL, json=big, headers=_bearer(cred))
        assert r.status_code == 413
        # JSON object가 아니면 422.
        assert c.post(STATUS_URL, content=b"[1,2]", headers=_bearer(cred)).status_code == 422
        assert c.post(STATUS_URL, content=b"not-json", headers=_bearer(cred)).status_code == 422


def test_status_bad_json_fields_do_not_500(api_env) -> None:
    store, app = api_env
    _, _, cid, cred, _ = _seed(store)
    body = _payload(sources="not-a-dict", skill_actions=[1, 2], agent_version=42)
    with TestClient(app) as c:
        r = _report(c, cred, body)
        assert r.status_code == 200, r.text
        doc = json.loads(store.get_connector(cid)["collector_status"])
        agent_version = store.get_connector(cid)["agent_version"]
    assert doc["sources"] == {}
    assert doc["skill_actions"] == {"pending": None, "running": None, "last_error": None}
    assert doc["agent_version"] is None
    assert agent_version is None


# ---------------- machines 응답 확장 ----------------


def _machine_detail(c: TestClient, token: str, mid: str):
    return c.get(
        f"/api/v1/machines/{mid}",
        headers={"Cookie": f"{SESSION_COOKIE}={token}"},
    )


def _machines_list(c: TestClient, token: str):
    return c.get("/api/v1/machines", headers={"Cookie": f"{SESSION_COOKIE}={token}"})


def test_machine_detail_collector_status(api_env) -> None:
    store, app = api_env
    _, mid, _, cred, token = _seed(store)
    with TestClient(app) as c:
        # 보고 전 — 커넥터는 있으나 스냅샷 없음 → collector_status null.
        r = _machine_detail(c, token, mid)
        assert r.status_code == 200
        body = r.json()
        assert body["collector_status"] is None
        assert body["staleness"] == "none"
        assert body["collector_status_at"] is None

        assert _report(c, cred).status_code == 200
        r2 = _machine_detail(c, token, mid)
        assert r2.status_code == 200
        detail = r2.json()["collector_status"]
        assert detail is not None
        assert detail["agent_version"] == "0.2.0"
        assert detail["reported_at"]
        assert detail["host_label"] == "studio-mac"
        assert detail["staleness"] == "fresh"
        assert detail["sources"]["claude"]["state"] == "active"
        assert detail["skill_actions"]["pending"] == 1
        # 목록 요약에도 시각·신선도가 실린다.
        item = _machines_list(c, token).json()["items"][0]
        assert item["collector_status_at"]
        assert item["staleness"] == "fresh"
        assert "collector_status" not in item


def test_machine_without_connector_status_null(api_env) -> None:
    store, app = api_env
    oid, _, _, _, token = _seed(store)
    manual = store.create_machine(oid, "manual-pc", os="linux")
    with TestClient(app) as c:
        r = _machine_detail(c, token, str(manual["id"]))
        assert r.status_code == 200
        body = r.json()
        assert body["collector_status"] is None
        assert body["staleness"] == "none"
        items = _machines_list(c, token).json()["items"]
        by_id = {i["id"]: i for i in items}
        assert by_id[str(manual["id"])]["collector_status_at"] is None
        assert by_id[str(manual["id"])]["staleness"] == "none"


def test_machine_staleness_boundaries(api_env) -> None:
    store, app = api_env
    _, mid, cid, cred, token = _seed(store)
    with TestClient(app) as c:
        assert _report(c, cred).status_code == 200
        now = datetime.now(UTC)

        # 5분 전 → fresh
        _set_status_at(store, cid, now - timedelta(minutes=5))
        assert _machine_detail(c, token, mid).json()["staleness"] == "fresh"
        # 30분 전 → stale
        _set_status_at(store, cid, now - timedelta(minutes=30))
        assert _machine_detail(c, token, mid).json()["staleness"] == "stale"
        # 2시간 전 → none (오래된 보고는 fresh가 아니다)
        _set_status_at(store, cid, now - timedelta(hours=2))
        body = _machine_detail(c, token, mid).json()
        assert body["staleness"] == "none"
        assert body["collector_status"]["staleness"] == "none"
        # collector_status_at 자체는 유지 — 스냅샷은 지우지 않는다.
        assert body["collector_status_at"]
        assert body["collector_status"]["agent_version"] == "0.2.0"


def test_machine_latest_connector_wins(api_env) -> None:
    """같은 머신에 커넥터가 2개면 가장 최근 보고분을 보여준다."""
    store, app = api_env
    oid, mid, cid1, cred1, token = _seed(store)
    cred2 = "conn-status-" + secrets.token_urlsafe(16)
    conn2 = store.create_connector(oid, mid, hash_token(cred2))
    cid2 = str(conn2["id"])
    with TestClient(app) as c:
        assert _report(c, cred1, _payload(agent_version="0.1.0")).status_code == 200
        assert _report(c, cred2, _payload(agent_version="0.9.9")).status_code == 200
        body = _machine_detail(c, token, mid).json()
        # cid2가 나중에 보고 → 그 스냅샷.
        assert body["collector_status"]["agent_version"] == "0.9.9"
        # cid1의 credential로 다시 보고하면 최신이 바뀐다.
        _set_status_at(store, cid2, datetime.now(UTC) - timedelta(hours=1))
        assert _report(c, cred1).status_code == 200
        body2 = _machine_detail(c, token, mid).json()
        assert body2["collector_status"]["agent_version"] == "0.2.0"


def test_status_audit_only_on_first_report(api_env) -> None:
    """60초 주기 스냅샷마다 감사 행이 쌓이지 않는다 — 첫 보고시에만 기록."""
    store, app = api_env
    oid, _mid, _cid, cred, _token = _seed(store)
    with TestClient(app) as c:
        assert _report(c, cred).status_code == 200
        assert _report(c, cred).status_code == 200
        assert _report(c, cred, _payload(agent_version="0.3.0")).status_code == 200
        # lifespan이 TestClient 종료 시 store를 닫으므로 with 블록 안에서 조회
        rows = store.list_audit_logs(oid, limit=50)
    hits = [r for r in rows if r.get("action") == "collector_status_reported"]
    assert len(hits) == 1


def test_status_backfills_machine_fingerprint(api_env) -> None:
    """fingerprint=''인 기존 머신은 credential이 증명하는 상태 보고로
    백필된다 — 이후 보고의 다른 값은 절대 덮어쓰지 않는다."""
    store, app = api_env
    _oid, mid, cid, cred, _token = _seed(store)
    assert store.get_machine(mid)["fingerprint"] == ""
    with TestClient(app) as c:
        assert _report(c, cred, _payload(fingerprint="hw-fp-1")).status_code == 200
        # lifespan이 TestClient 종료 시 store를 닫으므로 with 블록 안에서 조회
        first_row = store.get_connector(cid)
        assert first_row["reported_fingerprint"] == "hw-fp-1"
        assert "fingerprint" not in json.loads(first_row["collector_status"])

        assert _report(c, cred, _payload(fingerprint="hw-fp-2")).status_code == 200
        assert store.get_machine(mid)["fingerprint"] == "hw-fp-1"
        assert store.get_connector(cid)["reported_fingerprint"] == "hw-fp-2"
