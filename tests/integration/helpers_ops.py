"""spec 003 US2 통합 테스트 공용 헬퍼 — API 플로우용 월드/드라이버."""

from __future__ import annotations

from agentcenter.config import Settings
from agentcenter.security import new_api_key
from agentcenter.store.db import Store
from agentcenter.workers.dispatcher import default_handlers, run_dispatch_cycle


def _headers() -> dict[str, str]:
    return {"Authorization": "Bearer test-machine-key"}


def _dispatch(store: Store, settings: Settings) -> dict:
    return run_dispatch_cycle(store, default_handlers(store, settings))


def _make_world(
    store: Store, *, n_machines: int = 3, action: str = "install"
) -> dict:
    """n개 머신·커넥터·스냅샷 + 자산 버전 — API 플로우용."""
    org = store.create_organization("OrgUs2")
    org_id = str(org["id"])
    machines = []
    connectors = []
    plains = []
    snaps = []
    for i in range(n_machines):
        machine = store.create_machine(org_id, f"mac-{i + 1}")
        mid = str(machine["id"])
        machines.append(mid)
        plain, _prefix, cred_hash = new_api_key()
        plains.append(plain)
        conn = store.create_connector(org_id, mid, cred_hash)
        connectors.append(str(conn["id"]))
        snap = store.create_inventory_snapshot(
            organization_id=org_id, machine_id=mid, configuration_hash="cfg-snap"
        )
        snaps.append(str(snap["id"]))
    source = store.create_source(
        organization_id=org_id, source_url="https://example.com"
    )
    asset = store.create_asset(
        organization_id=org_id,
        source_id=str(source["id"]),
        name="tool",
        asset_type="plugin",
    )
    version = store.create_asset_version(
        asset_id=str(asset["id"]), source_ref="v1", content_hash="ch-1"
    )
    return {
        "org_id": org_id,
        "machine_ids": machines,
        "connector_ids": connectors,
        "connector_plains": plains,
        "snapshot_ids": snaps,
        "version_id": str(version["id"]),
    }


def _op_body(w: dict, action: str | None = None) -> dict:
    return {
        "action": action or "install",
        "asset_version_id": w["version_id"],
        "expected_snapshot_id": w["snapshot_ids"][0],
        "targets": [{"machine_id": mid, "scope": "user"} for mid in w["machine_ids"]],
    }


def _safe_scan_and_capability(
    store: Store, w: dict, action: str = "install"
) -> None:
    from agentcenter.services.rules import RULE_SET_VERSION

    report = store.create_scan_report(
        organization_id=w["org_id"],
        asset_version_id=w["version_id"],
        content_hash="ch-1",
        rule_version=RULE_SET_VERSION,
        status="queued",
    )
    store.update_scan_report(
        str(report["id"]),
        status="completed",
        risk="low",
        completeness="complete",
    )
    store.upsert_capability_record(
        organization_id=w["org_id"],
        client_family="",
        action=action,
        support_level="verified_auto",
        evidence_ref="it-evidence",
        verified=True,
    )


def _post(c, path: str, body: dict, key: str):
    return c.post(
        path, json=body, headers={**_headers(), "Idempotency-Key": key}
    )


def _create_op(c, w: dict, key: str, action: str | None = None) -> str:
    r = _post(c, "/api/v1/operations", _op_body(w, action), f"{key}-create")
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _approve(c, op_id: str, key: str) -> dict:
    """approval-request 생성 → 승인 → approval dict 반환."""
    ar = _post(
        c,
        f"/api/v1/operations/{op_id}/approval-requests",
        {},
        f"{key}-ar",
    )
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
    return approval


def _to_awaiting_approval(
    c, store: Store, settings: Settings, w: dict, key: str
) -> dict:
    """create→scan→dispatch → awaiting_approval."""
    _safe_scan_and_capability(store, w)
    op_id = _create_op(c, w, key)
    s = _post(c, f"/api/v1/operations/{op_id}/scan", {}, f"{key}-scan")
    assert s.status_code == 202, s.text
    _dispatch(store, settings)
    d = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
    assert d["status"] == "awaiting_approval", d
    return {"operation_id": op_id, "detail": d}


