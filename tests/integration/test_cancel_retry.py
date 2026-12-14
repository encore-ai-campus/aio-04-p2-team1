"""spec 003 US2 통합 테스트 — IT-015 취소·재시도 (10_통합_test_cases).

- 쓰기 전(cancel 대상 planned/scanning/awaiting_approval) → cancelled +
  command 회수 + 승인 invalidated.
- applying에서 쓰기 증거 0 → cancelled; 쓰기 증거 있음 →
  cancelled로 위장하지 않고 partial/rollback_pending으로 분류(FR-010).
- retry는 parent_operation_id를 가진 새 planned operation — 원 작업의
  승인·행은 변경되지 않는다(07 §6).
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from helpers_ops import (
    _approve,
    _bind_targets,
    _claim,
    _grant,
    _headers,
    _make_world,
    _post,
    _results,
    _results_body,
    _to_applying,
    _to_awaiting_approval,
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


def test_it015_cancel_before_apply_invalidates_approval(env) -> None:
    """awaiting_approval에서 cancel → cancelled + 승인 invalidated."""
    store, app, settings = env
    w = _make_world(store, n_machines=1)
    with TestClient(app) as c:
        world = _to_awaiting_approval(c, store, settings, w, key="it15a")
        op_id = world["operation_id"]
        approval = _approve(c, op_id, key="it15a")

        r = _post(c, f"/api/v1/operations/{op_id}/cancel", {}, "it15a-cancel")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "cancelled"
        assert body["classification"] == "cancelled"

        # 승인 원장도 정리된다 — approved 승인이 남아 재사용되면 안 된다.
        ap = store.get_approval(str(approval["id"]))
        assert ap is not None
        assert ap["decision"] == "invalidated"

        # cancelled 작업은 더 이상 apply할 수 없다.
        ap2 = _post(
            c,
            f"/api/v1/operations/{op_id}/apply",
            {
                "expected_version": approval["expected_version"],
                "approval_id": approval["id"],
            },
            "it15a-apply",
        )
        assert ap2.status_code == 409, ap2.text


def test_it015_cancel_applying_zero_writes(env) -> None:
    """applying·command queued만 있고 claim/grant 없음 → 쓰기 0건 증명 →
    cancelled + command 회수."""
    store, app, settings = env
    w = _make_world(store, n_machines=2)
    with TestClient(app) as c:
        world = _to_applying(c, store, settings, w, key="it15b")
        op_id = world["operation_id"]
        _bind_targets(store, w, op_id)

        r = _post(c, f"/api/v1/operations/{op_id}/cancel", {}, "it15b-cancel")
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "cancelled"
        assert r.json()["classification"] == "cancelled"

        # command는 cancelled — 커넥터 claim은 거부된다.
        cmd_id = w["targets_by_machine"][0]["command_id"]
        claim = c.post(
            f"/api/v1/commands/{cmd_id}/claim",
            json={},
            headers={
                "Authorization": f"Bearer {w['connector_plains'][0]}"
            },
        )
        assert claim.status_code == 409, claim.text


def test_it015_cancel_applying_partial_results(env) -> None:
    """2대 중 1대만 결과 보고 후 cancel → partial (쓰기 후 cancelled 금지)."""
    store, app, settings = env
    w = _make_world(store, n_machines=2)
    with TestClient(app) as c:
        world = _to_applying(c, store, settings, w, key="it15c")
        op_id = world["operation_id"]
        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        _bind_targets(store, w, op_id)

        claim1 = _claim(c, w, 0)
        grant1 = _grant(c, w, 0, op, claim1)
        body1 = _results_body(claim1, verified=True, after_hash="cfg-after-1")
        body1["steps"][0]["grant_id"] = grant1["grant_id"]
        r1 = _results(c, w, 0, claim1, body1, "it15c-res1")
        assert r1.status_code == 200, r1.text

        # 미보고 target의 command는 회수된다.
        cmd2 = w["targets_by_machine"][1]["command_id"]
        r = _post(c, f"/api/v1/operations/{op_id}/cancel", {}, "it15c-cancel")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "partial"
        assert body["classification"] == "partial"
        assert body["commands_cancelled"] == 1

        fresh = store.get_command(cmd2)
        assert fresh is not None and fresh["status"] == "cancelled"

        # partial은 재취소 불가 — 종결·복구 상태.
        r2 = _post(c, f"/api/v1/operations/{op_id}/cancel", {}, "it15c-cancel2")
        assert r2.status_code == 409, r2.text


def test_it015_cancel_applying_grant_no_results(env) -> None:
    """grant 발급됐지만 결과 미보고 → 쓰기 여부 불명확 → rollback_pending."""
    store, app, settings = env
    w = _make_world(store, n_machines=1)
    with TestClient(app) as c:
        world = _to_applying(c, store, settings, w, key="it15d")
        op_id = world["operation_id"]
        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        _bind_targets(store, w, op_id)

        claim1 = _claim(c, w, 0)
        _grant(c, w, 0, op, claim1)
        # 결과 제출 없이 cancel.
        r = _post(c, f"/api/v1/operations/{op_id}/cancel", {}, "it15d-cancel")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "rollback_pending"
        assert body["classification"] == "rollback_pending"


def test_it015_retry_partial_creates_new_operation(env) -> None:
    """partial 작업 retry → parent_operation_id 연결 새 planned op,
    원 작업·승인 불변."""
    store, app, settings = env
    w = _make_world(store, n_machines=2)
    with TestClient(app) as c:
        world = _to_applying(c, store, settings, w, key="it15e")
        op_id = world["operation_id"]
        approval = world["approval"]
        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        _bind_targets(store, w, op_id)

        # M1만 결과 보고 → partial.
        claim1 = _claim(c, w, 0)
        grant1 = _grant(c, w, 0, op, claim1)
        body1 = _results_body(claim1, verified=True, after_hash="cfg-after-1")
        body1["steps"][0]["grant_id"] = grant1["grant_id"]
        r1 = _results(c, w, 0, claim1, body1, "it15e-res1")
        assert r1.status_code == 200, r1.text
        claim2 = _claim(c, w, 1)
        grant2 = _grant(c, w, 1, op, claim2)
        body2 = _results_body(
            claim2, verified=False, after_hash="x", step_status="failed"
        )
        body2["steps"][0]["grant_id"] = grant2["grant_id"]
        r2 = _results(c, w, 1, claim2, body2, "it15e-res2")
        assert r2.status_code == 200, r2.text
        d = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        assert d["status"] == "partial"

        r = _post(c, f"/api/v1/operations/{op_id}/retry", {}, "it15e-retry")
        assert r.status_code == 201, r.text
        new_op = r.json()
        assert new_op["status"] == "planned"
        assert new_op["parent_operation_id"] == op_id
        assert new_op["id"] != op_id
        # 동일 action·asset_version·대상 수.
        assert new_op["action"] == "install"
        assert len(new_op["targets"]) == 2

        # 원 작업은 partial 그대로 — 행 불변. 승인 원장은 invalidated로
        # 정리된다(FR-003: 이전 승인이 새 계획에 재사용되지 않는다).
        old = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        assert old["status"] == "partial"
        old_ap = store.get_approval(str(approval["id"]))
        assert old_ap is not None and old_ap["decision"] == "invalidated"

        # 진행 중 작업은 재시도 불가.
        r2 = _post(
            c,
            f"/api/v1/operations/{new_op['id']}/retry", {}, "it15e-retry2"
        )
        assert r2.status_code == 409, r2.text
