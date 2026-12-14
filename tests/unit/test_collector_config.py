"""collector_config API 단위 테스트 — spec 009 US2.

contracts/collector-config.md 계약 검증:
- GET /connectors/self/config: connector credential 전용, org 행 없으면
  version=1 기본 문서.
- GET /collector-config: viewer+ 조직 스코프.
- PUT /collector-config: operator+ + Idempotency-Key, 스키마 정규화
  (알 수 없는 키 무시, poll/heartbeat 10~3600 클램프), version 단조 +1,
  감사 collector_config_updated.
"""

from __future__ import annotations

import json
import secrets

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.security import SESSION_COOKIE, hash_token
from agentcenter.store.db import Store


@pytest.fixture()
def api_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "api.db")
    app = create_app(settings=Settings(mode="debug", db_path=tmp_path / "api.db"), store=store)
    yield store, app
    store.close()


def _seed(store: Store, *, role: str = "operator"):
    """org + 세션 사용자(role) + 머신 + connector credential 1조."""
    org = store.create_organization("CfgOrg")
    oid = str(org["id"])
    user = store.upsert_oidc_user(
        "https://idp.test", "u-" + role, display_name=role, email=f"{role}@example.com"
    )
    store.ensure_membership(oid, str(user["id"]), role=role)
    token = "sess_" + secrets.token_hex(12)
    store.create_session(user["id"], hash_token(token), org_id=oid)
    machine = store.create_machine(oid, "mbp")
    mid = str(machine["id"])
    cred = "conn-tok-" + secrets.token_hex(8)
    conn = store.create_connector(oid, mid, hash_token(cred))
    return oid, mid, conn, cred, token


def _session(token: str) -> dict[str, str]:
    return {"Cookie": f"{SESSION_COOKIE}={token}"}


def _idem() -> dict[str, str]:
    return {"Idempotency-Key": "k-" + secrets.token_hex(8)}


