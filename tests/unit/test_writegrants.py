"""authorize-write grant 발급 규칙 단위 테스트 (FR-007, 06_API §4.2).

- 정상 발급: {grant_id, write_grant, expires_at} + TTL=write_grant_ttl_seconds.
  원장에는 grant 원문이 아니라 SHA-256 참조만 저장된다.
- 완료 단계 재발급 409(conflict), 미실행 재발급은 전체 재검증+CAS.
- epoch 불일치·configuration drift·plan_hash 불일치·stale fence·
  lease 만료·승인 만료·capability 미검증 각각 거부.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from agentcenter.config import Settings
from agentcenter.services.operations import transition_operation
from agentcenter.services.writegrants import WriteGrantError, authorize_write
from agentcenter.store.db import Store


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "writegrants.db")
    yield s
    s.close()


@pytest.fixture()
def settings() -> Settings:
    return Settings(
        mode="debug",
        recovery_epoch=1,
        write_grant_ttl_seconds=60,
        command_lease_seconds=120,
        approval_ttl_hours=24,
    )


def _future_iso(hours: int = 24) -> str:
    return (datetime.now(UTC) + timedelta(hours=hours)).isoformat()


def _world(store: Store, settings: Settings, *, action: str = "install") -> dict:
    org = store.create_organization("OrgWG")
    org_id = str(org["id"])
    machine = store.create_machine(org_id, "mac-1")
    machine_id = str(machine["id"])
    snap = store.create_inventory_snapshot(
        organization_id=org_id, machine_id=machine_id, configuration_hash="cfg-1"
    )
    source = store.create_source(organization_id=org_id, source_url="https://example.com")
    asset = store.create_asset(
        organization_id=org_id, source_id=str(source["id"]), name="tool", asset_type="skill"
    )
    version = store.create_asset_version(
        asset_id=str(asset["id"]), source_ref="v1", content_hash="ch-1"
    )
    op = store.create_change_operation(
        organization_id=org_id,
        action=action,
        asset_version_id=str(version["id"]),
        plan_hash="ph-" + "b" * 60,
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
    conn = store.create_connector(org_id, machine_id, "hash-" + "c" * 40)
    command = store.create_command(
        organization_id=org_id,
        operation_target_id=str(targets[0]["id"]),
        connector_id=str(conn["id"]),
        action=action,
        payload_hash="ph",
        recovery_epoch=1,
    )
    claimed = store.claim_command(
        str(command["id"]),
        organization_id=org_id,
        connector_id=str(conn["id"]),
        owner="connector:test",
        lease_seconds=120,
    )
    assert claimed is not None
    return {
        "org_id": org_id,
        "operation": op,
        "target": targets[0],
        "connector": conn,
        "command": claimed,
        "command_id": str(command["id"]),
    }


def _body(w: dict, **overrides) -> dict:
    body = {
        "fencing_token": int(w["command"]["fencing_token"]),
        "plan_hash": str(w["operation"]["plan_hash"]),
        "purpose": "apply",
        "step_key": "install",
        "expected_configuration_hash": "cfg-1",
        "recovery_epoch": 1,
    }
    body.update(overrides)
    return body


def _authorize(store, settings, w, **overrides):
    return authorize_write(
        store,
        settings,
        command_id=w["command_id"],
        organization_id=w["org_id"],
        caller_connector_id=str(w["connector"]["id"]),
        body=_body(w, **overrides),
    )


def test_grant_issued_with_ttl_and_no_raw_grant_in_ledger(store, settings) -> None:
    w = _world(store, settings)
    before = datetime.now(UTC)
    res = _authorize(store, settings, w)
    after = datetime.now(UTC)
    assert res["write_grant"]
    assert res["grant_id"]
    assert res["step_key"] == "install"
    assert res["reissued"] is False
    exp = datetime.fromisoformat(res["expires_at"])
    # TTL=60s — 발급 시각 + 60초 안에 들어와야 한다.
    assert before + timedelta(seconds=55) <= exp <= after + timedelta(seconds=65)
    row = store.get_write_authorization(res["grant_id"])
    assert row is not None
    assert row["state"] == "issued"
    assert row["fencing_token"] == int(w["command"]["fencing_token"])
    assert row["recovery_epoch"] == 1
    # 원장에는 grant 원문이 없다 — 해시 참조만.
    assert res["write_grant"] not in str(row.get("result_ref") or "")
    ref = json.loads(str(row.get("result_ref") or "{}"))
    assert ref["grant_sha256"]
    assert ref["fencing_token"] == int(w["command"]["fencing_token"])


def test_completed_step_reissue_denied(store, settings) -> None:
    w = _world(store, settings)
    res = _authorize(store, settings, w)
    # 결과 반영으로 grant를 completed로 전이시킨다.
    store.update_write_authorization_state(
        res["grant_id"], expected_state="issued", state="completed"
    )
    with pytest.raises(WriteGrantError) as ei:
        _authorize(store, settings, w)
    assert ei.value.reason == "conflict"


def test_unexecuted_step_reissue_revalidates_and_rotates_grant(store, settings) -> None:
    w = _world(store, settings)
    first = _authorize(store, settings, w)
    second = _authorize(store, settings, w)
    assert second["reissued"] is True
    assert second["grant_id"] == first["grant_id"]  # 같은 단계 원장 행
    assert second["write_grant"] != first["write_grant"]  # 새 grant 값
    assert second["expires_at"] == first["expires_at"]  # TTL은 최초 발급 계승
    # 재발급도 전체 재검증을 거친다 — 잘못된 fence는 여전히 거부.
    with pytest.raises(WriteGrantError) as ei:
        _authorize(store, settings, w, fencing_token=999)
    assert ei.value.reason == "stale_fence"


def test_epoch_mismatch_denied(store, settings) -> None:
    w = _world(store, settings)
    with pytest.raises(WriteGrantError) as ei:
        _authorize(store, settings, w, recovery_epoch=99)
    assert ei.value.reason == "recovery_epoch_mismatch"
    # command epoch 자체가 다르면 settings와 무관하게 거부.
    with store.tx() as c:
        c.execute("UPDATE commands SET recovery_epoch=7 WHERE id=?", (w["command_id"],))
    with pytest.raises(WriteGrantError) as ei2:
        _authorize(store, settings, w)
    assert ei2.value.reason == "recovery_epoch_mismatch"


def test_configuration_drift_and_plan_hash_denied(store, settings) -> None:
    w = _world(store, settings)
    with pytest.raises(WriteGrantError) as ei:
        _authorize(store, settings, w, expected_configuration_hash="cfg-DRIFT")
    assert ei.value.reason == "configuration_drift"
    with pytest.raises(WriteGrantError) as ei2:
        _authorize(store, settings, w, plan_hash="0" * 64)
    assert ei2.value.reason == "plan_hash_mismatch"


def test_stale_fence_and_lease_expiry_denied(store, settings) -> None:
    w = _world(store, settings)
    with pytest.raises(WriteGrantError) as ei:
        _authorize(store, settings, w, fencing_token=int(w["command"]["fencing_token"]) + 1)
    assert ei.value.reason == "stale_fence"
    # lease 만료 → stale_fence (재claim 필요)
    with store.tx() as c:
        c.execute(
            "UPDATE commands SET lease_until=? WHERE id=?",
            ("2000-01-01T00:00:00+00:00", w["command_id"]),
        )
    with pytest.raises(WriteGrantError) as ei2:
        _authorize(store, settings, w)
    assert ei2.value.reason == "stale_fence"


def test_approval_expired_denied(store, settings) -> None:
    w = _world(store, settings)
    # approved 승인의 expires_at을 과거로 — 승인 만료는 grant를 막는다.
    with store.tx() as c:
        c.execute(
            "UPDATE approvals SET expires_at=? WHERE operation_id=?",
            ("2000-01-01T00:00:00+00:00", str(w["operation"]["id"])),
        )
    with pytest.raises(WriteGrantError) as ei:
        _authorize(store, settings, w)
    assert ei.value.reason == "approval_expired"


def test_capability_unverified_denied(store, settings) -> None:
    w = _world(store, settings)
    # verified_auto 레코드를 supported 수준으로 낮춘다 — 재검증에서 차단.
    store.upsert_capability_record(
        organization_id=w["org_id"],
        client_family="",
        action="install",
        support_level="guided",
        verified=False,
    )
    with pytest.raises(WriteGrantError) as ei:
        _authorize(store, settings, w)
    assert ei.value.reason == "unsupported_capability"


def test_operation_not_writable_denied(store, settings) -> None:
    w = _world(store, settings)
    # applying→verifying은 허용 — verifying도 writable. completed로 내리면 거부.
    op = transition_operation(store, w["operation"], "verifying")
    res = _authorize(store, settings, w)
    assert res["grant_id"]
    # verifying→completed 후에는 새 grant 불가 — operation 상태 재검사.
    transition_operation(store, op, "completed")
    with pytest.raises(WriteGrantError) as ei:
        _authorize(store, settings, w, step_key="other-step")
    assert ei.value.reason == "conflict"


def test_connector_ownership_enforced(store, settings) -> None:
    w = _world(store, settings)
    other = store.create_connector(w["org_id"], "mac-9", "hash-" + "d" * 40)
    with pytest.raises(WriteGrantError) as ei:
        authorize_write(
            store,
            settings,
            command_id=w["command_id"],
            organization_id=w["org_id"],
            caller_connector_id=str(other["id"]),
            body=_body(w),
        )
    assert ei.value.reason == "not_found"
    # 조직 멤버 호출(caller_connector_id="")은 조직 스코프만 검사한다.
    res = authorize_write(
        store,
        settings,
        command_id=w["command_id"],
        organization_id=w["org_id"],
        caller_connector_id="",
        body=_body(w),
    )
    assert res["grant_id"]


def test_revoked_connector_denied(store, settings) -> None:
    w = _world(store, settings)
    store.revoke_connector(str(w["connector"]["id"]))
    with pytest.raises(WriteGrantError) as ei:
        _authorize(store, settings, w)
    assert ei.value.reason == "connector_revoked"
