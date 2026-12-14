"""spec 003 fix-diff R5 통합 회귀 — command 종결 시 미소비 grant 회수.

커넥터가 grant를 발급받고도 step를 skipped로 보고하거나 step 자체를
생략하면, 해당 grant는 소비되지 않은 채 issued로 남는다. 서버는 계획된
step 목록을 모르므로(payload는 해시만 저장) 결과 시점에 물리 쓰기
여부를 판정할 수 없다 — 대신 command가 종결되는 submit_results의 단일
tx 안에서 revoke_unfinished_write_authorizations가 잔류 grant를
revoked로 수렴시켜 '발급됐지만 이 command로는 사용 불가'를 원장에
명시한다.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from helpers_ops import (
    _bind_targets,
    _claim,
    _grant,
    _headers,
    _make_world,
    _results,
    _results_body,
    _to_applying,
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
        recovery_epoch=1,
        approval_ttl_hours=24,
        write_grant_ttl_seconds=300,
        command_lease_seconds=120,
    )
    app = create_app(store=store, settings=settings)
    yield store, app, settings
    store.close()


def test_unconsumed_grant_revoked_on_result_submit(env) -> None:
    """skipped step 보고 — grant_id 없이 결과를 제출해도 command는
    정상 종결되고, 소비되지 않은 issued grant는 revoked로 수렴한다."""
    store, app, settings = env
    w = _make_world(store, n_machines=1)
    with TestClient(app) as c:
        world = _to_applying(c, store, settings, w, key="r5")
        op_id = world["operation_id"]
        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        _bind_targets(store, w, op_id)
        claim = _claim(c, w, 0)
        grant = _grant(c, w, 0, op, claim)
        cmd_id = w["targets_by_machine"][0]["command_id"]

        # step를 skipped로 보고 — grant_id 필드 자체가 없다(미소비).
        body = _results_body(
            claim, verified=False, after_hash="cfg-after", step_status="skipped"
        )
        assert "grant_id" not in json.dumps(body["steps"][0])
        r = _results(c, w, 0, claim, body, "r5-res")
        assert r.status_code == 200, r.text

        grows = store.list_for_command(w["org_id"], cmd_id)
        assert len(grows) == 1
        assert str(grows[0]["id"]) == str(grant["grant_id"])
        # 발급만 되고 소비되지 않은 grant — command 종결과 함께 revoked.
        assert str(grows[0]["state"]) == "revoked"
        # command 자체는 정상 종결(결과 반영은 된다).
        cmd = store.get_command(cmd_id)
        assert cmd is not None and cmd["status"] in ("completed", "failed")


def test_consumed_grant_completes_not_revoked(env) -> None:
    """결과에 포함된 grant는 completed — 회수 대상(issued/reissuing)이
    아니므로 revoked로 되돌아가지 않는다(정상 소비 경로 회귀)."""
    store, app, settings = env
    w = _make_world(store, n_machines=1)
    with TestClient(app) as c:
        world = _to_applying(c, store, settings, w, key="r5b")
        op_id = world["operation_id"]
        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        _bind_targets(store, w, op_id)
        claim = _claim(c, w, 0)
        grant = _grant(c, w, 0, op, claim)
        cmd_id = w["targets_by_machine"][0]["command_id"]

        body = _results_body(claim, verified=True, after_hash="cfg-after")
        body["steps"][0]["grant_id"] = grant["grant_id"]
        r = _results(c, w, 0, claim, body, "r5b-res")
        assert r.status_code == 200, r.text

        grows = store.list_for_command(w["org_id"], cmd_id)
        assert len(grows) == 1
        assert str(grows[0]["state"]) == "completed"