def _apply(c, op_id: str, approval: dict, key: str) -> dict:
    ap = _post(
        c,
        f"/api/v1/operations/{op_id}/apply",
        {
            "expected_version": approval["expected_version"],
            "approval_id": approval["id"],
        },
        f"{key}-apply",
    )
    assert ap.status_code == 202, ap.text
    return ap.json()


def _to_applying(
    c, store: Store, settings: Settings, w: dict, key: str
) -> dict:
    """create→scan→dispatch→approval→apply까지 — commands 발행 상태."""
    world = _to_awaiting_approval(c, store, settings, w, key)
    op_id = world["operation_id"]
    approval = _approve(c, op_id, key)
    _apply(c, op_id, approval, key)
    return {"operation_id": op_id, "detail": world["detail"], "approval": approval}


def _bind_targets(store: Store, w: dict, op_id: str) -> None:
    """operation targets를 머신 인덱스에 매핑하고 command id를 붙인다."""
    targets = store.list_operation_targets(
        w["org_id"], operation_id=op_id, limit=100
    )
    by_machine: dict[int, dict] = {}
    for i, mid in enumerate(w["machine_ids"]):
        t = next(
            t for t in targets if str(t.get("machine_id")) == mid
        )
        cmd = store.get_command_by_target(w["org_id"], str(t["id"]))
        assert cmd is not None
        by_machine[i] = {"target": t, "command_id": str(cmd["id"])}
    w["targets_by_machine"] = by_machine


def _claim(c, w: dict, machine_index: int) -> dict:
    cmd_id = w["targets_by_machine"][machine_index]["command_id"]
    r = c.post(
        f"/api/v1/commands/{cmd_id}/claim",
        json={},
        headers={
            "Authorization": f"Bearer {w['connector_plains'][machine_index]}"
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def _grant(
    c,
    w: dict,
    machine_index: int,
    op: dict,
    claim: dict,
    *,
    purpose: str = "apply",
    step_key: str = "install",
    plan_hash: str | None = None,
    expected_hash: str | None = None,
) -> dict:
    target = w["targets_by_machine"][machine_index]["target"]
    cmd_id = w["targets_by_machine"][machine_index]["command_id"]
    r = c.post(
        f"/api/v1/commands/{cmd_id}/authorize-write",
        json={
            "fencing_token": claim["fencing_token"],
            "plan_hash": plan_hash or op["plan_hash"],
            "purpose": purpose,
            "step_key": step_key,
            "expected_configuration_hash": (
                expected_hash
                if expected_hash is not None
                else str(target["expected_configuration_hash"])
            ),
            "recovery_epoch": 1,
        },
        headers={
            "Authorization": f"Bearer {w['connector_plains'][machine_index]}"
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def _results(c, w: dict, machine_index: int, claim: dict, body: dict, key: str):
    cmd_id = w["targets_by_machine"][machine_index]["command_id"]
    return c.post(
        f"/api/v1/commands/{cmd_id}/results",
        json=body,
        headers={
            "Authorization": f"Bearer {w['connector_plains'][machine_index]}",
            "Idempotency-Key": key,
        },
    )


def _results_body(
    claim: dict,
    *,
    verified: bool,
    after_hash: str,
    step_status: str = "succeeded",
    ref_prefix: str = "artifact",
) -> dict:
    token = claim["fencing_token"]
    return {
        "fencing_token": claim["fencing_token"],
        "steps": [{"step_key": "install", "status": step_status, "detail": "done"}],
        "before": {
            "configuration_hash": "cfg-before",
            "ref": f"{ref_prefix}:before-{token}",
        },
        "after": {
            "configuration_hash": after_hash,
            "ref": f"{ref_prefix}:after-{token}",
        },
        "requery": {
            "configuration_hash": after_hash if verified else "cfg-DIFFERENT",
            "evidence_ref": "evidence:requery" if verified else "",
            "verified": verified,
        },
        "result_refs": [f"{ref_prefix}:after-{token}"],
    }


def _conn_headers(w: dict, machine_index: int) -> dict[str, str]:
    return {"Authorization": f"Bearer {w['connector_plains'][machine_index]}"}
