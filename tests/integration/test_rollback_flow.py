"""spec 003 US2 통합 테스트 — IT-016 롤백 전체 흐름 (10_통합_test_cases,
06_API §4.1 mode=prepare/execute, FR-011/FR-012).

- prepare는 외부 쓰기 0회 — 복원 계획 artifact + rollback_plan_hash +
  purpose=rollback pending 승인만 만들고 op은 rollback_pending.
- execute는 별도 Idempotency-Key + 승인·plan_hash·expected_version 검증 후
  action='rollback' command를 발행 — apply와 같은 claim→grant→results
  프로토콜.
- 복원 결과 전원 재조회 검증 시 rolled_back(종결·불변). apply 승인은
  rollback에 재사용 불가. artifact 삭제·해시 불일치·epoch 불일치는
  명시 오류로 차단.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from helpers_ops import (
    _bind_targets,
    _claim,
    _grant,
    _headers,
    _make_world,
    _post,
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
        command_lease_seconds=120,
        recovery_epoch=1,
    )
    app = create_app(settings=settings, store=store)
    yield store, app, settings
    store.close()


def _count_rollback_commands(store: Store, op_id: str) -> int:
    """해당 operation의 action='rollback' command 수 — 직접 SQL 카운트."""
    row = store._conn.execute(
        "SELECT COUNT(*) AS n FROM commands c"
        " JOIN operation_targets t ON t.id = c.operation_target_id"
        " WHERE t.operation_id = ? AND c.action = 'rollback'",
        (op_id,),
    ).fetchone()
    return int(row["n"] if row else 0)


def _partial_world(c, store, settings, key: str) -> tuple[dict, str]:
    """2대 apply — M1 성공·M2 실패 → partial. (world, op_id) 반환."""
    w = _make_world(store, n_machines=2)
    world = _to_applying(c, store, settings, w, key=key)
    op_id = world["operation_id"]
    op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
    _bind_targets(store, w, op_id)
    # backup: 스킴 ref — artifact 조회 없이 복원 증거로 통과한다.
    claim1 = _claim(c, w, 0)
    grant1 = _grant(c, w, 0, op, claim1)
    body1 = _results_body(
        claim1, verified=True, after_hash="cfg-after-1", ref_prefix="backup"
    )
    body1["steps"][0]["grant_id"] = grant1["grant_id"]
    r1 = _results(c, w, 0, claim1, body1, f"{key}-res1")
    assert r1.status_code == 200, r1.text
    claim2 = _claim(c, w, 1)
    grant2 = _grant(c, w, 1, op, claim2)
    body2 = _results_body(
        claim2,
        verified=False,
        after_hash="cfg-x",
        step_status="failed",
        ref_prefix="backup",
    )
    body2["steps"][0]["grant_id"] = grant2["grant_id"]
    r2 = _results(c, w, 1, claim2, body2, f"{key}-res2")
    assert r2.status_code == 200, r2.text
    d = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
    assert d["status"] == "partial", d["status"]
    return w, op_id


def _approve_rollback(c, approval: dict, key: str) -> None:
    dec = _post(
        c,
        f"/api/v1/approvals/{approval['id']}/decisions",
        {
            "decision": "approve",
            "plan_hash": approval["plan_hash"],
            "expected_version": approval["expected_version"],
        },
        f"{key}-rdec",
    )
    assert dec.status_code == 200, dec.text


def _claim_restore(c, w: dict, command: dict) -> dict:
    """복원 command claim — command의 connector_id로 plain을 역조회한다."""
    for i, cid in enumerate(w["connector_ids"]):
        if cid == str(command.get("connector_id") or ""):
            r = c.post(
                f"/api/v1/commands/{command['id']}/claim",
                json={},
                headers={"Authorization": f"Bearer {w['connector_plains'][i]}"},
            )
            assert r.status_code == 200, r.text
            return r.json()
    raise AssertionError("no connector plain for restore command")


def _restore_results_body(claim: dict, *, verified: bool = True) -> dict:
    token = claim["fencing_token"]
    after_hash = "cfg-restored" if verified else "cfg-bad"
    return {
        "fencing_token": claim["fencing_token"],
        "steps": [{"step_key": "restore", "status": "succeeded", "detail": "restored"}],
        "before": {
            "configuration_hash": "cfg-after-1",
            "ref": f"backup:rbefore-{token}",
        },
        "after": {
            "configuration_hash": after_hash,
            "ref": f"backup:rafter-{token}",
        },
        "requery": {
            "configuration_hash": after_hash if verified else "cfg-DIFFERENT",
            "evidence_ref": "evidence:restore-requery" if verified else "",
            "verified": verified,
        },
        "result_refs": [f"backup:rafter-{token}"],
    }


def test_it016_rollback_prepare_execute_full_flow(env) -> None:
    """IT-016 — prepare(쓰기 0) → 승인 → execute → 복원 command →
    재조회 검증 → rolled_back."""
    store, app, settings = env
    w_holder: dict = {}
    with TestClient(app) as c:
        w, op_id = _partial_world(c, store, settings, key="it16")
        w_holder["w"] = w

        # ---- prepare: 외부 쓰기 0회 ----
        r = _post(
            c,
            f"/api/v1/operations/{op_id}/rollback",
            {"mode": "prepare"},
            "it16-prep",
        )
        assert r.status_code == 202, r.text
        prep = r.json()
        assert prep["status"] == "rollback_pending"
        assert prep["mode"] == "prepare"
        rollback_hash = prep["rollback_plan_hash"]
        assert rollback_hash
        approval = prep["approval"]
        assert approval["purpose"] == "rollback"
        assert approval["decision"] == "pending"
        assert approval["plan_hash"] == rollback_hash
        # 외부 쓰기 0회 — 복원 command가 아직 없다.
        assert _count_rollback_commands(store, op_id) == 0

        # 재prepare는 동일 계획·승인을 재사용한다(중복 pending 방지).
        r2 = _post(
            c,
            f"/api/v1/operations/{op_id}/rollback",
            {"mode": "prepare"},
            "it16-prep2",
        )
        assert r2.status_code == 202, r2.text
        assert r2.json()["rollback_plan_hash"] == rollback_hash
        assert r2.json()["reused"] is True
        assert r2.json()["approval"]["id"] == approval["id"]
        assert _count_rollback_commands(store, op_id) == 0

        # ---- execute 검증 실패 경로 (쓰기 전 차단) ----
        op_now = c.get(
            f"/api/v1/operations/{op_id}", headers=_headers()
        ).json()
        # apply 승인은 rollback에 재사용 불가.
        apply_approval_id = next(
            a["id"] for a in op_now["approvals"] if a["purpose"] == "apply"
        )
        bad = _post(
            c,
            f"/api/v1/operations/{op_id}/rollback",
            {
                "mode": "execute",
                "approval_id": apply_approval_id,
                "plan_hash": rollback_hash,
                "expected_version": op_now["version"],
            },
            "it16-exec-badapproval",
        )
        assert bad.status_code == 409, bad.text
        assert bad.json()["error"]["code"] == "approval_invalid"

        # rollback 승인 자체는 아직 pending — execute 거부.
        pending_exec = _post(
            c,
            f"/api/v1/operations/{op_id}/rollback",
            {
                "mode": "execute",
                "approval_id": approval["id"],
                "plan_hash": rollback_hash,
                "expected_version": op_now["version"],
            },
            "it16-exec-pending",
        )
        assert pending_exec.status_code == 409, pending_exec.text
        assert _count_rollback_commands(store, op_id) == 0

        _approve_rollback(c, approval, key="it16")

        # 잘못된 plan_hash → plan_hash_mismatch.
        wrong_hash = _post(
            c,
            f"/api/v1/operations/{op_id}/rollback",
            {
                "mode": "execute",
                "approval_id": approval["id"],
                "plan_hash": "0" * 64,
                "expected_version": op_now["version"],
            },
            "it16-exec-wronghash",
        )
        assert wrong_hash.status_code == 409, wrong_hash.text
        assert wrong_hash.json()["error"]["code"] == "plan_hash_mismatch"

        # 잘못된 expected_version → version_conflict.
        wrong_ver = _post(
            c,
            f"/api/v1/operations/{op_id}/rollback",
            {
                "mode": "execute",
                "approval_id": approval["id"],
                "plan_hash": rollback_hash,
                "expected_version": op_now["version"] + 99,
            },
            "it16-exec-wrongver",
        )
        assert wrong_ver.status_code == 409, wrong_ver.text
        assert wrong_ver.json()["error"]["code"] == "version_conflict"
        assert _count_rollback_commands(store, op_id) == 0

        # ---- execute: 복원 command 발행 ----
        ok = _post(
            c,
            f"/api/v1/operations/{op_id}/rollback",
            {
                "mode": "execute",
                "approval_id": approval["id"],
                "plan_hash": rollback_hash,
                "expected_version": op_now["version"],
            },
            "it16-exec",
        )
        assert ok.status_code == 202, ok.text
        exec_resp = ok.json()
        assert exec_resp["status"] == "rollback_pending"
        commands = exec_resp["commands"]
        assert len(commands) == 2
        assert all(cmd["action"] == "rollback" for cmd in commands)
        assert all(cmd["payload_hash"] == rollback_hash for cmd in commands)
        assert _count_rollback_commands(store, op_id) == 2

        # 재실행은 command를 재사용한다(멱등) — 새 command가 생기지 않는다.
        ok2 = _post(
            c,
            f"/api/v1/operations/{op_id}/rollback",
            {
                "mode": "execute",
                "approval_id": approval["id"],
                "plan_hash": rollback_hash,
                "expected_version": op_now["version"],
            },
            "it16-exec-again",
        )
        assert ok2.status_code == 202, ok2.text
        assert _count_rollback_commands(store, op_id) == 2

        # ---- 복원 command 처리: claim → grant(purpose=rollback) → results ----
        for cmd in commands:
            plain = w["connector_plains"][
                w["connector_ids"].index(cmd["connector_id"])
            ]
            claim = _claim_restore(c, w, cmd)
            # 복원 target의 expected_configuration_hash = 원 target의
            # 기대 구성 해시("cfg-snap") — authorize-write가 대조한다.
            grant = c.post(
                f"/api/v1/commands/{cmd['id']}/authorize-write",
                json={
                    "fencing_token": claim["fencing_token"],
                    "plan_hash": rollback_hash,
                    "purpose": "rollback",
                    "step_key": "restore",
                    "expected_configuration_hash": "cfg-snap",
                    "recovery_epoch": 1,
                },
                headers={"Authorization": f"Bearer {plain}"},
            )
            assert grant.status_code == 200, grant.text
            body = _restore_results_body(claim, verified=True)
            body["steps"][0]["grant_id"] = grant.json()["grant_id"]
            r = c.post(
                f"/api/v1/commands/{cmd['id']}/results",
                json=body,
                headers={
                    "Authorization": f"Bearer {plain}",
                    "Idempotency-Key": f"it16-res-{cmd['id']}",
                },
            )
            assert r.status_code == 200, r.text

        d = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        assert d["status"] == "rolled_back", d["status"]

        # 원 apply target 결과는 불변 보존 — 복원 결과는 별도
        # kind='rollback_target' 행에 phase='rollback'으로 기록된다.
        targets = d["targets"]
        original = [t for t in targets if not (t.get("result") or {}).get("kind")]
        restore = [
            t for t in targets if (t.get("result") or {}).get("kind") == "rollback_target"
        ]
        assert len(original) == 2 and len(restore) == 2
        assert all(t["status"] == "succeeded" for t in restore)
        assert all(
            (t.get("result") or {}).get("phase") == "rollback" for t in restore
        )
        # 복원 행은 원 target을 source_target_id로 가리킨다.
        orig_ids = {t["id"] for t in original}
        for t in restore:
            assert t["result"]["source_target_id"] in orig_ids

        # rolled_back은 종결 — prepare/cancel/execute 재호출은 invalid_state.
        for path, payload in (
            ("rollback", {"mode": "prepare"}),
            ("cancel", {}),
        ):
            rr = _post(c, f"/api/v1/operations/{op_id}/{path}", payload, f"it16-{path}-x")
            assert rr.status_code == 409, (path, rr.text)


def test_it016_rollback_restore_impossible_when_artifact_deleted(env) -> None:
    """복원 계획 artifact가 삭제되면 execute는 restore_impossible —
    존재하지 않는 복원 데이터를 승인만으로 대신하지 않는다(US2 AC-6)."""
    store, app, settings = env
    with TestClient(app) as c:
        w, op_id = _partial_world(c, store, settings, key="it16b")
        r = _post(
            c,
            f"/api/v1/operations/{op_id}/rollback",
            {"mode": "prepare"},
            "it16b-prep",
        )
        assert r.status_code == 202, r.text
        prep = r.json()
        approval = prep["approval"]
        _approve_rollback(c, approval, key="it16b")
        # artifact_refs tombstone — 계획 blob은 남아도 ref가 삭제 표시되면
        # execute는 읽지 않는다.
        artifact_id = prep["artifact_id"]
        assert artifact_id
        store._conn.execute(
            "UPDATE artifact_refs SET deleted_at = ? WHERE id = ?",
            ("2026-01-01T00:00:00+00:00", artifact_id),
        )
        store._conn.commit()
        op_now = c.get(
            f"/api/v1/operations/{op_id}", headers=_headers()
        ).json()
        r2 = _post(
            c,
            f"/api/v1/operations/{op_id}/rollback",
            {
                "mode": "execute",
                "approval_id": approval["id"],
                "plan_hash": prep["rollback_plan_hash"],
                "expected_version": op_now["version"],
            },
            "it16b-exec",
        )
        assert r2.status_code == 409, r2.text
        assert r2.json()["error"]["code"] == "restore_impossible"
        # 차단된 execute는 command를 만들지 않는다.
        assert _count_rollback_commands(store, op_id) == 0
