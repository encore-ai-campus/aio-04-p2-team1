"""spec 003 fix-diff 2차 회귀 — cancel stale evidence·grant revoke 범위·
authorize-write 행 잠금 (C1/H1/H2).

- C1: cancel tx 안에서 command CAS(finish_command)가 실패하면(그 사이
  results 커밋·재claim) 첫 스냅샷의 zero_writes/targets는 stale하다 —
  tx 안에서 증거를 재조회해 post-write 분류로 수렴해야 하며 cancelled는
  절대 커밋되지 않는다(FR-010).
- H1: grant revoke는 이번 tx에서 CAS 성공해 cancelled 처리한 command의
  grant로만 제한된다 — fence가 바뀐(재claim된) command의 issued grant를
  revoked로 만들면 안 된다.
- H2: authorize-write의 원자 발급 tx는 command 행을 FOR UPDATE(PG)로
  잠그고 시작해 results/cancel의 finish_command 종료 전이와 직렬화한다.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from helpers_ops import (
    _bind_targets,
    _claim,
    _headers,
    _make_world,
    _to_applying,
)

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.services.operations import (
    cancel_operation,
    transition_operation,
)
from agentcenter.store.db import Store
from agentcenter.store.util import _iso, _now


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "agentcenter.db")
    settings = Settings(
        mode="debug",
        db_path=tmp_path / "agentcenter.db",
        artifact_root=tmp_path / "artifacts",
        recovery_epoch=1,
        approval_ttl_hours=24,
        write_grant_ttl_seconds=300,
        command_lease_seconds=120,
    )
    app = create_app(store=store, settings=settings)
    yield store, app, settings
    store.close()


# ---------------------------------------------------------------------------
# store 수준 월드 — cancel 경로만 검사하므로 API 없이 구성한다.
# ---------------------------------------------------------------------------


def _make_cancel_world(store: Store, *, n: int = 2) -> dict[str, Any]:
    """org + 머신/커넥터 + applying operation + running command n개."""
    org = store.create_organization("OrgR2")
    org_id = str(org["id"])
    targets_in = []
    machine_ids = []
    connector_ids = []
    for i in range(n):
        machine = store.create_machine(org_id, f"r2-mac-{i + 1}")
        machine_id = str(machine["id"])
        machine_ids.append(machine_id)
        conn = store.create_connector(org_id, machine_id, credential_hash=f"cred-{machine_id}")
        connector_ids.append(str(conn["id"]))
        targets_in.append({"machine_id": machine_id, "status": "pending"})
    op = store.create_change_operation(
        organization_id=org_id,
        action="install",
        asset_version_id="av-1",
        plan_hash="ph-" + "c" * 60,
        created_by="user-1",
    )
    targets = store.create_operation_targets(str(op["id"]), targets_in)
    for to_status in ("scanning", "awaiting_approval", "applying"):
        op = transition_operation(store, op, to_status)
    commands = []
    for t, cid_conn in zip(targets, connector_ids, strict=True):
        cmd = store.create_command(
            organization_id=org_id,
            operation_target_id=str(t["id"]),
            connector_id=cid_conn,
            action="install",
            payload_hash="ph",
        )
        claimed = store.claim_command(str(cmd["id"]), owner=f"worker-{len(commands)}")
        assert claimed is not None
        commands.append(claimed)
    return {
        "org_id": org_id,
        "operation": op,
        "targets": targets,
        "commands": commands,
    }


def _issued_grant(store: Store, w: dict, cmd: dict, step: str) -> dict[str, Any]:
    row = store.create_write_authorization(
        organization_id=w["org_id"],
        command_id=str(cmd["id"]),
        step_key=step,
        state="issued",
    )
    assert row is not None
    return row


# ---------------------------------------------------------------------------
# C1 — CAS 실패 command의 stale evidence로 cancelled 커밋 금지
# ---------------------------------------------------------------------------


def test_cancel_rereads_evidence_on_command_cas_failure(env, monkeypatch) -> None:
    """cancel tx 도중 command A의 results 커밋을 재현 — CAS 실패를
    집계하지 않던 결함이면 stale zero_writes로 cancelled가 커밋된다.
    수정 후에는 재조회한 증거(target failed·command completed)로
    post-write 분류(partial)로 수렴한다."""
    store, _app, _settings = env
    w = _make_cancel_world(store, n=2)
    cmd_a, cmd_b = w["commands"]
    target_a = w["targets"][0]

    real_finish = store.finish_command
    raced = {"done": False}

    def racing_finish(command_id, *, fencing_token, status, result_ref=""):
        if command_id == str(cmd_a["id"]) and status == "cancelled" and not raced["done"]:
            raced["done"] = True
            # 동시 results 커밋 재현 — target failed + command completed를
            # 같은 tx 안에서 먼저 반영한 뒤 cancel의 CAS는 실패한다.
            store.update_operation_target_status(
                str(target_a["id"]), status="failed", result={"phase": "apply"}
            )
            assert real_finish(
                command_id,
                fencing_token=fencing_token,
                status="completed",
                result_ref='{"end_status":"completed"}',
            )
            return False
        return real_finish(
            command_id,
            fencing_token=fencing_token,
            status=status,
            result_ref=result_ref,
        )

    monkeypatch.setattr(store, "finish_command", racing_finish)

    result = cancel_operation(
        store,
        organization_id=w["org_id"],
        operation_id=str(w["operation"]["id"]),
        actor_id="tester",
    )

    # cancelled가 아니다 — command A는 completed, target A는 failed,
    # target B는 미보고 → partial 분류.
    assert result["classification"] == "partial"
    assert result["operation"]["status"] == "partial"
    assert result["commands_cancelled"] == 1
    fresh_a = store.get_command(str(cmd_a["id"]))
    fresh_b = store.get_command(str(cmd_b["id"]))
    assert fresh_a is not None and fresh_a["status"] == "completed"
    assert fresh_b is not None and fresh_b["status"] == "cancelled"
    fresh_target_a = store.get_operation_target(str(target_a["id"]))
    assert fresh_target_a is not None
    assert str(fresh_target_a["status"]) == "failed"


def test_cancel_cas_failure_still_zero_writes_allows_cancelled(env, monkeypatch) -> None:
    """CAS 실패 후 재조회해도 쓰기 증거가 0이면 cancelled 허용 — 단
    재claim된 command는 건드리지 않고 살아 있는다."""
    store, _app, _settings = env
    w = _make_cancel_world(store, n=2)
    cmd_a, cmd_b = w["commands"]

    real_finish = store.finish_command
    raced = {"done": False}

    def racing_finish(command_id, *, fencing_token, status, result_ref=""):
        if command_id == str(cmd_a["id"]) and status == "cancelled" and not raced["done"]:
            raced["done"] = True
            # lease 만료 후 재claim — fence가 올라가고 command는 running 유지.
            past = _iso(_now() - timedelta(seconds=1)) or ""
            store._conn.execute(
                "UPDATE commands SET lease_until=? WHERE id=?",
                (past, str(cmd_a["id"])),
            )
            reclaimed = store.claim_command(str(cmd_a["id"]), owner="reclaimer")
            assert reclaimed is not None
            assert int(reclaimed["fencing_token"]) == int(cmd_a["fencing_token"]) + 1
        return real_finish(
            command_id,
            fencing_token=fencing_token,
            status=status,
            result_ref=result_ref,
        )

    monkeypatch.setattr(store, "finish_command", racing_finish)

    result = cancel_operation(
        store,
        organization_id=w["org_id"],
        operation_id=str(w["operation"]["id"]),
        actor_id="tester",
    )

    # 재조회 증거: grant 없음·reported target 없음·completed command 없음
    # → 여전히 쓰기 0건 → cancelled 허용. command A는 새 fence로 생존.
    assert result["classification"] == "cancelled"
    assert result["operation"]["status"] == "cancelled"
    fresh_a = store.get_command(str(cmd_a["id"]))
    fresh_b = store.get_command(str(cmd_b["id"]))
    assert fresh_a is not None and fresh_a["status"] == "running"
    assert fresh_b is not None and fresh_b["status"] == "cancelled"


# ---------------------------------------------------------------------------
# H1 — revoke 범위: CAS 성공 command의 grant만 revoked
# ---------------------------------------------------------------------------


def test_cancel_revokes_only_reclaimed_command_grants(env, monkeypatch) -> None:
    """command A가 재claim(fence 변경)돼 CAS 실패하면 그 command의 issued
    grant는 revoke되지 않는다 — 새 fence의 정상 grant를 revoked로 만들면
    안 된다. CAS 성공한 command B의 grant만 revoked."""
    store, _app, _settings = env
    w = _make_cancel_world(store, n=2)
    cmd_a, cmd_b = w["commands"]
    grant_a = _issued_grant(store, w, cmd_a, "step-a")
    grant_b = _issued_grant(store, w, cmd_b, "step-b")

    real_finish = store.finish_command
    raced = {"done": False}

    def racing_finish(command_id, *, fencing_token, status, result_ref=""):
        if command_id == str(cmd_a["id"]) and status == "cancelled" and not raced["done"]:
            raced["done"] = True
            # 재claim — lease 만료 후 claim이 fence를 올린다. 이후 cancel의
            # fence CAS는 자연스럽게 실패한다(rowcount=0).
            past = _iso(_now() - timedelta(seconds=1)) or ""
            store._conn.execute(
                "UPDATE commands SET lease_until=? WHERE id=?",
                (past, str(cmd_a["id"])),
            )
            reclaimed = store.claim_command(str(cmd_a["id"]), owner="reclaimer")
            assert reclaimed is not None
        return real_finish(
            command_id,
            fencing_token=fencing_token,
            status=status,
            result_ref=result_ref,
        )

    monkeypatch.setattr(store, "finish_command", racing_finish)

    result = cancel_operation(
        store,
        organization_id=w["org_id"],
        operation_id=str(w["operation"]["id"]),
        actor_id="tester",
    )

    # grant_a는 CAS 실패 command의 것 — issued 유지. grant_b만 revoked.
    fresh_a = store.get_write_authorization(str(grant_a["id"]))
    fresh_b = store.get_write_authorization(str(grant_b["id"]))
    assert fresh_a is not None and str(fresh_a["state"]) == "issued"
    assert fresh_b is not None and str(fresh_b["state"]) == "revoked"
    # grant 증거가 있으므로 cancelled가 아니라 post-write 분류로 수렴.
    assert result["classification"] != "cancelled"
    assert result["operation"]["status"] == "rollback_pending"


# ---------------------------------------------------------------------------
# H2 — authorize-write tx 진입 시 command FOR UPDATE 잠금
# ---------------------------------------------------------------------------


def test_authorize_write_locks_command_for_update(env, monkeypatch) -> None:
    """authorize-write의 원자 발급 tx는 get_command_for_update로 command
    행을 잠그고 시작한다 — finish_command의 terminal UPDATE와 직렬화돼
    commit 전 창에 grant가 발급되지 않게 한다."""
    store, app, settings = env
    w = _make_world(store, n_machines=1)
    with TestClient(app) as c:
        world = _to_applying(c, store, settings, w, key="h2")
        op_id = world["operation_id"]
        _bind_targets(store, w, op_id)
        claim = _claim(c, w, 0)
        cmd_id = w["targets_by_machine"][0]["command_id"]

        calls: list[str] = []
        real_for_update = store.get_command_for_update

        def spy_for_update(command_id: str):
            calls.append(command_id)
            return real_for_update(command_id)

        monkeypatch.setattr(store, "get_command_for_update", spy_for_update)

        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        target = w["targets_by_machine"][0]["target"]
        r = c.post(
            f"/api/v1/commands/{cmd_id}/authorize-write",
            json={
                "fencing_token": claim["fencing_token"],
                "plan_hash": op["plan_hash"],
                "purpose": "apply",
                "step_key": "install",
                "expected_configuration_hash": str(target["expected_configuration_hash"]),
                "recovery_epoch": 1,
            },
            headers={"Authorization": f"Bearer {w['connector_plains'][0]}"},
        )
        assert r.status_code == 200, r.text
        # tx 안에서 command 행 잠금 조회가 실제로 일어났다.
        assert calls == [cmd_id]


def test_authorize_write_rejects_finished_command(env) -> None:
    """command가 이미 terminal이면 authorize-write는 grant를 발급하지
    않는다 — 잠금 후 재조회한 최신 상태가 stale_fence로 수렴."""
    store, app, settings = env
    w = _make_world(store, n_machines=1)
    with TestClient(app) as c:
        world = _to_applying(c, store, settings, w, key="h2b")
        op_id = world["operation_id"]
        _bind_targets(store, w, op_id)
        claim = _claim(c, w, 0)
        cmd_id = w["targets_by_machine"][0]["command_id"]

        # results 커밋 없이 command만 종료시킨다(fence CAS 경로와 동일).
        finished = store.finish_command(
            cmd_id,
            fencing_token=int(claim["fencing_token"]),
            status="completed",
            result_ref='{"end_status":"completed"}',
        )
        assert finished is True

        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        target = w["targets_by_machine"][0]["target"]
        r = c.post(
            f"/api/v1/commands/{cmd_id}/authorize-write",
            json={
                "fencing_token": claim["fencing_token"],
                "plan_hash": op["plan_hash"],
                "purpose": "apply",
                "step_key": "install",
                "expected_configuration_hash": str(target["expected_configuration_hash"]),
                "recovery_epoch": 1,
            },
            headers={"Authorization": f"Bearer {w['connector_plains'][0]}"},
        )
        assert r.status_code == 409, r.text
        assert store.list_for_command(w["org_id"], cmd_id) == []
