"""authorize-write grant 발급의 PG 다중 인스턴스 원자성 회귀 테스트.

배경: store.tx(immediate=True)는 SQLite에서만 BEGIN IMMEDIATE이고
PG에서는 no-op(read-committed)이다 — PG 공유 인스턴스/프로세스에서는
tx 안의 SELECT 재조회와 grant INSERT 사이에 다른 tx의 cancel·재claim
커밋이 끼어들 수 있다. 이를 닫기 위해 grant INSERT(조건부
INSERT...SELECT...WHERE EXISTS)와 재발급 state CAS(UPDATE...WHERE
EXISTS)에 command running+fence+lease·operation writable·connector
미revoked 가드를 문장 수준으로 건다.

이 파일의 테스트는 SQLite 단일 커넥션에서 monkeypatch로 '검증~쓰기
사이의 상태 변화'를 결정적으로 재현한다 — 같은 tx 안에서 상태를 바꾸면
가드 EXISTS가 그 변화를 보고 0행/rowcount=0으로 수렴하는 것을 검증한다
(PG에서는 동일 가드가 '다른 tx의 커밋된' 변화를 본다).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from agentcenter.config import Settings
from agentcenter.services.operations import transition_operation
from agentcenter.services.writegrants import WriteGrantError, authorize_write
from agentcenter.store.db import Store
from agentcenter.store.util import _iso, _now


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "writegrants_atomicity.db")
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
    org = store.create_organization("OrgWGA")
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
    store.update_approval_decision(str(approval["id"]), decision="approved", decided_by="user-1")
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


def _guard_kwargs(w: dict, **overrides) -> dict:
    kw = {
        "guard_command_id": w["command_id"],
        "guard_organization_id": w["org_id"],
        "guard_fencing_token": int(w["command"]["fencing_token"]),
        "guard_lease_min": _iso(_now()) or "",
        "guard_operation_statuses": ("applying", "verifying"),
    }
    kw.update(overrides)
    return kw


def _create_guarded(store: Store, w: dict, **overrides):
    kw = _guard_kwargs(w)
    kw.update(
        {
            "organization_id": w["org_id"],
            "command_id": w["command_id"],
            "step_key": "s1",
            "expires_at": _iso(_now() + timedelta(seconds=60)) or "",
            "state": "issued",
            "result_ref": "{}",
        }
    )
    kw.update(overrides)
    return store.create_write_authorization(**kw)


# ---- G1: 조건부 INSERT 가드 ----


def test_guarded_insert_succeeds_when_command_active(store, settings) -> None:
    w = _world(store, settings)
    row = _create_guarded(store, w)
    assert row is not None
    assert row["state"] == "issued"


def test_guarded_insert_returns_none_when_command_cancelled(store, settings) -> None:
    w = _world(store, settings)
    assert store.finish_command(
        w["command_id"],
        fencing_token=int(w["command"]["fencing_token"]),
        status="cancelled",
    )
    assert _create_guarded(store, w) is None
    assert store.list_for_command(w["org_id"], w["command_id"]) == []


def test_guarded_insert_returns_none_on_fence_mismatch(store, settings) -> None:
    w = _world(store, settings)
    assert (
        _create_guarded(store, w, guard_fencing_token=int(w["command"]["fencing_token"]) + 1)
        is None
    )


def test_guarded_insert_returns_none_on_expired_lease(store, settings) -> None:
    w = _world(store, settings)
    with store.tx() as c:
        c.execute(
            "UPDATE commands SET lease_until=? WHERE id=?",
            ("2000-01-01T00:00:00+00:00", w["command_id"]),
        )
    assert _create_guarded(store, w) is None


def test_guarded_insert_returns_none_when_operation_not_writable(store, settings) -> None:
    w = _world(store, settings)
    # applying → verifying → completed — completed는 grant 허용 상태가 아니다.
    op = transition_operation(store, w["operation"], "verifying")
    transition_operation(store, op, "completed")
    assert _create_guarded(store, w) is None


def test_guarded_insert_returns_none_when_connector_revoked(store, settings) -> None:
    w = _world(store, settings)
    store.revoke_connector(str(w["connector"]["id"]))
    assert _create_guarded(store, w) is None


def test_guarded_insert_still_raises_on_unique_conflict(store, settings) -> None:
    w = _world(store, settings)
    first = _create_guarded(store, w)
    assert first is not None
    # 동일 (command_id, step_key) — 가드 통과 상태에서 UNIQUE 충돌은
    # IntegrityError로 전파돼야 한다(서비스가 재발급 경로로 수렴).
    with pytest.raises(store._integrity_errors):
        _create_guarded(store, w)


def test_authorize_write_rejects_cancel_squeezed_before_insert(
    store, settings, monkeypatch
) -> None:
    """검증~INSERT 사이에 command cancel이 끼어드는 경합 재현.

    tx 안의 fresh 재조회를 통과한 '뒤'에 cancel이 커밋되는 PG 경합을
    모사한다 — get_write_authorization_by_step(원장 조회) 시점에
    finish_command(cancelled)를 실행하면, 이어지는 조건부 INSERT의
    EXISTS가 cancelled를 보고 0행을 반환해야 한다."""
    w = _world(store, settings)
    orig = store.get_write_authorization_by_step
    fired = {"done": False}

    def interleaved_cancel(command_id: str, step_key: str):
        if not fired["done"]:
            fired["done"] = True
            # 같은 tx 안에서 command를 cancelled로 — PG에서는 이 위치에
            # '다른 tx의 커밋'이 들어온다고 보면 된다.
            store.finish_command(
                w["command_id"],
                fencing_token=int(w["command"]["fencing_token"]),
                status="cancelled",
            )
        return orig(command_id, step_key)

    monkeypatch.setattr(store, "get_write_authorization_by_step", interleaved_cancel)
    with pytest.raises(WriteGrantError) as ei:
        _authorize(store, settings, w)
    assert ei.value.reason == "stale_fence"
    monkeypatch.undo()
    # tx 전체가 롤백돼 command도 grant도 원상태 — grant는 발급되지 않았다.
    assert store.list_for_command(w["org_id"], w["command_id"]) == []
    cmd = store.get_command(w["command_id"])
    assert cmd is not None and cmd["status"] == "running"


def test_authorize_write_rejects_operation_completed_squeezed_before_insert(
    store, settings, monkeypatch
) -> None:
    """검증~INSERT 사이에 operation이 completed로 전이되는 경합 재현 —
    command/fence는 유효하지만 operation writable 조건이 깨지면
    conflict로 수렴하고 grant는 발급되지 않는다."""
    w = _world(store, settings)
    orig = store.get_write_authorization_by_step
    fired = {"done": False}

    def interleaved_complete(command_id: str, step_key: str):
        if not fired["done"]:
            fired["done"] = True
            with store.tx() as c:
                c.execute(
                    "UPDATE change_operations SET status='completed' WHERE id=?",
                    (str(w["operation"]["id"]),),
                )
        return orig(command_id, step_key)

    monkeypatch.setattr(store, "get_write_authorization_by_step", interleaved_complete)
    with pytest.raises(WriteGrantError) as ei:
        _authorize(store, settings, w)
    assert ei.value.reason == "conflict"
    monkeypatch.undo()
    assert store.list_for_command(w["org_id"], w["command_id"]) == []


# ---- G2: 재발급 CAS 가드 + reissuing 회복 ----


def test_reissue_cas_blocked_when_command_cancelled_mid_tx(store, settings, monkeypatch) -> None:
    """재발급 issued→reissuing CAS 직전 command cancel 경합 — 가드가
    CAS를 0행으로 만들어 stale_fence로 수렴하고 grant 상태는 issued 유지."""
    w = _world(store, settings)
    first = _authorize(store, settings, w)
    assert first["reissued"] is False

    orig_update = store.update_write_authorization_state
    fired = {"done": False}

    def interleaved_cancel(authorization_id, **kwargs):
        if not fired["done"]:
            fired["done"] = True
            store.finish_command(
                w["command_id"],
                fencing_token=int(w["command"]["fencing_token"]),
                status="cancelled",
            )
        return orig_update(authorization_id, **kwargs)

    monkeypatch.setattr(store, "update_write_authorization_state", interleaved_cancel)
    with pytest.raises(WriteGrantError) as ei:
        _authorize(store, settings, w)
    assert ei.value.reason == "stale_fence"
    monkeypatch.undo()
    row = store.get_write_authorization(first["grant_id"])
    assert row is not None and row["state"] == "issued"


def test_stale_reissuing_recovers_and_reissues(store, settings) -> None:
    """reissuing 고착(두 CAS 사이 프로세스 사망 모사) — updated_at이
    임계보다 오래되면 다음 authorize-write가 issued로 회복 후 재발급한다."""
    w = _world(store, settings)
    first = _authorize(store, settings, w)
    # 고착 모사: state='reissuing' + updated_at을 과거로.
    old_ts = _iso(_now() - timedelta(seconds=3600)) or ""
    with store.tx() as c:
        c.execute(
            "UPDATE command_write_authorizations SET state='reissuing', updated_at=? WHERE id=?",
            (old_ts, first["grant_id"]),
        )
    second = _authorize(store, settings, w)
    assert second["reissued"] is True
    assert second["grant_id"] == first["grant_id"]
    assert second["write_grant"] != first["write_grant"]
    row = store.get_write_authorization(first["grant_id"])
    assert row is not None and row["state"] == "issued"


def test_fresh_reissuing_still_conflicts(store, settings) -> None:
    """updated_at이 최신인 reissuing은 진행 중 재발급으로 보고 conflict —
    회복 경로가 진짜 동시 재발급을 깨지 않는다."""
    w = _world(store, settings)
    first = _authorize(store, settings, w)
    with store.tx() as c:
        c.execute(
            "UPDATE command_write_authorizations SET state='reissuing' WHERE id=?",
            (first["grant_id"],),
        )
    with pytest.raises(WriteGrantError) as ei:
        _authorize(store, settings, w)
    assert ei.value.reason == "conflict"


# ---- G3: 재발급 시 이전 grant 해시 이력 보존 ----


def test_reissue_preserves_previous_grant_hash_history(store, settings) -> None:
    from agentcenter.security import hash_token

    w = _world(store, settings)
    g1 = _authorize(store, settings, w)
    g2 = _authorize(store, settings, w)
    g3 = _authorize(store, settings, w)
    row = store.get_write_authorization(g3["grant_id"])
    assert row is not None
    ref = json.loads(str(row.get("result_ref") or "{}"))
    # 현재 해시는 최신 grant, 이력은 최신순으로 이전 해시들을 담는다.
    assert ref["grant_sha256"] == hash_token(g3["write_grant"])
    history = ref.get("grant_sha256_history") or []
    assert history[0] == hash_token(g2["write_grant"])
    assert hash_token(g1["write_grant"]) in history


# ---- G4: 미완료 grant 조회·수렴 ----


def test_unfinished_grants_listing_and_revoke(store, settings) -> None:
    w = _world(store, settings)
    g1 = _authorize(store, settings, w, step_key="s1")
    _authorize(store, settings, w, step_key="s2")
    g3 = _authorize(store, settings, w, step_key="s3")
    # s1은 완료 보고됨, s3은 reissuing(비정상 잔류) — s2만 미완료 issued.
    store.update_write_authorization_state(
        g1["grant_id"], expected_state="issued", state="completed"
    )
    with store.tx() as c:
        c.execute(
            "UPDATE command_write_authorizations SET state='reissuing' WHERE id=?",
            (g3["grant_id"],),
        )

    unfinished = store.list_unfinished_grants_for_command(w["org_id"], w["command_id"])
    assert {r["step_key"] for r in unfinished} == {"s2", "s3"}

    revoked = store.revoke_unfinished_write_authorizations(w["org_id"], w["command_id"])
    assert revoked == 2
    states = {
        r["step_key"]: r["state"] for r in store.list_for_command(w["org_id"], w["command_id"])
    }
    assert states == {"s1": "completed", "s2": "revoked", "s3": "revoked"}
    # 재호출은 멱등 — 더 이상 미완료가 없다.
    assert store.revoke_unfinished_write_authorizations(w["org_id"], w["command_id"]) == 0
    assert store.list_unfinished_grants_for_command(w["org_id"], w["command_id"]) == []
