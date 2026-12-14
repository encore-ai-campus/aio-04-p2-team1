"""spec 003 US2 통합 테스트 — IT-023 recovery epoch (10_통합_test_cases,
FR-013, 06 §4.1).

recovery_epoch가 올라가면 과거 세대의 승인·command·grant·결과는 모두
차단되고 외부 쓰기는 0회다:

- epoch=1로 발행된 queued/running command는 epoch=2에서 claim·
  authorize-write·results가 409 — 쓰기 grant·결과 기록 없음.
- connector.recovery_epoch가 현재 epoch와 다르면 apply dispatch가
  recovery_epoch_mismatch로 차단.
- epoch=1로 만든 rollback 계획은 epoch=2에서 execute가
  recovery_epoch_mismatch — 재prepare를 요구한다.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from helpers_ops import (
    _approve,
    _bind_targets,
    _claim,
    _headers,
    _make_world,
    _post,
    _results_body,
    _to_applying,
    _to_awaiting_approval,
)
from test_rollback_flow import (
    _approve_rollback,
    _count_rollback_commands,
    _partial_world,
)

from agentcenter.api.app import create_app
from agentcenter.config import Settings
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
    yield store, app, settings
    store.close()


def _set_epoch(settings: Settings, epoch: int) -> None:
    settings.recovery_epoch = epoch


def test_it023_epoch_bump_blocks_old_commands(env) -> None:
    """epoch=1 command는 epoch=2에서 claim/grant/results 전부 차단 —
    외부 쓰기 0회."""
    store, app, settings = env
    w = _make_world(store, n_machines=2)
    with TestClient(app) as c:
        world = _to_applying(c, store, settings, w, key="it23")
        op_id = world["operation_id"]
        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        _bind_targets(store, w, op_id)

        # machine0 command claim → running (epoch=1).
        claim = _claim(c, w, 0)
        cmd0 = w["targets_by_machine"][0]["command_id"]
        cmd1 = w["targets_by_machine"][1]["command_id"]

        # epoch 상승 — 과거 세대 command는 더 이상 유효하지 않다.
        _set_epoch(settings, 2)

        # 두 번째 queued command도 claim 불가.
        r_claim = c.post(
            f"/api/v1/commands/{cmd1}/claim",
            json={},
            headers={
                "Authorization": f"Bearer {w['connector_plains'][1]}"
            },
        )
        assert r_claim.status_code == 409, r_claim.text

        # 실행 중 command의 authorize-write도 epoch 불일치로 차단.
        target0 = w["targets_by_machine"][0]["target"]
        r_grant = c.post(
            f"/api/v1/commands/{cmd0}/authorize-write",
            json={
                "fencing_token": claim["fencing_token"],
                "plan_hash": op["plan_hash"],
                "purpose": "apply",
                "step_key": "install",
                "expected_configuration_hash": str(
                    target0["expected_configuration_hash"]
                ),
                "recovery_epoch": 1,
            },
            headers={
                "Authorization": f"Bearer {w['connector_plains'][0]}"
            },
        )
        assert r_grant.status_code == 409, r_grant.text
        assert r_grant.json()["error"]["code"] == "recovery_epoch_mismatch"

        # results 제출도 차단 — grant 없이도 epoch가 먼저 걸린다.
        body = _results_body(claim, verified=True, after_hash="cfg-x")
        r_res = c.post(
            f"/api/v1/commands/{cmd0}/results",
            json=body,
            headers={
                "Authorization": f"Bearer {w['connector_plains'][0]}",
                "Idempotency-Key": "it23-res",
            },
        )
        assert r_res.status_code == 409, r_res.text
        assert r_res.json()["error"]["code"] == "recovery_epoch_mismatch"

        # 외부 쓰기 0회 — grant 원장에 행이 없고 command는 running 유지.
        assert store.list_for_command(w["org_id"], cmd0, limit=10) == []
        fresh = store.get_command(cmd0)
        assert fresh is not None and fresh["status"] == "running"
        fresh1 = store.get_command(cmd1)
        assert fresh1 is not None and fresh1["status"] == "queued"


def test_it023_epoch_bump_blocks_apply_dispatch(env) -> None:
    """connector.recovery_epoch가 현재 epoch와 다르면 apply dispatch가
    recovery_epoch_mismatch — 승인·command 발행 없음."""
    store, app, settings = env
    w = _make_world(store, n_machines=1)
    # connector에 epoch=1 기록 — settings가 2로 오르면 불일치.
    for cid in w["connector_ids"]:
        store._conn.execute(
            "UPDATE connectors SET recovery_epoch = '1' WHERE id = ?", (cid,)
        )
    store._conn.commit()
    with TestClient(app) as c:
        world = _to_awaiting_approval(c, store, settings, w, key="it23d")
        op_id = world["operation_id"]
        approval = _approve(c, op_id, key="it23d")
        _set_epoch(settings, 2)
        r = _post(
            c,
            f"/api/v1/operations/{op_id}/apply",
            {
                "expected_version": approval["expected_version"],
                "approval_id": approval["id"],
            },
            "it23d-apply",
        )
        assert r.status_code == 409, r.text
        assert r.json()["error"]["code"] == "recovery_epoch_mismatch"
        # command 발행 0 — operation은 awaiting_approval 유지.
        targets = store.list_operation_targets(
            w["org_id"], operation_id=op_id, limit=10
        )
        for t in targets:
            assert store.get_command_by_target(w["org_id"], str(t["id"])) is None


def test_it023_epoch_bump_blocks_rollback_execute(env) -> None:
    """epoch=1로 준비된 rollback 계획은 epoch=2에서 execute가
    recovery_epoch_mismatch — 복원 command 0회, 재prepare 요구."""
    store, app, settings = env
    with TestClient(app) as c:
        _w, op_id = _partial_world(c, store, settings, key="it23r")
        r = _post(
            c,
            f"/api/v1/operations/{op_id}/rollback",
            {"mode": "prepare"},
            "it23r-prep",
        )
        assert r.status_code == 202, r.text
        prep = r.json()
        approval = prep["approval"]
        _approve_rollback(c, approval, key="it23r")
        op_now = c.get(
            f"/api/v1/operations/{op_id}", headers=_headers()
        ).json()

        _set_epoch(settings, 2)
        r2 = _post(
            c,
            f"/api/v1/operations/{op_id}/rollback",
            {
                "mode": "execute",
                "approval_id": approval["id"],
                "plan_hash": prep["rollback_plan_hash"],
                "expected_version": op_now["version"],
            },
            "it23r-exec",
        )
        assert r2.status_code == 409, r2.text
        assert r2.json()["error"]["code"] == "recovery_epoch_mismatch"
        # 과거 세대 계획으로는 복원 command가 발행되지 않는다.
        assert _count_rollback_commands(store, op_id) == 0