def _bearer(cred: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {cred}"}


# ---------------------------------------------------------------------------
# GET /connectors/self/config — connector credential 전용
# ---------------------------------------------------------------------------


def test_self_config_requires_connector_credential(api_env):
    store, app = api_env
    _oid, _mid, _conn, cred, token = _seed(store)
    with TestClient(app) as c:
        # 무인증 → 미들웨어 401
        r = c.get("/api/v1/connectors/self/config")
        assert r.status_code == 401
        # 세션 쿠키(조직 멤버)만으로는 불가 — connector credential 전용
        r = c.get("/api/v1/connectors/self/config", headers=_session(token))
        assert r.status_code == 401
        # 잘못된 credential
        r = c.get("/api/v1/connectors/self/config", headers=_bearer("bogus"))
        assert r.status_code == 401
        # 정상 credential
        r = c.get("/api/v1/connectors/self/config", headers=_bearer(cred))
        assert r.status_code == 200, r.text


def test_self_config_default_document(api_env):
    store, app = api_env
    _oid, _mid, _conn, cred, _token = _seed(store)
    with TestClient(app) as c:
        r = c.get("/api/v1/connectors/self/config", headers=_bearer(cred))
        assert r.status_code == 200
        body = r.json()
        assert body["version"] == 1
        cfg = body["config"]
        assert cfg["poll_seconds"] == 30
        assert cfg["heartbeat_seconds"] == 60
        assert cfg["min_agent_version"] == "0.1.0"
        assert cfg["skill_actions"] == {"enabled": True}
        for name in ("claude", "codex", "gemini", "devin", "local_agent"):
            assert cfg["sources"][name] is True


def test_self_config_scoped_to_own_org(api_env):
    """다른 조직 connector는 자기 조직 config만 본다 — org 행이 없으면 기본값."""
    store, app = api_env
    oid1, _m1, _c1, cred1, token1 = _seed(store, role="operator")
    # 두 번째 조직 + connector (config 행 없음)
    org2 = store.create_organization("OtherOrg")
    oid2 = str(org2["id"])
    machine2 = store.create_machine(oid2, "other-pc")
    cred2 = "conn-tok-" + secrets.token_hex(8)
    store.create_connector(oid2, str(machine2["id"]), hash_token(cred2))
    with TestClient(app) as c:
        # org1에 PUT → org2 self GET은 여전히 기본값(version=1)
        r = c.put(
            "/api/v1/collector-config",
            json={"config": {"sources": {"claude": False}, "poll_seconds": 45}},
            headers={**_session(token1), **_idem()},
        )
        assert r.status_code == 200
        r2 = c.get("/api/v1/connectors/self/config", headers=_bearer(cred2))
        assert r2.status_code == 200
        assert r2.json()["version"] == 1
        assert r2.json()["config"]["sources"]["claude"] is True
        # org1 connector는 새 config를 본다
        r3 = c.get("/api/v1/connectors/self/config", headers=_bearer(cred1))
        assert r3.json()["version"] == 2
        assert r3.json()["config"]["sources"]["claude"] is False
        assert oid1 != oid2


# ---------------------------------------------------------------------------
# GET/PUT /collector-config — 조직 스코프 운영자 경로
# ---------------------------------------------------------------------------


def test_operator_get_default_and_put_lifecycle(api_env):
    store, app = api_env
    _oid, _mid, _conn, cred, token = _seed(store, role="operator")
    with TestClient(app) as c:
        r = c.get("/api/v1/collector-config", headers=_session(token))
        assert r.status_code == 200
        body = r.json()
        assert body["version"] == 1
        assert body["updated_by"] is None
        # Idempotency-Key 없이는 422
        r = c.put(
            "/api/v1/collector-config",
            json={"config": {"poll_seconds": 45}},
            headers=_session(token),
        )
        assert r.status_code == 422
        # 정상 PUT — 부분 config도 정규화본으로 저장
        r = c.put(
            "/api/v1/collector-config",
            json={"config": {"sources": {"claude": False}, "poll_seconds": 45}},
            headers={**_session(token), **_idem()},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["version"] == 2
        assert body["config"]["poll_seconds"] == 45
        assert body["config"]["sources"]["claude"] is False
        # 나머지 소스는 기본값(True) 유지 — 부분 PUT이 전체를 리셋하지 않는다
        assert body["config"]["sources"]["codex"] is True
        # GET에 updated_by/updated_at이 채워진다
        r = c.get("/api/v1/collector-config", headers=_session(token))
        body = r.json()
        assert body["version"] == 2
        assert body["updated_by"]
        assert body["updated_at"]
        # self GET도 같은 문서를 본다
        r = c.get("/api/v1/connectors/self/config", headers=_bearer(cred))
        assert r.json()["version"] == 2


def test_put_normalization_clamps_and_ignores_unknown(api_env):
    store, app = api_env
    _oid, _mid, _conn, _cred, token = _seed(store, role="operator")
    with TestClient(app) as c:
        r = c.put(
            "/api/v1/collector-config",
            json={
                "config": {
                    "poll_seconds": 5,  # 하한 미만 → 10
                    "heartbeat_seconds": 99999,  # 상한 초과 → 3600
                    "sources": {"claude": False, "bogus_source": True},
                    "unknown_top_key": {"x": 1},
                    "skill_actions": {"enabled": False, "extra": 1},
                }
            },
            headers={**_session(token), **_idem()},
        )
        assert r.status_code == 200, r.text
        cfg = r.json()["config"]
        assert cfg["poll_seconds"] == 10
        assert cfg["heartbeat_seconds"] == 3600
        assert set(cfg["sources"]) == {"claude", "codex", "gemini", "devin", "local_agent"}
        assert "bogus_source" not in cfg["sources"]
        assert cfg["sources"]["claude"] is False
        assert cfg["skill_actions"] == {"enabled": False}
        assert "unknown_top_key" not in cfg


def test_put_version_monotonic_and_audit(api_env):
    store, app = api_env
    oid, _mid, _conn, _cred, token = _seed(store, role="operator")
    with TestClient(app) as c:
        versions = []
        for poll in (40, 50, 60):
            r = c.put(
                "/api/v1/collector-config",
                json={"config": {"poll_seconds": poll}},
                headers={**_session(token), **_idem()},
            )
            assert r.status_code == 200
            versions.append(r.json()["version"])
        # 내용이 같아도 PUT마다 version은 단조 +1 (연구 R3 결정)
        assert versions == [2, 3, 4]
        # 감사 로그 — collector_config_updated, details에 version/changed_keys
        # (lifespan이 TestClient 종료 시 store를 닫으므로 with 블록 안에서 조회)
        rows = store.list_audit_logs(oid, limit=50)
        actions = [r.get("action") for r in rows]
        assert "collector_config_updated" in actions
        updated = [r for r in rows if r.get("action") == "collector_config_updated"]
        assert updated[0]["actor_id"].startswith("user:")
        details = json.loads(updated[0].get("redacted_details") or "{}")
        assert details.get("version") == 4
        assert "poll_seconds" in (details.get("changed_keys") or [])


def test_viewer_cannot_put_but_can_get(api_env):
    store, app = api_env
    _oid, _mid, _conn, _cred, token = _seed(store, role="viewer")
    with TestClient(app) as c:
        r = c.get("/api/v1/collector-config", headers=_session(token))
        assert r.status_code == 200
        r = c.put(
            "/api/v1/collector-config",
            json={"config": {"poll_seconds": 45}},
            headers={**_session(token), **_idem()},
        )
        assert r.status_code == 403


def test_connector_cannot_use_operator_endpoint(api_env):
    store, app = api_env
    _oid, _mid, _conn, cred, _token = _seed(store)
    with TestClient(app) as c:
        # 커넥터 credential은 조직 웹 엔드포인트 접근 불가 (require_org 거부)
        r = c.get("/api/v1/collector-config", headers=_bearer(cred))
        assert r.status_code == 403
        r = c.put(
            "/api/v1/collector-config",
            json={"config": {}},
            headers={**_bearer(cred), **_idem()},
        )
        assert r.status_code == 403


def test_put_config_must_be_object(api_env):
    store, app = api_env
    _oid, _mid, _conn, _cred, token = _seed(store, role="operator")
    with TestClient(app) as c:
        r = c.put(
            "/api/v1/collector-config",
            json={"config": "not-an-object"},
            headers={**_session(token), **_idem()},
        )
        assert r.status_code == 422
        r = c.put(
            "/api/v1/collector-config",
            json={},
            headers={**_session(token), **_idem()},
        )
        assert r.status_code == 422
