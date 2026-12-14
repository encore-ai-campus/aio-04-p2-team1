"""spec 003 foundation 단위 테스트 — 승인·명령·쓰기 권한 원장 + config + capability gate.

- approvals: CRUD·decision CAS(pending 1회 전이)·expire_stale_approvals.
- commands: CRUD·(connector_id,operation_target_id) UNIQUE·claim 원자성
  (lease 유효 중 재claim 불가, 만료 후 재claim 시 fence 증가)·finish CAS.
- command_write_authorizations: CRUD·(command_id,step_key) UNIQUE·state CAS.
- config: recovery_epoch/write_grant_ttl/approval_ttl/command_lease 기본값.
- adapters.capability: verified_auto+evidence만 허용, 나머지 deny-by-default.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agentcenter.adapters.capability import capability_allows_write
from agentcenter.config import Settings
from agentcenter.store.db import Store


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "spec003.db")
    yield s
    s.close()


def _past_iso() -> str:
    return (datetime.now(UTC) - timedelta(hours=1)).isoformat()


def _future_iso() -> str:
    return (datetime.now(UTC) + timedelta(hours=1)).isoformat()


# ---------- approvals ----------


def test_approval_crud_and_decision_cas(store: Store) -> None:
    op = store.create_change_operation(organization_id="org1", action="install")
    ap = store.create_approval(
        organization_id="org1",
        operation_id=str(op["id"]),
        purpose="apply",
        plan_hash="ph-1",
        expected_version=1,
        requested_by="user-1",
        expires_at=_future_iso(),
        scope_snapshot={"machines": ["m1"]},
    )
    assert ap["decision"] == "pending"
    assert ap["decided_at"] is None
    assert ap["scope_snapshot"] == '{"machines": ["m1"]}'

    got = store.get_approval(str(ap["id"]))
    assert got is not None and got["operation_id"] == op["id"]

    # 조직 필터 목록
    listed = store.list_approvals("org1", operation_id=str(op["id"]))
    assert [a["id"] for a in listed] == [ap["id"]]
    assert store.list_approvals("org2") == []

    # 결정 CAS — pending에서 approved 1회만 전이
    decided = store.update_approval_decision(
        str(ap["id"]), decision="approved", decided_by="approver-1"
    )
    assert decided is not None
    assert decided["decision"] == "approved"
    assert decided["decided_by"] == "approver-1"
    assert decided["decided_at"] is not None

    # 이미 결정된 행은 pending 기대 CAS로 재전이 불가
    assert (
        store.update_approval_decision(str(ap["id"]), decision="rejected") is None
    )
    # approved→invalidated는 유효 전이(07 §6 — 계획 변경 시 승인 무효화).
    # expected_decision이 현재 상태와 일치해야 전이된다.
    inv = store.update_approval_decision(
        str(ap["id"]), decision="invalidated", expected_decision="approved"
    )
    assert inv is not None and inv["decision"] == "invalidated"
    # invalidated 이후 pending 기대 CAS는 실패 — 허용 전이 열거는 서비스 책임
    assert (
        store.update_approval_decision(str(ap["id"]), decision="approved") is None
    )


def test_expire_stale_approvals(store: Store) -> None:
    op = store.create_change_operation(organization_id="org1", action="install")
    stale = store.create_approval(
        organization_id="org1",
        operation_id=str(op["id"]),
        expires_at=_past_iso(),
    )
    fresh = store.create_approval(
        organization_id="org1",
        operation_id=str(op["id"]),
        expires_at=_future_iso(),
    )
    no_expiry = store.create_approval(
        organization_id="org1", operation_id=str(op["id"])
    )

    n = store.expire_stale_approvals(organization_id="org1")
    assert n == 1
    assert store.get_approval(str(stale["id"]))["decision"] == "expired"
    assert store.get_approval(str(fresh["id"]))["decision"] == "pending"
    assert store.get_approval(str(no_expiry["id"]))["decision"] == "pending"


# ---------- commands ----------


def _make_command(store: Store, **overrides) -> dict:
    fields = {
        "organization_id": "org1",
        "operation_target_id": "target-1",
        "connector_id": "conn-1",
        "action": "install",
        "payload_hash": "sha256:abc",
        "recovery_epoch": 1,
    }
    fields.update(overrides)
    return store.create_command(**fields)


def test_command_crud_and_unique(store: Store) -> None:
    cmd = _make_command(store)
    assert cmd["status"] == "queued"
    assert cmd["fencing_token"] == 0
    assert cmd["lease_owner"] is None

    got = store.get_command(str(cmd["id"]))
    assert got is not None and got["action"] == "install"

    # 조직+커넥터 폴링 목록
    listed = store.list_commands_for_connector("org1", "conn-1")
    assert [c["id"] for c in listed] == [cmd["id"]]
    assert store.list_commands_for_connector("org2", "conn-1") == []
    assert store.list_commands_for_connector("org1", "conn-1", status="completed") == []

    by_target = store.get_command_by_target("org1", "target-1")
    assert by_target is not None and by_target["id"] == cmd["id"]

    # (connector_id, operation_target_id) UNIQUE — 같은 대상 재발행 차단
    with pytest.raises(store._integrity_errors):
        _make_command(store)
    # 다른 connector·대상이면 허용
    other = _make_command(store, operation_target_id="target-2")
    assert other["id"] != cmd["id"]


def test_command_claim_atomic_and_fence(store: Store) -> None:
    cmd = _make_command(store)
    claimed = store.claim_command(str(cmd["id"]), connector_id="conn-1", owner="w1")
    assert claimed is not None
    assert claimed["status"] == "running"
    assert claimed["fencing_token"] == 1
    assert claimed["lease_owner"] == "w1"
    assert claimed["lease_until"] is not None

    # lease 유효 중 재claim 불가 — 두 번째 claim은 None
    assert store.claim_command(str(cmd["id"])) is None

    # connector 불일치 claim도 차단
    cmd2 = _make_command(store, operation_target_id="t2", connector_id="conn-2")
    assert store.claim_command(str(cmd2["id"]), connector_id="conn-1") is None
    assert store.claim_command(str(cmd2["id"]), connector_id="conn-2") is not None

    # 잘못된 fence로 종료 불가, 올바른 fence로 completed
    assert not store.finish_command(str(cmd["id"]), fencing_token=99, status="completed")
    assert store.finish_command(
        str(cmd["id"]), fencing_token=1, status="completed", result_ref="res-1"
    )
    done = store.get_command(str(cmd["id"]))
    assert done is not None
    assert done["status"] == "completed"
    assert done["result_ref"] == "res-1"
    assert done["lease_owner"] is None


def test_command_claim_expired_lease_reclaims(store: Store) -> None:
    cmd = _make_command(store)
    c1 = store.claim_command(str(cmd["id"]), lease_seconds=60)
    assert c1 is not None and c1["fencing_token"] == 1

    # lease_until을 과거로 당겨 만료 시뮬레이션 — running 상태 그대로
    # 재claim 가능해야 한다(별도 스위퍼 없이 claim 경로에서 회수).
    with store.tx() as conn:
        conn.execute("UPDATE commands SET lease_until=? WHERE id=?", (_past_iso(), cmd["id"]))

    c2 = store.claim_command(str(cmd["id"]), owner="w2")
    assert c2 is not None
    assert c2["fencing_token"] == 2  # fence 단조 증가
    assert c2["lease_owner"] == "w2"

    # stale fence(1)는 무효 — 새 fence(2)만 종료 가능
    assert not store.finish_command(str(cmd["id"]), fencing_token=1, status="failed")
    assert store.finish_command(str(cmd["id"]), fencing_token=2, status="failed")


def test_finish_command_rejects_invalid_state(store: Store) -> None:
    cmd = _make_command(store)
    store.claim_command(str(cmd["id"]))
    with pytest.raises(ValueError):
        store.finish_command(str(cmd["id"]), fencing_token=1, status="running")


# ---------- command_write_authorizations ----------


def _claimed_command(store: Store) -> dict:
    cmd = _make_command(store)
    claimed = store.claim_command(str(cmd["id"]))
    assert claimed is not None
    return claimed


def test_write_authorization_crud_and_unique(store: Store) -> None:
    cmd = _claimed_command(store)
    grant = store.create_write_authorization(
        organization_id="org1",
        command_id=str(cmd["id"]),
        step_key="write:config",
        purpose="apply",
        plan_hash="ph-1",
        configuration_hash="cfg-1",
        fencing_token=int(cmd["fencing_token"]),
        recovery_epoch=1,
        expires_at=_future_iso(),
    )
    assert grant["state"] == "issued"

    got = store.get_write_authorization(str(grant["id"]))
    assert got is not None and got["step_key"] == "write:config"
    by_step = store.get_write_authorization_by_step(str(cmd["id"]), "write:config")
    assert by_step is not None and by_step["id"] == grant["id"]

    listed = store.list_for_command("org1", str(cmd["id"]))
    assert [g["id"] for g in listed] == [grant["id"]]
    assert store.list_for_command("org2", str(cmd["id"])) == []

    # (command_id, step_key) UNIQUE — 완료 단계 재발급 차단
    with pytest.raises(store._integrity_errors):
        store.create_write_authorization(
            organization_id="org1",
            command_id=str(cmd["id"]),
            step_key="write:config",
        )
    # 다른 step_key는 허용
    g2 = store.create_write_authorization(
        organization_id="org1", command_id=str(cmd["id"]), step_key="verify"
    )
    assert g2["id"] != grant["id"]
    assert len(store.list_for_command("org1", str(cmd["id"]))) == 2


def test_write_authorization_state_cas(store: Store) -> None:
    cmd = _claimed_command(store)
    grant = store.create_write_authorization(
        organization_id="org1",
        command_id=str(cmd["id"]),
        step_key="s1",
        fencing_token=int(cmd["fencing_token"]),
    )

    # issued → consumed CAS
    moved = store.update_write_authorization_state(
        str(grant["id"]), expected_state="issued", state="consumed"
    )
    assert moved is not None and moved["state"] == "consumed"

    # 이미 consumed — issued 기대 CAS는 실패
    assert (
        store.update_write_authorization_state(
            str(grant["id"]), expected_state="issued", state="completed"
        )
        is None
    )
    # consumed → completed + result_ref 기록
    done = store.update_write_authorization_state(
        str(grant["id"]),
        expected_state="consumed",
        state="completed",
        result_ref="artifact-1",
    )
    assert done is not None
    assert done["state"] == "completed"
    assert done["result_ref"] == "artifact-1"


# ---------- config ----------


def test_settings_spec003_defaults(tmp_path: Path) -> None:
    s = Settings(
        mode="debug",
        db_path=tmp_path / "c.db",
        artifact_root=tmp_path / "artifacts",
    )
    assert s.recovery_epoch == 1
    assert s.write_grant_ttl_seconds == 300
    assert s.approval_ttl_hours == 24
    assert s.command_lease_seconds == 120


# ---------- capability gate ----------


def _cap(store: Store, org: str = "org1", **overrides) -> dict:
    fields = {
        "organization_id": org,
        "client_family": "claude-desktop",
        "action": "install",
        "support_level": "verified_auto",
        "version_range": "",
        "os": "",
        "asset_type": "",
        "evidence_ref": "ev-1",
        "verified": True,
    }
    fields.update(overrides)
    return store.upsert_capability_record(**fields)


def _allows(store: Store, **overrides):
    kwargs = {
        "client": "claude-desktop",
        "version": "1.2.3",
        "os_name": "macos",
        "asset_type": "plugin",
        "action": "install",
    }
    kwargs.update(overrides)
    return capability_allows_write(store, "org1", **kwargs)


def test_capability_gate_verified_auto_allowed(store: Store) -> None:
    _cap(store)
    allowed, reason = _allows(store)
    assert allowed is True
    assert reason == "verified_auto"


def test_capability_gate_no_record_denied(store: Store) -> None:
    allowed, reason = _allows(store)
    assert allowed is False
    assert reason == "no_record"


@pytest.mark.parametrize(
    "level", ["guided", "manual", "investigating", "unsupported"]
)
def test_capability_gate_unverified_levels_denied(store: Store, level: str) -> None:
    _cap(store, support_level=level)
    allowed, reason = _allows(store)
    assert allowed is False
    assert reason == f"not_verified:{level}"


def test_capability_gate_missing_evidence_denied(store: Store) -> None:
    _cap(store, evidence_ref="")
    allowed, reason = _allows(store)
    assert allowed is False
    assert reason == "missing_evidence"


def test_capability_gate_org_overrides_global(store: Store) -> None:
    # 전역은 verified_auto, 조직 override는 manual → 조직 판정 우선
    _cap(store, organization_id="", support_level="verified_auto", evidence_ref="ev-g")
    _cap(store, organization_id="org1", support_level="manual")
    allowed, reason = _allows(store)
    assert allowed is False
    assert reason == "not_verified:manual"


def test_capability_gate_version_range_matching(store: Store) -> None:
    _cap(store, version_range=">=1.0,<2.0")
    assert _allows(store, version="1.5.0")[0] is True
    assert _allows(store, version="2.0.0")[0] is False  # 범위 밖 → no_record


def test_capability_gate_field_mismatch_denied(store: Store) -> None:
    _cap(store, os="windows")
    # 레코드 os=windows만 — macos 요청은 매칭 없음
    allowed, reason = _allows(store, os_name="macos")
    assert allowed is False
    assert reason == "no_record"
    # windows 요청은 허용
    assert _allows(store, os_name="windows")[0] is True
