"""spec 003 US1 IT-010 — 승인 후 drift·만료·capability 하향·connector 철회 차단.

각 시나리오는 승인(approved) 이후 apply를 시도해 409로 차단되고
외부 쓰기(commands 발행)가 0회임을 검증한다:
- plan_hash drift: asset_versions.content_hash 변조 → plan_hash_mismatch,
  승인 invalidated.
- configuration drift: inventory_snapshots.configuration_hash 변조 →
  configuration_drift, 승인 invalidated.
- 승인 만료: expires_at 경과 → approval_expired + operation blocked.
- capability 하향: verified_auto → guided → unsupported_capability.
- connector 철회: revoked_at 설정 → connector_revoked.
- 멱등 재시도: 같은 Idempotency-Key 재전송은 저장 응답 재생,
  commands 중복 발행 없음. stale expected_version은 version_conflict.

주의: TestClient의 `with` 블록 종료 시 lifespan이 store.close()를 호출하므로
store 접근·조작도 모두 같은 블록 안에서 수행한다.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.services.rules import RULE_SET_VERSION
from agentcenter.store.db import Store
from agentcenter.workers.dispatcher import default_handlers, run_dispatch_cycle


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "agentcenter.db")
    settings = Settings(
        mode="debug",
        db_path=tmp_path / "agentcenter.db",
        artifact_root=tmp_path / "artifacts",
    )
    app = create_app(settings=settings, store=store)
    yield store, app, settings
    store.close()


def _headers() -> dict[str, str]:
    return {"Authorization": "Bearer test-machine-key"}


def _post(c: TestClient, path: str, body: dict, key: str):
    return c.post(path, json=body, headers={**_headers(), "Idempotency-Key": key})


def _world(store: Store) -> dict:
    org = store.create_organization("OrgDrift")
    org_id = str(org["id"])
    machine = store.create_machine(org_id, "mac-d")
    snap = store.create_inventory_snapshot(
        organization_id=org_id,
        machine_id=str(machine["id"]),
        configuration_hash="cfg-1",
    )
    source = store.create_source(organization_id=org_id, source_url="https://example.com")
    asset = store.create_asset(
        organization_id=org_id, source_id=str(source["id"]), name="tool", asset_type="plugin"
    )
    version = store.create_asset_version(
        asset_id=str(asset["id"]), source_ref="v1", content_hash="ch-1"
    )
    connector = store.create_connector(org_id, str(machine["id"]), credential_hash="cred-d")
    report = store.create_scan_report(
        organization_id=org_id,
        asset_version_id=str(version["id"]),
        content_hash="ch-1",
        rule_version=RULE_SET_VERSION,
        status="queued",
    )
    store.update_scan_report(
        str(report["id"]), status="completed", risk="low", completeness="complete"
    )
    store.upsert_capability_record(
        organization_id=org_id,
        client_family="",
        action="install",
        support_level="verified_auto",
        evidence_ref="ev-1",
        verified=True,
    )
    return {
        "org_id": org_id,
        "machine_id": str(machine["id"]),
        "snapshot_id": str(snap["id"]),
        "version_id": str(version["id"]),
        "connector_id": str(connector["id"]),
    }


def _approved(store: Store, settings: Settings, c: TestClient, w: dict, key: str) -> dict:
    """awaiting_approval → approval-request → approve까지 완료.
    반환: {op_id, approval_id, plan_hash, version}."""
    body = {
        "action": "install",
        "asset_version_id": w["version_id"],
        "expected_snapshot_id": w["snapshot_id"],
        "targets": [{"machine_id": w["machine_id"], "scope": "user"}],
    }
    r = _post(c, "/api/v1/operations", body, f"{key}-create")
    assert r.status_code == 201, r.text
    op_id = r.json()["id"]
    s = _post(c, f"/api/v1/operations/{op_id}/scan", {}, f"{key}-scan")
    assert s.status_code == 202, s.text
    run_dispatch_cycle(store, default_handlers(store, settings))
    d = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
    assert d["status"] == "awaiting_approval", d
    ar = _post(c, f"/api/v1/operations/{op_id}/approval-requests", {}, f"{key}-ar")
    assert ar.status_code == 201, ar.text
    approval = ar.json()
    dec = _post(
        c,
        f"/api/v1/approvals/{approval['id']}/decisions",
        {
            "decision": "approve",
            "plan_hash": approval["plan_hash"],
            "expected_version": approval["expected_version"],
        },
        f"{key}-dec",
    )
    assert dec.status_code == 200, dec.text
    return {
        "op_id": op_id,
        "approval_id": approval["id"],
        "plan_hash": approval["plan_hash"],
        "version": approval["expected_version"],
    }


def _command_count(store: Store, org_id: str) -> int:
    return len(
        store._conn.execute(
            "SELECT id FROM commands WHERE organization_id=?", (org_id,)
        ).fetchall()
    )


def _apply(c: TestClient, ctx: dict, key: str, *, expected_version: int | None = None):
    return _post(
        c,
        f"/api/v1/operations/{ctx['op_id']}/apply",
        {
            "expected_version": ctx["version"] if expected_version is None else expected_version,
            "approval_id": ctx["approval_id"],
        },
        key,
    )


def test_plan_hash_drift_blocks_apply(env) -> None:
    """IT-010 — 승인 후 content_hash 변조 → 409 + 승인 invalidated + 쓰기 0."""
    store, app, settings = env
    w = _world(store)
    with TestClient(app) as c:
        ctx = _approved(store, settings, c, w, "drift-hash")
        # artifact/content hash 변조 — plan 재계산 해시가 달라진다.
        with store.tx():
            store._conn.execute(
                "UPDATE asset_versions SET content_hash='tampered' WHERE id=?",
                (w["version_id"],),
            )
        r = _apply(c, ctx, "apply-drift-hash")
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "plan_hash_mismatch"
        approval = store.get_approval(ctx["approval_id"])
        assert approval is not None and approval["decision"] == "invalidated"
        assert _command_count(store, w["org_id"]) == 0


def test_configuration_drift_blocks_apply(env) -> None:
    """IT-010 — 승인 후 snapshot configuration_hash 변조 → configuration_drift."""
    store, app, settings = env
    w = _world(store)
    with TestClient(app) as c:
        ctx = _approved(store, settings, c, w, "drift-cfg")
        with store.tx():
            store._conn.execute(
                "UPDATE inventory_snapshots SET configuration_hash='cfg-2' WHERE id=?",
                (w["snapshot_id"],),
            )
        r = _apply(c, ctx, "apply-drift-cfg")
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "configuration_drift"
        approval = store.get_approval(ctx["approval_id"])
        assert approval is not None and approval["decision"] == "invalidated"
        assert _command_count(store, w["org_id"]) == 0


def test_expired_approval_blocks_operation(env) -> None:
    """승인 만료 — approved인데 expires_at 경과 → approval_expired + blocked."""
    store, app, settings = env
    w = _world(store)
    with TestClient(app) as c:
        ctx = _approved(store, settings, c, w, "expiry")
        past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        with store.tx():
            store._conn.execute(
                "UPDATE approvals SET expires_at=? WHERE id=?", (past, ctx["approval_id"])
            )
        r = _apply(c, ctx, "apply-expired")
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "approval_expired"
        d = c.get(f"/api/v1/operations/{ctx['op_id']}", headers=_headers()).json()
        assert d["status"] == "blocked"
        assert _command_count(store, w["org_id"]) == 0


def test_capability_downgrade_blocks_apply(env) -> None:
    """승인 후 verified_auto → guided 하향 → unsupported_capability."""
    store, app, settings = env
    w = _world(store)
    with TestClient(app) as c:
        ctx = _approved(store, settings, c, w, "capdown")
        with store.tx():
            store._conn.execute(
                "UPDATE capability_records SET support_level='guided', verified_at=NULL"
                " WHERE organization_id=? AND action='install'",
                (w["org_id"],),
            )
        r = _apply(c, ctx, "apply-capdown")
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "unsupported_capability"
        assert _command_count(store, w["org_id"]) == 0


def test_connector_revoked_blocks_apply(env) -> None:
    """승인 후 커넥터 철회 → connector_revoked + 쓰기 0."""
    store, app, settings = env
    w = _world(store)
    with TestClient(app) as c:
        ctx = _approved(store, settings, c, w, "revoked")
        assert store.revoke_connector(w["connector_id"]) is True
        r = _apply(c, ctx, "apply-revoked")
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "connector_revoked"
        assert _command_count(store, w["org_id"]) == 0


def test_apply_idempotent_replay_no_duplicate_commands(env) -> None:
    """IT-011/012 — 같은 Idempotency-Key 재전송은 원 응답 재생,
    commands는 정확히 1건(중복 발행 없음)."""
    store, app, settings = env
    w = _world(store)
    with TestClient(app) as c:
        ctx = _approved(store, settings, c, w, "idem")
        r1 = _apply(c, ctx, "apply-idem")
        assert r1.status_code == 202, r1.text
        r2 = _apply(c, ctx, "apply-idem")
        assert r2.status_code == 202
        assert r2.json()["commands"] == r1.json()["commands"]
        assert _command_count(store, w["org_id"]) == 1


def test_apply_version_conflict(env) -> None:
    """stale expected_version — CAS 실패 409, 쓰기 0."""
    store, app, settings = env
    w = _world(store)
    with TestClient(app) as c:
        ctx = _approved(store, settings, c, w, "ver")
        r = _apply(c, ctx, "apply-stale", expected_version=ctx["version"] - 1)
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "version_conflict"
        assert _command_count(store, w["org_id"]) == 0
