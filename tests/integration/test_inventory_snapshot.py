"""US2 통합 테스트 — 인벤토리 스냅샷 + 검색·추천 (T022, spec US2).

검증:
- POST /inventory-snapshots: 커넥터 Bearer credential 전용, 서버 측
  org/machine 바인딩, 위조 주장 403, Idempotency-Key 필수·재생,
  201 snapshot_id + installed_assets 투영 → GET /inventory 조회.
- GET /inventory: machine_id/project_id 필터, cursor 페이지네이션,
  조직 격리(404/빈 목록), 활성·공유 의존성 필드.
- GET /assets: description_ko/recommendation 필드가 실제 데이터로
  채워진다(완료 분석·스캔·설치 이력).
"""

from __future__ import annotations

import json
import secrets
from typing import Any

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agentcenter.api.app import create_app  # noqa: E402
from agentcenter.config import Settings  # noqa: E402
from agentcenter.security import SESSION_COOKIE, hash_token  # noqa: E402
from agentcenter.store.db import Store  # noqa: E402

CONNECTOR_CREDENTIAL = "conn-cred-1"


@pytest.fixture()
def env(tmp_path):
    settings = Settings(
        mode="debug",
        db_path=tmp_path / "agentcenter.db",
        artifact_root=tmp_path / "artifacts",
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


def _connector(store, org_id: str, machine_id: str, credential: str = CONNECTOR_CREDENTIAL):
    return store.create_connector(org_id, machine_id, hash_token(credential))


def _snapshot_body(machine_id: str = "", **over: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "client_id": "client-1",
        "scope": "project",
        "configuration_hash": "cfg-001",
        "observed_at": "2026-12-02T01:00:00Z",
        "entries": [
            {
                "native_id": "skill:demo",
                "name": "demo-skill",
                "enabled": True,
                "parent": "plugin:root",
            },
            {"native_id": "mcp:aux", "enabled": False},
        ],
    }
    if machine_id:
        body["machine_id"] = machine_id
    body.update(over)
    return body


def test_inventory_snapshot_end_to_end(env) -> None:
    """커넥터 credential → 201 snapshot_id → installed_assets → GET /inventory."""
    store, app, _settings = env
    org, user = _org_user(store, org_name="OrgInv", role="viewer", sub="inv1")
    machine = _machine(store, str(org["id"]))
    _connector(store, str(org["id"]), str(machine["id"]))
    # 등록 자산 버전 — content_hash로 entry가 연결되는지 검증용.
    asset = store.create_asset(
        organization_id=str(org["id"]),
        name="demo-skill",
        asset_type="skill",
        provider="acme",
        license="MIT",
    )
    version = store.create_asset_version(
        asset_id=str(asset["id"]),
        source_ref="v1.0.0",
        content_hash="sha256:demo",
    )
    token = _session_token(store, str(user["id"]), str(org["id"]))

    with TestClient(app) as c:
        # 커넥터 Bearer — Idempotency-Key 필수.
        r = c.post(
            "/api/v1/inventory-snapshots",
            json=_snapshot_body(
                entries=[
                    {
                        "native_id": "skill:demo",
                        "name": "demo-skill",
                        "content_hash": "sha256:demo",
                        "enabled": True,
                        "parent": "plugin:root",
                    }
                ]
            ),
            headers={
                "Authorization": f"Bearer {CONNECTOR_CREDENTIAL}",
                "Idempotency-Key": "snap-1",
            },
        )
        assert r.status_code == 201, r.text
        body = r.json()
        snapshot_id = body["snapshot_id"]
        assert snapshot_id
        assert body["machine_id"] == str(machine["id"])
        assert body["entry_count"] == 1

        # 멱등 재생 — 같은 키+body는 같은 snapshot_id.
        r2 = c.post(
            "/api/v1/inventory-snapshots",
            json=_snapshot_body(
                entries=[
                    {
                        "native_id": "skill:demo",
                        "name": "demo-skill",
                        "content_hash": "sha256:demo",
                        "enabled": True,
                        "parent": "plugin:root",
                    }
                ]
            ),
            headers={
                "Authorization": f"Bearer {CONNECTOR_CREDENTIAL}",
                "Idempotency-Key": "snap-1",
            },
        )
        assert r2.status_code == 201
        assert r2.json()["snapshot_id"] == snapshot_id
        # 같은 키 다른 body → 409.
        r3 = c.post(
            "/api/v1/inventory-snapshots",
            json=_snapshot_body(entries=[]),
            headers={
                "Authorization": f"Bearer {CONNECTOR_CREDENTIAL}",
                "Idempotency-Key": "snap-1",
            },
        )
        assert r3.status_code == 409

        # installed_assets 투영 — content_hash로 version 연결, parent 보존.
        installed = store.list_installed_assets(str(org["id"]), snapshot_id=snapshot_id)
        assert len(installed) == 1
        assert installed[0]["asset_version_id"] == str(version["id"])
        assert json.loads(installed[0]["evidence"])["parent"] == "plugin:root"

        # GET /inventory — 세션 사용자로 조회.
        c.cookies.set(SESSION_COOKIE, token)
        lr = c.get("/api/v1/inventory", params={"machine_id": str(machine["id"])})
        assert lr.status_code == 200, lr.text
        items = lr.json()["items"]
        assert len(items) == 1
        item = items[0]
        assert item["native_id"] == "skill:demo"
        assert item["machine_id"] == str(machine["id"])
        assert item["asset"]["name"] == "demo-skill"
        assert item["asset_version"]["id"] == str(version["id"])
        assert item["enabled"] is True
        assert item["shared"] is False

        # 커넥터 credential만으로는 웹 조회 엔드포인트에서 403
        # (세션 쿠키가 우선하므로 쿠키를 지우고 Bearer만 보낸다).
        c.cookies.clear()
        lr2 = c.get(
            "/api/v1/inventory",
            params={"machine_id": str(machine["id"])},
            headers={"Authorization": f"Bearer {CONNECTOR_CREDENTIAL}"},
        )
        assert lr2.status_code == 403


def test_inventory_snapshot_binding_and_auth(env) -> None:
    """위조 machine/org 주장 거부 + 커넥터 전용 + 멱등키 필수."""
    store, app, _settings = env
    org, user = _org_user(store, org_name="OrgBind", role="viewer", sub="bind1")
    machine = _machine(store, str(org["id"]))
    _connector(store, str(org["id"]), str(machine["id"]))
    token = _session_token(store, str(user["id"]), str(org["id"]))

    with TestClient(app) as c:
        # Idempotency-Key 누락 → 422.
        r = c.post(
            "/api/v1/inventory-snapshots",
            json=_snapshot_body(),
            headers={"Authorization": f"Bearer {CONNECTOR_CREDENTIAL}"},
        )
        assert r.status_code == 422
        assert r.json()["error"]["code"] == "idempotency_key_required"

        # 세션 사용자는 커넥터 전용 엔드포인트에서 403.
        c.cookies.set(SESSION_COOKIE, token)
        r = c.post(
            "/api/v1/inventory-snapshots",
            json=_snapshot_body(),
            headers={"Idempotency-Key": "snap-sess"},
        )
        assert r.status_code == 403
        c.cookies.clear()

        auth = {
            "Authorization": f"Bearer {CONNECTOR_CREDENTIAL}",
            "Idempotency-Key": "snap-forge",
        }
        # 위조 machine_id 주장 → 403.
        r = c.post(
            "/api/v1/inventory-snapshots",
            json=_snapshot_body(machine_id="other-machine"),
            headers=auth,
        )
        assert r.status_code == 403
        # 위조 organization_id 주장 → 403.
        r = c.post(
            "/api/v1/inventory-snapshots",
            json=_snapshot_body(organization_id="org-forged"),
            headers={
                "Authorization": f"Bearer {CONNECTOR_CREDENTIAL}",
                "Idempotency-Key": "snap-forge2",
            },
        )
        assert r.status_code == 403
        # 올바른 machine_id 주장은 허용(서버 바인딩과 일치).
        r = c.post(
            "/api/v1/inventory-snapshots",
            json=_snapshot_body(machine_id=str(machine["id"])),
            headers={
                "Authorization": f"Bearer {CONNECTOR_CREDENTIAL}",
                "Idempotency-Key": "snap-ok",
            },
        )
        assert r.status_code == 201, r.text
        # raw credential 필드는 422.
        bad = _snapshot_body()
        bad["entries"] = [{"native_id": "x", "api_key": "leak"}]
        r = c.post(
            "/api/v1/inventory-snapshots",
            json=bad,
            headers={
                "Authorization": f"Bearer {CONNECTOR_CREDENTIAL}",
                "Idempotency-Key": "snap-bad",
            },
        )
        assert r.status_code == 422


def test_inventory_org_isolation_and_duplicate_hash(env) -> None:
    """조직 격리 + 동일 configuration_hash 별도 snapshot 허용(SC-006)."""
    store, app, _settings = env
    org_a, user_a = _org_user(store, org_name="OrgA", role="viewer", sub="ia")
    org_b, user_b = _org_user(store, org_name="OrgB", role="viewer", sub="ib")
    machine_a = _machine(store, str(org_a["id"]))
    _connector(store, str(org_a["id"]), str(machine_a["id"]))
    tok_a = _session_token(store, str(user_a["id"]), str(org_a["id"]))
    tok_b = _session_token(store, str(user_b["id"]), str(org_b["id"]))

    with TestClient(app) as c:
        # 동일 configuration_hash 2회 — 다른 Idempotency-Key → 별개 snapshot.
        for i, key in enumerate(("dup-1", "dup-2")):
            r = c.post(
                "/api/v1/inventory-snapshots",
                json=_snapshot_body(configuration_hash="same-hash"),
                headers={
                    "Authorization": f"Bearer {CONNECTOR_CREDENTIAL}",
                    "Idempotency-Key": key,
                },
            )
            assert r.status_code == 201, r.text
            if i == 0:
                snap1 = r.json()["snapshot_id"]
            else:
                snap2 = r.json()["snapshot_id"]
        assert snap1 != snap2
        snaps = store.list_inventory_snapshots(str(org_a["id"]))
        assert len(snaps) == 2

        c.cookies.set(SESSION_COOKIE, tok_a)
        lr = c.get("/api/v1/inventory")
        assert lr.status_code == 200
        assert len(lr.json()["items"]) == 2  # 같은 머신 최신 스냅샷 1건의 2 entries
        # 다른 조직은 A의 인벤토리가 안 보인다.
        c.cookies.set(SESSION_COOKIE, tok_b)
        lr_b = c.get("/api/v1/inventory")
        assert lr_b.status_code == 200
        assert lr_b.json()["items"] == []
        # A 머신 id로 직접 조회해도 404(존재 비공개).
        lr_b2 = c.get("/api/v1/inventory", params={"machine_id": str(machine_a["id"])})
        assert lr_b2.status_code == 404


def test_assets_search_recommendation_fields(env) -> None:
    """GET /assets — description_ko/recommendation이 실제 데이터로 채워진다."""
    store, app, _settings = env
    org, user = _org_user(store, org_name="OrgRec", role="viewer", sub="rec1")
    token = _session_token(store, str(user["id"]), str(org["id"]))
    asset = store.create_asset(
        organization_id=str(org["id"]),
        name="rec-skill",
        asset_type="skill",
        provider="acme",
        license="MIT",
    )
    version = store.create_asset_version(
        asset_id=str(asset["id"]),
        source_ref="v1",
        content_hash="h-rec",
        permissions=["fs:read"],
    )
    store.create_readme_analysis(
        organization_id=str(org["id"]),
        asset_version_id=str(version["id"]),
        language="ko",
        status="completed",
        summary=json.dumps({"text": "추천 스킬 설명"}, ensure_ascii=False),
    )
    machine = _machine(store, str(org["id"]))
    snap = store.create_inventory_snapshot(
        organization_id=str(org["id"]),
        machine_id=str(machine["id"]),
        entries=[],
    )
    store.create_installed_assets(
        str(snap["id"]),
        [{"asset_version_id": str(version["id"]), "native_id": "n1"}],
    )

    with TestClient(app) as c:
        c.cookies.set(SESSION_COOKIE, token)
        lr = c.get("/api/v1/assets", params={"query": "rec-skill"})
        assert lr.status_code == 200
        items = lr.json()["items"]
        assert len(items) == 1
        item = items[0]
        assert item["description_ko"] == "추천 스킬 설명"
        rec = item["recommendation"]
        assert rec is not None
        assert "already_installed" in rec["reasons"]
        assert rec["required_permissions"] == ["fs:read"]
        assert rec["support_status"]["status"] == "unknown"
        # 상세도 동일 필드를 채운다.
        dr = c.get(f"/api/v1/assets/{asset['id']}")
        assert dr.status_code == 200
        assert dr.json()["description_ko"] == "추천 스킬 설명"
        assert dr.json()["recommendation"]["installed"] is True
