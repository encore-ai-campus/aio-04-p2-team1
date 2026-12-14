"""spec 003 fix-diff R1~R5 회귀 테스트 — PG 다중 인스턴스 원자성·정합성.

- R1: operation_targets.rollback_source_target_id 부분 UNIQUE — 같은
  (operation_id, source)의 복원 target 중복 생성을 DB가 차단하고,
  기존 DB 마이그레이션이 result JSON에서 컬럼을 백필한다(중복 시 마지막
  행만 canonical).
- R2-b: execute_rollback이 tx 안에서 op status/version을 재검증 — 검증
  ~커밋 사이 stale 전이를 invalid_state/version_conflict로 차단한다.
- R3: prepare_rollback 재진입은 잠금 안 재조회로 pending 승인을 재사용.
- R4: execute_rollback이 대상별 capability_allows_write를 재검증 —
  verified_auto가 아니면 unsupported_capability로 쓰기 전 차단.
- R5: command 종결 시 미소비 grant를 revoke_unfinished_write_authorizations가
  원자적으로 revoked 수렴시킨다(서비스 배선은 integration 테스트).
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from agentcenter.config import Settings
from agentcenter.services.operations import (
    is_lock_contention_error,
    transition_operation,
)
from agentcenter.services.recovery import (
    RecoveryError,
    execute_rollback,
    prepare_rollback,
)
from agentcenter.store.db import Store


def _future_iso(hours: int = 24) -> str:
    return (datetime.now(UTC) + timedelta(hours=hours)).isoformat()


@pytest.fixture()
def env(tmp_path):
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
    yield store, settings
    store.close()


def _make_world(store: Store, *, target_count: int = 2) -> dict:
    """org + 머신/스냅샷 + 커넥터 + 자산 버전 + planned op + targets."""
    org = store.create_organization("OrgFd")
    org_id = str(org["id"])
    targets_in = []
    machine_ids = []
    for i in range(target_count):
        machine = store.create_machine(org_id, f"fd-mac-{i + 1}")
        machine_id = str(machine["id"])
        machine_ids.append(machine_id)
        store.create_connector(
            org_id, machine_id, credential_hash=f"cred-{machine_id}"
        )
        snap = store.create_inventory_snapshot(
            organization_id=org_id,
            machine_id=machine_id,
            configuration_hash=f"cfg-{i + 1}",
        )
        targets_in.append(
            {
                "machine_id": machine_id,
                "expected_snapshot_id": str(snap["id"]),
                "expected_configuration_hash": f"cfg-{i + 1}",
                "status": "pending",
            }
        )
    source = store.create_source(organization_id=org_id, source_url="https://ex.com")
    asset = store.create_asset(
        organization_id=org_id,
        source_id=str(source["id"]),
        name="tool",
        asset_type="skill",
    )
    version = store.create_asset_version(
        asset_id=str(asset["id"]), source_ref="v1", content_hash="ch-1"
    )
    store.upsert_capability_record(
        organization_id=org_id,
        client_family="",
        action="install",
        support_level="verified_auto",
        evidence_ref="fd-evidence",
        verified=True,
    )
    op = store.create_change_operation(
        organization_id=org_id,
        action="install",
        asset_version_id=str(version["id"]),
        plan_hash="ph-" + "b" * 60,
        created_by="user-1",
    )
    targets = store.create_operation_targets(str(op["id"]), targets_in)
    return {
        "org_id": org_id,
        "operation": op,
        "targets": targets,
        "machine_ids": machine_ids,
        "version_id": str(version["id"]),
    }


def _make_partial(store: Store, w: dict) -> dict:
    """applying + 보고된 target + partial — rollback prepare 가능 상태."""
    op = w["operation"]
    for to in ("scanning", "awaiting_approval", "applying"):
        op = transition_operation(store, op, to)
    for i, t in enumerate(w["targets"]):
        store.update_operation_target_status(
            str(t["id"]),
            status="succeeded" if i == 0 else "failed",
            before_ref=f"ref:before-{i}",
            after_ref=f"ref:after-{i}",
            result={"phase": "apply"},
        )
    return transition_operation(store, op, "partial")


def _prepare_and_approve(store: Store, settings: Settings, w: dict, op: dict) -> dict:
    prep = prepare_rollback(
        store, settings, organization_id=w["org_id"], operation_id=str(op["id"])
    )
    store.update_approval_decision(
        str(prep["approval"]["id"]), decision="approved", decided_by="approver-1"
    )
    return prep


# ---------------------------------------------------------------------------
# R1 — rollback_source_target_id 컬럼·부분 UNIQUE·백필
# ---------------------------------------------------------------------------


def test_rollback_source_partial_unique_rejects_duplicates(env) -> None:
    """같은 (operation_id, rollback_source_target_id)의 복원 target은
    두 번째 INSERT가 무결성 오류 — ''(일반 target)는 제약 밖."""
    store, _settings = env
    w = _make_world(store, target_count=1)
    op_id = str(w["operation"]["id"])
    src = str(w["targets"][0]["id"])

    def _entry(source: str) -> dict[str, Any]:
        return {
            "machine_id": w["machine_ids"][0],
            "status": "pending",
            "rollback_source_target_id": source,
            "result": {
                "kind": "rollback_target",
                "source_target_id": source,
            },
        }

    first = store.create_operation_targets(op_id, [_entry(src)])
    assert first and first[0]["rollback_source_target_id"] == src
    with pytest.raises(store._integrity_errors):
        store.create_operation_targets(op_id, [_entry(src)])
    # 다른 source·빈 값은 허용 — 원 target 다수 생성과 공존한다.
    store.create_operation_targets(
        op_id, [_entry("other-src"), {"machine_id": w["machine_ids"][0]}]
    )


def test_backfill_rollback_source_targets_dedupes(env) -> None:
    """result JSON 마커만 있는 레거시 행을 백필 — 같은 (op, source)의
    중복은 created_at,id ASC 마지막 행만 canonical이 되고 나머지는
    컬럼이 비어 부분 UNIQUE 충돌을 피한다."""
    store, _settings = env
    w = _make_world(store, target_count=1)
    op_id = str(w["operation"]["id"])
    src = str(w["targets"][0]["id"])
    # result 마커만 있고 컬럼은 기본값('')인 행 2개 — 과거 동시 execute
    # 경합의 산물을 재현한다.
    rows = store.create_operation_targets(
        op_id,
        [
            {
                "machine_id": w["machine_ids"][0],
                "result": {
                    "kind": "rollback_target",
                    "source_target_id": src,
                },
            },
            {
                "machine_id": w["machine_ids"][0],
                "result": {
                    "kind": "rollback_target",
                    "source_target_id": src,
                },
            },
        ],
    )
    assert len(rows) == 2
    # created_at 동률을 없애 id ASC 순서를 결정적으로 만든다 — 마지막
    # 행(rows[1])이 canonical이어야 한다.
    store._conn.execute(
        "UPDATE operation_targets SET created_at='2020-01-01T00:00:00+00:00'"
        " WHERE id=?",
        (rows[0]["id"],),
    )
    store._conn.execute(
        "UPDATE operation_targets SET created_at='2020-01-02T00:00:00+00:00'"
        " WHERE id=?",
        (rows[1]["id"],),
    )
    store._conn.commit()

    store._backfill_rollback_source_targets()

    got0 = store._conn.execute(
        "SELECT rollback_source_target_id FROM operation_targets WHERE id=?",
        (rows[0]["id"],),
    ).fetchone()
    got1 = store._conn.execute(
        "SELECT rollback_source_target_id FROM operation_targets WHERE id=?",
        (rows[1]["id"],),
    ).fetchone()
    assert got0 is not None and got1 is not None
    assert str(got0["rollback_source_target_id"] if isinstance(got0, dict) else got0[0]) == ""
    assert str(got1["rollback_source_target_id"] if isinstance(got1, dict) else got1[0]) == src
    # 백필 후 같은 source의 신규 INSERT는 UNIQUE에 걸린다 — canonical 행이
    # 인덱스에 잡혔기 때문.
    with pytest.raises(store._integrity_errors):
        store.create_operation_targets(
            op_id,
            [
                {
                    "machine_id": w["machine_ids"][0],
                    "rollback_source_target_id": src,
                    "result": {
                        "kind": "rollback_target",
                        "source_target_id": src,
                    },
                }
            ],
        )


def test_existing_db_reopen_restores_column_and_index(tmp_path) -> None:
    """컬럼·인덱스가 없는 기존 DB 파일을 다시 열면 _ensure_pre_schema_
    columns + SCHEMA가 컬럼과 부분 UNIQUE 인덱스를 복원한다."""
    path = tmp_path / "legacy.db"
    store = Store(path)
    store.create_organization("OrgLegacy")
    store.close()
    # fix 이전 스키마를 시뮬레이션 — 인덱스와 컬럼을 제거한다.
    conn = sqlite3.connect(str(path))
    conn.execute("DROP INDEX IF EXISTS idx_operation_targets_rollback_source")
    conn.execute(
        "ALTER TABLE operation_targets DROP COLUMN rollback_source_target_id"
    )
    conn.commit()
    conn.close()

    store2 = Store(path)
    try:
        cols = {
            str(r[1])
            for r in store2._conn.execute("PRAGMA table_info(operation_targets)")
        }
        assert "rollback_source_target_id" in cols
        idx = store2._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
            " AND name='idx_operation_targets_rollback_source'"
        ).fetchone()
        assert idx is not None
    finally:
        store2.close()


# ---------------------------------------------------------------------------
# R2-b — execute_rollback tx 내부 stale 재검증
# ---------------------------------------------------------------------------


def test_execute_rollback_tx_rejects_stale_status(env, monkeypatch) -> None:
    """검증~커밋 사이 operation이 rollback_pending을 벗어나면 tx 안
    FOR UPDATE 재조회가 invalid_state로 차단한다 — stale execute가
    복원 target·command를 만들지 않는다."""
    store, settings = env
    w = _make_world(store)
    op = _make_partial(store, w)
    prep = _prepare_and_approve(store, settings, w, op)
    real_op = store.get_change_operation(str(op["id"]))
    assert real_op is not None

    monkeypatch.setattr(
        store,
        "get_change_operation_for_update",
        lambda _oid: {**real_op, "status": "applying"},
    )
    with pytest.raises(RecoveryError) as ei:
        execute_rollback(
            store,
            settings,
            organization_id=w["org_id"],
            operation_id=str(op["id"]),
            approval_id=str(prep["approval"]["id"]),
            plan_hash=prep["rollback_plan_hash"],
            expected_version=int(prep["operation"]["version"]),
        )
    assert ei.value.reason == "invalid_state"
    # 복원 target·rollback command 0건.
    targets = store.list_operation_targets(
        w["org_id"], operation_id=str(op["id"]), limit=100
    )
    assert len(targets) == len(w["targets"])


def test_execute_rollback_tx_rejects_version_drift(env, monkeypatch) -> None:
    """tx 안 재조회의 version이 승인 expected_version과 다르면
    version_conflict — 승인 후 변경된 계획의 복원 발행 차단."""
    store, settings = env
    w = _make_world(store)
    op = _make_partial(store, w)
    prep = _prepare_and_approve(store, settings, w, op)
    real_op = store.get_change_operation(str(op["id"]))
    assert real_op is not None

    monkeypatch.setattr(
        store,
        "get_change_operation_for_update",
        lambda _oid: {**real_op, "version": int(real_op["version"]) + 1},
    )
    with pytest.raises(RecoveryError) as ei:
        execute_rollback(
            store,
            settings,
            organization_id=w["org_id"],
            operation_id=str(op["id"]),
            approval_id=str(prep["approval"]["id"]),
            plan_hash=prep["rollback_plan_hash"],
            expected_version=int(prep["operation"]["version"]),
        )
    assert ei.value.reason == "version_conflict"


# ---------------------------------------------------------------------------
# R3 — prepare 재진입의 pending 승인 재사용
# ---------------------------------------------------------------------------


def test_prepare_rollback_reentry_reuses_pending_approval(env) -> None:
    """같은 계획의 재prepare는 잠금 안 재조회로 기존 pending 승인을
    재사용한다 — 중복 pending·중복 artifact 행 0건."""
    store, settings = env
    w = _make_world(store)
    op = _make_partial(store, w)
    first = prepare_rollback(
        store, settings, organization_id=w["org_id"], operation_id=str(op["id"])
    )
    second = prepare_rollback(
        store, settings, organization_id=w["org_id"], operation_id=str(op["id"])
    )
    assert second["reused"] is True
    assert str(second["approval"]["id"]) == str(first["approval"]["id"])
    pending = [
        a
        for a in store.list_approvals(
            w["org_id"], operation_id=str(op["id"]), decision="pending", limit=100
        )
        if str(a.get("purpose") or "") == "rollback"
    ]
    assert len(pending) == 1


# ---------------------------------------------------------------------------
# R4 — execute_rollback capability 재검증
# ---------------------------------------------------------------------------


def test_execute_rollback_blocked_when_capability_not_verified(env) -> None:
    """승인~execute 사이 capability가 verified_auto가 아니게 되면
    unsupported_capability로 쓰기 전 차단 — 복원 command 0건."""
    store, settings = env
    w = _make_world(store)
    op = _make_partial(store, w)
    prep = _prepare_and_approve(store, settings, w, op)
    # 같은 자연키(client_family=''·action='install')를 manual로 덮어쓴다.
    store.upsert_capability_record(
        organization_id=w["org_id"],
        client_family="",
        action="install",
        support_level="manual",
        verified=False,
    )
    with pytest.raises(RecoveryError) as ei:
        execute_rollback(
            store,
            settings,
            organization_id=w["org_id"],
            operation_id=str(op["id"]),
            approval_id=str(prep["approval"]["id"]),
            plan_hash=prep["rollback_plan_hash"],
            expected_version=int(prep["operation"]["version"]),
        )
    assert ei.value.reason == "unsupported_capability"
    commands = store._conn.execute(
        "SELECT COUNT(*) c FROM commands WHERE organization_id=?",
        (w["org_id"],),
    ).fetchone()
    assert int(commands["c"] if isinstance(commands, dict) else commands[0]) == 0


def test_execute_rollback_stamps_restore_source_column(env) -> None:
    """execute가 만든 복원 target은 rollback_source_target_id에 원본
    target id를 기록한다 — 부분 UNIQUE의 dedupe 키."""
    store, settings = env
    w = _make_world(store, target_count=2)
    op = _make_partial(store, w)
    prep = _prepare_and_approve(store, settings, w, op)
    execute_rollback(
        store,
        settings,
        organization_id=w["org_id"],
        operation_id=str(op["id"]),
        approval_id=str(prep["approval"]["id"]),
        plan_hash=prep["rollback_plan_hash"],
        expected_version=int(prep["operation"]["version"]),
    )
    targets = store.list_operation_targets(
        w["org_id"], operation_id=str(op["id"]), limit=100
    )
    originals = {str(t["id"]) for t in w["targets"]}
    restore = [
        t
        for t in targets
        if str(t.get("rollback_source_target_id") or "")
    ]
    assert len(restore) == 2
    assert {str(t["rollback_source_target_id"]) for t in restore} == originals
    # 원 target은 컬럼이 비어 있다.
    for t in targets:
        if str(t["id"]) in originals:
            assert str(t.get("rollback_source_target_id") or "") == ""


# ---------------------------------------------------------------------------
# R5 — 미소비 grant 원자 회수(store 프리미티브)
# ---------------------------------------------------------------------------


def test_revoke_unfinished_write_authorizations_scopes_states(env) -> None:
    """issued/reissuing만 revoked — completed·revoked·expired는 유지.
    서비스가 finish_command와 같은 tx에서 호출하는 프리미티브."""
    store, _settings = env
    w = _make_world(store, target_count=1)
    target_id = str(w["targets"][0]["id"])
    cmd = store.create_command(
        organization_id=w["org_id"],
        operation_target_id=target_id,
        connector_id="conn-x",
        action="install",
        payload_hash="ph",
    )
    cmd_id = str(cmd["id"])
    states = ["issued", "reissuing", "completed", "revoked", "expired"]
    ids = []
    for i, st in enumerate(states):
        row = store.create_write_authorization(
            organization_id=w["org_id"],
            command_id=cmd_id,
            step_key=f"step-{i}",
            state=st,
        )
        assert row is not None
        ids.append(str(row["id"]))
    n = store.revoke_unfinished_write_authorizations(w["org_id"], cmd_id)
    assert n == 2
    final = {
        str(r["step_key"]): str(r["state"])
        for r in store.list_for_command(w["org_id"], cmd_id)
    }
    assert final["step-0"] == "revoked"
    assert final["step-1"] == "revoked"
    assert final["step-2"] == "completed"
    assert final["step-3"] == "revoked"
    assert final["step-4"] == "expired"
    # 멱등 — 재호출은 0행.
    assert store.revoke_unfinished_write_authorizations(w["org_id"], cmd_id) == 0


# ---------------------------------------------------------------------------
# deadlock 방어 헬퍼
# ---------------------------------------------------------------------------


def test_is_lock_contention_error() -> None:
    class _PgErr(Exception):
        sqlstate = "40P01"

    assert is_lock_contention_error(_PgErr("deadlock detected"))
    assert is_lock_contention_error(Exception("deadlock detected"))
    assert is_lock_contention_error(Exception("database is locked"))
    assert not is_lock_contention_error(Exception("unique violation"))
    assert not is_lock_contention_error(ValueError("bad"))
