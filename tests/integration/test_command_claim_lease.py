"""IT-012 — 커넥터 명령 claim·lease·fencing 통합 테스트 (06_API §4.2, spec US1 AC5).

- GET /connectors/{id}/commands 제한 폴링 — 커넥터는 자기 명령만,
  limit·cursor·status 필터.
- POST /commands/{id}/claim — 원자 claim 단일 승자, fencing_token 증분,
  lease_expires_at 반환. 유효 lease 중 재claim 409, 만료 후 재claim 성공.
- 오래된 fence의 authorize-write/results는 409 stale_fence.
- 커넥터 credential은 자기 connector의 명령만 — 타 connector 404.
- command.connector 철회·recovery_epoch 불일치는 409.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.api.appctx import build_app_context
from agentcenter.api.routers import commands as commands_router
from agentcenter.config import Settings
from agentcenter.security import new_api_key
from agentcenter.services.operations import transition_operation
from agentcenter.store.db import Store


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "agentcenter.db")
    settings = Settings(
        mode="debug",
        db_path=tmp_path / "agentcenter.db",
        artifact_root=tmp_path / "artifacts",
        command_lease_seconds=120,
        recovery_epoch=1,
    )
    app = create_app(settings=settings, store=store)
    # commands 라우터는 app.py 등록 대기 — 테스트에서 직접 등록한다.
    commands_router.register(app, build_app_context(store=store, settings=settings))
    yield store, app, settings
    store.close()


def _org_headers() -> dict[str, str]:
    return {"Authorization": "Bearer test-machine-key"}


def _make_connector(store: Store, org_id: str, machine_id: str) -> tuple[dict, str]:
    """connector 행 + Bearer credential 평문."""
    plain, _prefix, cred_hash = new_api_key()
    conn = store.create_connector(org_id, machine_id, cred_hash)
    return conn, plain


def _connector_headers(plain: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {plain}"}


def _future_iso(hours: int = 24) -> str:
    return (datetime.now(UTC) + timedelta(hours=hours)).isoformat()


def _make_world(store: Store, settings: Settings, *, action: str = "install") -> dict:
    """org·machine·snapshot·version·applying operation·approved 승인·
    capability·target·queued command·connector fixture."""
    org = store.create_organization("OrgCmd")
    org_id = str(org["id"])
    machine = store.create_machine(org_id, "mac-1")
    machine_id = str(machine["id"])
    snap = store.create_inventory_snapshot(
        organization_id=org_id, machine_id=machine_id, configuration_hash="cfg-1"
    )
    source = store.create_source(organization_id=org_id, source_url="https://example.com")
    asset = store.create_asset(
        organization_id=org_id, source_id=str(source["id"]), name="tool", asset_type="plugin"
    )
    version = store.create_asset_version(
        asset_id=str(asset["id"]), source_ref="v1", content_hash="ch-1"
    )
    conn, conn_plain = _make_connector(store, org_id, machine_id)

    op = store.create_change_operation(
        organization_id=org_id,
        action=action,
        asset_version_id=str(version["id"]),
        plan_hash="ph-" + "a" * 60,
        created_by="user-1",
    )
    targets = store.create_operation_targets(
        str(op["id"]),
        [
            {
                "machine_id": machine_id,
                "expected_snapshot_id": str(snap["id"]),
                "expected_configuration_hash": "cfg-1",
                "status": "pending",
            }
        ],
    )
    for to in ("scanning", "awaiting_approval", "applying"):
        op = transition_operation(store, op, to)
    approval = store.create_approval(
        organization_id=org_id,
        operation_id=str(op["id"]),
        purpose="apply",
        plan_hash=str(op["plan_hash"]),
        expected_version=int(op["version"]),
        requested_by="user-1",
        expires_at=_future_iso(),
    )
    store.update_approval_decision(
        str(approval["id"]), decision="approved", decided_by="user-1"
    )
    store.upsert_capability_record(
        organization_id=org_id,
        client_family="",
        action=action,
        support_level="verified_auto",
        verified=True,
    )
    command = store.create_command(
        organization_id=org_id,
        operation_target_id=str(targets[0]["id"]),
        connector_id=str(conn["id"]),
        action=action,
        payload_hash="payload-sha",
        recovery_epoch=int(getattr(settings, "recovery_epoch", 1)),
    )
    return {
        "org_id": org_id,
        "machine_id": machine_id,
        "snapshot_id": str(snap["id"]),
        "version_id": str(version["id"]),
        "operation": op,
        "target": targets[0],
        "approval": approval,
        "connector": conn,
        "connector_plain": conn_plain,
        "command": command,
    }


def _expire_lease(store: Store, command_id: str) -> None:
    with store.tx() as c:
        c.execute(
            "UPDATE commands SET lease_until=? WHERE id=?",
            ("2000-01-01T00:00:00+00:00", command_id),
        )


def test_claim_returns_lease_and_fence(env) -> None:
    store, app, settings = env
    w = _make_world(store, settings)
    with TestClient(app) as c:
        r = c.post(
            f"/api/v1/commands/{w['command']['id']}/claim",
            json={},
            headers=_connector_headers(w["connector_plain"]),
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["status"] == "running"
        assert data["fencing_token"] == 1
        assert data["lease_expires_at"]
        assert data["command_id"] == w["command"]["id"]
        # command 행도 running·fence=1
        row = store.get_command(str(w["command"]["id"]))
        assert row is not None and row["status"] == "running"
        assert int(row["fencing_token"]) == 1


def test_concurrent_claim_single_winner_and_lease_expiry_reclaim(env) -> None:
    """IT-012 — 유효 lease 중 재claim 409, 만료 후 재claim 시 fence+1."""
    store, app, settings = env
    w = _make_world(store, settings)
    cid = str(w["command"]["id"])
    with TestClient(app) as c:
        h = _connector_headers(w["connector_plain"])
        r1 = c.post(f"/api/v1/commands/{cid}/claim", json={}, headers=h)
        assert r1.status_code == 200
        fence1 = r1.json()["fencing_token"]
        # 유효 lease 중 두 번째 claim — store CAS가 거부 → 409
        r2 = c.post(f"/api/v1/commands/{cid}/claim", json={}, headers=h)
        assert r2.status_code == 409
        # lease 만료 → 재claim 성공, fencing_token 증가
        _expire_lease(store, cid)
        r3 = c.post(f"/api/v1/commands/{cid}/claim", json={}, headers=h)
        assert r3.status_code == 200, r3.text
        fence2 = r3.json()["fencing_token"]
        assert fence2 == fence1 + 1
        # store 수준에서도 동일 — expired 재claim만 허용
        again = store.claim_command(
            cid,
            organization_id=w["org_id"],
            connector_id=str(w["connector"]["id"]),
            owner="other",
            lease_seconds=120,
        )
        assert again is None  # 유효 lease 중 추가 claim 불가


def test_stale_fence_rejected_on_authorize_write(env) -> None:
    """재claim으로 fence가 올라가면 이전 fence의 authorize-write는 409."""
    store, app, settings = env
    w = _make_world(store, settings)
    cid = str(w["command"]["id"])
    op = w["operation"]
    with TestClient(app) as c:
        h = _connector_headers(w["connector_plain"])
        c.post(f"/api/v1/commands/{cid}/claim", json={}, headers=h)
        _expire_lease(store, cid)
        r3 = c.post(f"/api/v1/commands/{cid}/claim", json={}, headers=h)
        new_fence = r3.json()["fencing_token"]
        # 이전 fence=1로 authorize-write → stale_fence
        r = c.post(
            f"/api/v1/commands/{cid}/authorize-write",
            json={
                "fencing_token": new_fence - 1,
                "plan_hash": str(op["plan_hash"]),
                "purpose": "apply",
                "step_key": "install",
                "expected_configuration_hash": "cfg-1",
                "recovery_epoch": 1,
            },
            headers=h,
        )
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "stale_fence"


def test_connector_cannot_claim_other_connectors_command(env) -> None:
    """커넥터 credential은 자기 connector의 명령만 — 타 connector 404."""
    store, app, settings = env
    w = _make_world(store, settings)
    # 두 번째 커넥터(같은 org·다른 machine)
    machine2 = store.create_machine(w["org_id"], "mac-2")
    conn2, plain2 = _make_connector(store, w["org_id"], str(machine2["id"]))
    with TestClient(app) as c:
        r = c.post(
            f"/api/v1/commands/{w['command']['id']}/claim",
            json={},
            headers=_connector_headers(plain2),
        )
        assert r.status_code == 404
        # list도 자기 connector만
        r2 = c.get(
            f"/api/v1/connectors/{conn2['id']}/commands",
            headers=_connector_headers(plain2),
        )
        assert r2.status_code == 200
        assert r2.json()["items"] == []


def test_list_commands_polling_and_cursor(env) -> None:
    store, app, settings = env
    w = _make_world(store, settings)
    # 두 번째 command를 같은 connector에 추가 — UNIQUE는 (connector,target)
    # 이라 다른 target 필요. 두 번째 machine/target을 만든다.
    machine2 = store.create_machine(w["org_id"], "mac-2")
    snap2 = store.create_inventory_snapshot(
        organization_id=w["org_id"], machine_id=str(machine2["id"]),
        configuration_hash="cfg-2",
    )
    op2 = store.create_change_operation(
        organization_id=w["org_id"], action="install",
        asset_version_id=w["version_id"], plan_hash="ph-b",
    )
    t2 = store.create_operation_targets(
        str(op2["id"]),
        [{"machine_id": str(machine2["id"]), "expected_snapshot_id": str(snap2["id"]),
          "expected_configuration_hash": "cfg-2"}],
    )
    cmd2 = store.create_command(
        organization_id=w["org_id"],
        operation_target_id=str(t2[0]["id"]),
        connector_id=str(w["connector"]["id"]),
        action="install",
        recovery_epoch=1,
    )
    # 종료 상태 command는 기본 폴링에서 제외
    store.create_command(
        organization_id=w["org_id"],
        operation_target_id=str(t2[0]["id"]) + "x",
        connector_id=str(w["connector"]["id"]),
        action="install",
        status="completed",
        recovery_epoch=1,
    )
    with TestClient(app) as c:
        h = _connector_headers(w["connector_plain"])
        r = c.get(f"/api/v1/connectors/{w['connector']['id']}/commands", headers=h)
        assert r.status_code == 200, r.text
        items = r.json()["items"]
        ids = {i["id"] for i in items}
        assert str(w["command"]["id"]) in ids
        assert str(cmd2["id"]) in ids
        # completed command 제외 — operation_target_id '…x' 행은 없다
        assert all(i["status"] in ("queued", "running") for i in items)
        # limit=1 + cursor 페이지네이션 — ASC 정렬 첫 페이지
        r1 = c.get(
            f"/api/v1/connectors/{w['connector']['id']}/commands?limit=1",
            headers=h,
        )
        page1 = r1.json()
        assert len(page1["items"]) == 1
        nc = page1["next_cursor"]
        assert nc
        r2 = c.get(
            f"/api/v1/connectors/{w['connector']['id']}/commands?limit=1&cursor={nc}",
            headers=h,
        )
        assert r2.json()["items"][0]["id"] != page1["items"][0]["id"]
        # status 필터 — queued만
        r3 = c.get(
            f"/api/v1/connectors/{w['connector']['id']}/commands?status=queued",
            headers=h,
        )
        assert all(i["status"] == "queued" for i in r3.json()["items"])
        # 잘못된 status → 422
        r4 = c.get(
            f"/api/v1/connectors/{w['connector']['id']}/commands?status=bogus",
            headers=h,
        )
        assert r4.status_code == 422


def test_list_commands_org_member_and_cross_org(env) -> None:
    """조직 멤버(api_key)는 조직 내 connector 명령 조회 가능, 다른 조직 404."""
    store, app, settings = env
    w = _make_world(store, settings)
    other = store.create_organization("OrgOther")
    m2 = store.create_machine(str(other["id"]), "mac-x")
    conn2, _ = _make_connector(store, str(other["id"]), str(m2["id"]))
    with TestClient(app) as c:
        # api_key → 첫 active 조직(OrgCmd) operator
        r = c.get(
            f"/api/v1/connectors/{w['connector']['id']}/commands",
            headers=_org_headers(),
        )
        assert r.status_code == 200
        assert any(i["id"] == str(w["command"]["id"]) for i in r.json()["items"])
        # 다른 조직 connector → 404 (존재 비공개)
        r2 = c.get(
            f"/api/v1/connectors/{conn2['id']}/commands",
            headers=_org_headers(),
        )
        assert r2.status_code == 404


def test_claim_requires_auth_and_revoked_connector(env) -> None:
    store, app, settings = env
    w = _make_world(store, settings)
    cid = str(w["command"]["id"])
    with TestClient(app) as c:
        # 인증 없음 → 401
        r = c.post(f"/api/v1/commands/{cid}/claim", json={})
        assert r.status_code == 401
        # command.connector 철회 후 조직 멤버 claim → connector_revoked
        store.revoke_connector(str(w["connector"]["id"]))
        r2 = c.post(
            f"/api/v1/commands/{cid}/claim",
            json={},
            headers=_org_headers(),
        )
        assert r2.status_code == 409
        assert r2.json()["error"]["code"] == "connector_revoked"


def test_claim_recovery_epoch_mismatch(env) -> None:
    """command.recovery_epoch가 서버 epoch과 다르면 claim 거부 (FR-013)."""
    store, app, settings = env
    w = _make_world(store, settings)
    cid = str(w["command"]["id"])
    with store.tx() as c:
        c.execute("UPDATE commands SET recovery_epoch=99 WHERE id=?", (cid,))
    with TestClient(app) as c:
        r = c.post(
            f"/api/v1/commands/{cid}/claim",
            json={},
            headers=_connector_headers(w["connector_plain"]),
        )
        assert r.status_code == 409


def test_claim_terminal_command_conflict(env) -> None:
    store, app, settings = env
    w = _make_world(store, settings)
    cid = str(w["command"]["id"])
    # finished 상태 command — store로 직접 종료시킨다.
    claimed = store.claim_command(
        cid,
        organization_id=w["org_id"],
        connector_id=str(w["connector"]["id"]),
        owner="t",
        lease_seconds=120,
    )
    assert claimed is not None
    store.finish_command(cid, fencing_token=int(claimed["fencing_token"]), status="completed")
    with TestClient(app) as c:
        r = c.post(
            f"/api/v1/commands/{cid}/claim",
            json={},
            headers=_connector_headers(w["connector_plain"]),
        )
        assert r.status_code == 409
