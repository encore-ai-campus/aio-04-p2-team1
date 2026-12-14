"""US5 단위 테스트 — operations 계획 검증·plan_hash·스캔 정책 평가.

- T047 대응: action enum·scope 검증, expected_snapshot_id 필수,
  미검증 capability 쓰기 차단 원칙(deny-by-default).
- target materialization: machine/client/project/scope 서버 검증,
  expected_configuration_hash를 스냅샷에서 결합.
- 스캔 평가: awaiting_approval(completed+complete+low+verified_auto) vs
  blocked(고위험·미검증 capability·스캔 실패) 경로.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from agentcenter.config import Settings
from agentcenter.services.operations import (
    JOB_KIND,
    OperationError,
    compute_plan_hash,
    create_operation,
    evaluate_operation,
    finalize_operation_scan,
    request_scan,
)
from agentcenter.services.rules import RULE_SET_VERSION
from agentcenter.store.db import Store
from agentcenter.workers.jobs import registered_kinds


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "ops.db")
    yield s
    s.close()


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    return Settings(
        mode="debug",
        db_path=tmp_path / "ops.db",
        artifact_root=tmp_path / "artifacts",
    )


@pytest.fixture()
def world(store: Store):
    """조직·머신·프로젝트·스냅샷·자산 버전 fixture."""
    org = store.create_organization("OrgOps")
    org_id = str(org["id"])
    machine = store.create_machine(org_id, "mac-1")
    machine_id = str(machine["id"])
    project = store.create_project(org_id, "proj-1")
    project_id = str(project["id"])
    snap = store.create_inventory_snapshot(
        organization_id=org_id,
        machine_id=machine_id,
        configuration_hash="cfg-hash-1",
    )
    snapshot_id = str(snap["id"])
    source = store.create_source(organization_id=org_id, source_url="https://example.com")
    asset = store.create_asset(
        organization_id=org_id,
        source_id=str(source["id"]),
        name="tool",
        asset_type="skill",
    )
    version = store.create_asset_version(
        asset_id=str(asset["id"]),
        source_ref="https://example.com/repo/archive.zip",
        content_hash="content-hash-1",
    )
    return {
        "org_id": org_id,
        "machine_id": machine_id,
        "project_id": project_id,
        "snapshot_id": snapshot_id,
        "version_id": str(version["id"]),
        "version": version,
    }


def _create(store: Store, w: dict, **overrides):
    kwargs = {
        "organization_id": w["org_id"],
        "action": "install",
        "asset_version_id": w["version_id"],
        "expected_snapshot_id": w["snapshot_id"],
        "targets": [
            {
                "machine_id": w["machine_id"],
                "scope": "project",
                "project_id": w["project_id"],
            }
        ],
        "created_by": "user:test",
    }
    kwargs.update(overrides)
    return create_operation(store, **kwargs)


def _safe_scan_report(store: Store, w: dict, **overrides) -> dict:
    """completed+complete+low 스캔 보고 — 정책 평가의 안전 입력."""
    fields = {
        "organization_id": w["org_id"],
        "asset_version_id": w["version_id"],
        "content_hash": "content-hash-1",
        "rule_version": RULE_SET_VERSION,
        "status": "completed",
        "risk": "low",
        "completeness": "complete",
    }
    fields.update(overrides)
    report = store.create_scan_report(**fields)
    return (
        store.update_scan_report(
            str(report["id"]),
            status=str(fields["status"]),
            risk=str(fields["risk"]),
            completeness=str(fields["completeness"]),
        )
        or report
    )


def _verified_capability(store: Store, w: dict, action: str = "install") -> None:
    store.upsert_capability_record(
        organization_id=w["org_id"],
        client_family="",
        action=action,
        support_level="verified_auto",
        verified=True,
    )


# ---------- 생성 검증 ----------


def test_create_operation_success(store, world):
    result = _create(store, world)
    op = result["operation"]
    assert op["status"] == "planned"
    assert op["version"] == 1
    assert op["action"] == "install"
    assert len(op["plan_hash"]) == 64
    int(op["plan_hash"], 16)  # hex
    targets = result["targets"]
    assert len(targets) == 1
    t = targets[0]
    assert t["machine_id"] == world["machine_id"]
    assert t["project_id"] == world["project_id"]
    assert t["scope"] == "project"
    assert t["expected_snapshot_id"] == world["snapshot_id"]
    # expected_configuration_hash는 스냅샷의 configuration_hash 결합(T051)
    assert t["expected_configuration_hash"] == "cfg-hash-1"
    assert t["status"] == "pending"


def test_create_operation_all_actions(store, world):
    for action in ("install", "remove", "enable", "disable", "disconnect"):
        result = _create(store, world, action=action)
        assert result["operation"]["action"] == action


def test_create_operation_rejects_bad_action(store, world):
    for bad in ("merge_apply", "exec", "", "INSTALL"):
        with pytest.raises(OperationError) as ei:
            _create(store, world, action=bad)
        assert ei.value.reason == "validation_failed"


def test_create_operation_requires_expected_snapshot(store, world):
    for bad in ("", None, 123):
        with pytest.raises(OperationError) as ei:
            _create(store, world, expected_snapshot_id=bad)
        assert ei.value.reason == "validation_failed"


def test_create_operation_requires_targets(store, world):
    for bad in (None, [], "x"):
        with pytest.raises(OperationError) as ei:
            _create(store, world, targets=bad)
        assert ei.value.reason == "validation_failed"


def test_create_operation_rejects_bad_scope(store, world):
    with pytest.raises(OperationError) as ei:
        _create(
            store,
            world,
            targets=[{"machine_id": world["machine_id"], "scope": "cluster"}],
        )
    assert ei.value.reason == "validation_failed"


def test_project_scope_requires_project_id(store, world):
    with pytest.raises(OperationError) as ei:
        _create(
            store,
            world,
            targets=[{"machine_id": world["machine_id"], "scope": "project"}],
        )
    assert ei.value.reason == "validation_failed"


def test_allowed_scopes_accepted(store, world):
    for scope in ("user", "project", "local", "workspace"):
        target = {"machine_id": world["machine_id"], "scope": scope}
        if scope == "project":
            target["project_id"] = world["project_id"]
        result = _create(store, world, targets=[target])
        assert result["targets"][0]["scope"] == scope


def test_create_operation_not_found_paths(store, world):
    # 미존재 asset_version / snapshot / machine
    with pytest.raises(OperationError) as ei:
        _create(store, world, asset_version_id="nope")
    assert ei.value.reason == "not_found"
    with pytest.raises(OperationError) as ei:
        _create(store, world, expected_snapshot_id="nope")
    assert ei.value.reason == "not_found"
    with pytest.raises(OperationError) as ei:
        _create(store, world, targets=[{"machine_id": "nope"}])
    assert ei.value.reason == "not_found"
    with pytest.raises(OperationError) as ei:
        _create(store, world, targets=[{"machine_id": world["machine_id"], "project_id": "nope"}])
    assert ei.value.reason == "not_found"


def test_cross_org_resources_hidden(store, world):
    other = store.create_organization("OrgOther")
    other_machine = store.create_machine(str(other["id"]), "mac-x")
    with pytest.raises(OperationError) as ei:
        _create(store, world, targets=[{"machine_id": str(other_machine["id"])}])
    assert ei.value.reason == "not_found"


def test_duplicate_targets_deduped(store, world):
    target = {"machine_id": world["machine_id"], "scope": "user"}
    result = _create(store, world, targets=[target, dict(target)])
    assert len(result["targets"]) == 1


def test_client_installation_validation(store, world):
    """client_id는 같은 머신의 설치여야 한다 — 다른 머신·미존재는 거부."""
    other_machine = store.create_machine(world["org_id"], "mac-2")
    now = "2026-01-01T00:00:00+00:00"
    with store.tx() as c:
        c.execute(
            "INSERT INTO client_installations(id,organization_id,machine_id,"
            "provider_family,client_name,client_version,surface,scope,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                "cli-1",
                world["org_id"],
                str(other_machine["id"]),
                "mcp",
                "client-a",
                "1.0",
                "app",
                "user",
                now,
                now,
            ),
        )
    # 다른 머신의 client → validation_failed
    with pytest.raises(OperationError) as ei:
        _create(
            store,
            world,
            targets=[{"machine_id": world["machine_id"], "client_id": "cli-1"}],
        )
    assert ei.value.reason == "validation_failed"
    # 올바른 머신 + 존재 client → 허용
    with store.tx() as c:
        c.execute(
            "INSERT INTO client_installations(id,organization_id,machine_id,"
            "provider_family,client_name,client_version,surface,scope,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                "cli-2",
                world["org_id"],
                world["machine_id"],
                "mcp",
                "client-b",
                "1.0",
                "app",
                "user",
                now,
                now,
            ),
        )
    result = _create(
        store,
        world,
        targets=[{"machine_id": world["machine_id"], "client_id": "cli-2"}],
    )
    assert result["targets"][0]["client_id"] == "cli-2"
    # 미존재 client → not_found
    with pytest.raises(OperationError) as ei:
        _create(
            store,
            world,
            targets=[{"machine_id": world["machine_id"], "client_id": "nope"}],
        )
    assert ei.value.reason == "not_found"


# ---------- plan_hash ----------


def test_plan_hash_deterministic(store, world):
    r1 = _create(store, world)
    r2 = _create(store, world)
    # 서로 다른 operation이어도 동일 입력 → 동일 plan_hash(결정적).
    assert r1["operation"]["plan_hash"] == r2["operation"]["plan_hash"]


def test_plan_hash_sensitive_to_inputs(store, world):
    base = _create(store, world)["operation"]["plan_hash"]
    # 대상 변경 → 다른 해시
    other_machine = store.create_machine(world["org_id"], "mac-9")
    diff_target = _create(store, world, targets=[{"machine_id": str(other_machine["id"])}])[
        "operation"
    ]["plan_hash"]
    assert diff_target != base
    # action 변경 → 다른 해시
    diff_action = _create(store, world, action="remove")["operation"]["plan_hash"]
    assert diff_action != base
    # 생성 주체(권한) 변경 → 다른 해시
    diff_actor = _create(store, world, created_by="user:other")["operation"]["plan_hash"]
    assert diff_actor != base


def test_compute_plan_hash_direct(store, world):
    targets = [
        {
            "machine_id": world["machine_id"],
            "client_id": "",
            "project_id": "",
            "scope": "user",
            "expected_snapshot_id": world["snapshot_id"],
            "expected_configuration_hash": "cfg-hash-1",
        }
    ]
    h1 = compute_plan_hash(
        organization_id=world["org_id"],
        action="install",
        asset_version_id=world["version_id"],
        content_hash="content-hash-1",
        expected_snapshot_id=world["snapshot_id"],
        configuration_hash="cfg-hash-1",
        created_by="user:test",
        targets=targets,
    )
    h2 = compute_plan_hash(
        organization_id=world["org_id"],
        action="install",
        asset_version_id=world["version_id"],
        content_hash="content-hash-1",
        expected_snapshot_id=world["snapshot_id"],
        configuration_hash="cfg-hash-1",
        created_by="user:test",
        targets=list(reversed(targets)),
    )
    assert h1 == h2  # 대상 순서 무관 — 정규화 정렬


# ---------- 스캔 접수·상태 기계 ----------


def test_request_scan_transitions_and_enqueues(store, world):
    result = _create(store, world)
    op_id = str(result["operation"]["id"])
    out = request_scan(store, organization_id=world["org_id"], operation_id=op_id)
    assert out["operation"]["status"] == "scanning"
    assert out["operation"]["version"] == 2
    job = out["job"]
    assert job["kind"] == JOB_KIND
    assert str(job["resource_id"]) == op_id
    assert str(job["organization_id"]) == world["org_id"]
    # JOB_KIND가 레지스트리에 자기등록됐는지 확인
    assert JOB_KIND in registered_kinds()


def test_request_scan_rejects_non_planned(store, world):
    result = _create(store, world)
    op_id = str(result["operation"]["id"])
    request_scan(store, organization_id=world["org_id"], operation_id=op_id)
    # 두 번째 스캔 요청 — 이미 scanning → invalid_state(중복 job 없음)
    with pytest.raises(OperationError) as ei:
        request_scan(store, organization_id=world["org_id"], operation_id=op_id)
    assert ei.value.reason == "invalid_state"


def test_request_scan_not_found_and_cross_org(store, world):
    with pytest.raises(OperationError) as ei:
        request_scan(store, organization_id=world["org_id"], operation_id="nope")
    assert ei.value.reason == "not_found"
    other = store.create_organization("OrgOther")
    result = _create(store, world)
    with pytest.raises(OperationError) as ei:
        request_scan(
            store,
            organization_id=str(other["id"]),
            operation_id=str(result["operation"]["id"]),
        )
    assert ei.value.reason == "not_found"


# ---------- 정책 평가 ----------


def _scanning_op(store, world):
    result = _create(store, world)
    out = request_scan(
        store, organization_id=world["org_id"], operation_id=str(result["operation"]["id"])
    )
    return out["operation"]


def test_evaluate_awaiting_approval(store, settings, world):
    """안전 스캔(completed+complete+low)+verified_auto capability →
    awaiting_approval."""
    _safe_scan_report(store, world)
    _verified_capability(store, world)
    op = _scanning_op(store, world)
    finalized = finalize_operation_scan(store, settings, op, job_id="job-1")
    assert finalized["status"] == "awaiting_approval"
    assert finalized["version"] == op["version"] + 1


def test_evaluate_blocked_without_capability(store, settings, world):
    """스캔이 안전해도 verified_auto capability가 없으면 deny-by-default
    → blocked(미검증 capability 쓰기 차단 원칙)."""
    _safe_scan_report(store, world)
    op = _scanning_op(store, world)
    result = evaluate_operation(store, settings, op)
    assert result["status"] == "blocked"
    assert "capability_unverified" in result["reasons"]


def test_evaluate_blocked_unsafe_scan(store, settings, world):
    """고위험 스캔은 capability가 있어도 blocked — unknown/고위험을
    안전으로 변환하지 않는다."""
    _safe_scan_report(store, world, risk="high")
    _verified_capability(store, world)
    op = _scanning_op(store, world)
    result = evaluate_operation(store, settings, op)
    assert result["status"] == "blocked"
    assert any(r.startswith("scan_not_safe") for r in result["reasons"])


def test_evaluate_blocked_failed_scan(store, settings, world):
    """스캔 실패(failed/unknown)는 blocked — 재사용 가능한 완료 스캔이
    없으면 execute_scan이 artifact_missing으로 failed 보고서를 남긴다."""
    _verified_capability(store, world)
    op = _scanning_op(store, world)
    finalized = finalize_operation_scan(store, settings, op, job_id="job-2")
    assert finalized["status"] == "blocked"
    # 실패 보고서가 scan_reports에 보존됐는지 확인
    reports = store.list_scan_reports(world["org_id"], asset_version_id=world["version_id"])
    assert reports and reports[0]["status"] == "failed"
    assert reports[0]["risk"] == "unknown"


def test_evaluate_reuses_matching_scan(store, settings, world):
    """content_hash+rule_version이 결합된 완료 스캔은 재실행 없이 재사용."""
    _safe_scan_report(store, world)
    _verified_capability(store, world)
    before = len(store.list_scan_reports(world["org_id"], asset_version_id=world["version_id"]))
    op = _scanning_op(store, world)
    result = evaluate_operation(store, settings, op)
    assert result["status"] == "awaiting_approval"
    after = store.list_scan_reports(world["org_id"], asset_version_id=world["version_id"])
    assert len(after) == before  # 새 스캔 행을 만들지 않았다


def test_evaluate_stale_scan_not_reused(store, settings, world):
    """UT-014 — content_hash가 다른 완료 스캔은 재사용 불가 → 새 스캔
    실행(artifact 없음 → failed) → blocked."""
    _safe_scan_report(store, world, content_hash="other-hash")
    _verified_capability(store, world)
    op = _scanning_op(store, world)
    finalized = finalize_operation_scan(store, settings, op)
    assert finalized["status"] == "blocked"


def test_finalize_ignores_non_scanning(store, settings, world):
    """scanning이 아닌 operation은 평가·전이 없이 그대로 반환."""
    result = _create(store, world)
    op = result["operation"]
    finalized = finalize_operation_scan(store, settings, op)
    assert finalized["status"] == "planned"


def test_disconnect_is_plan_only(store, world):
    """FR-015 — disconnect도 계획+스캔 연계까지만. 원격 삭제·토큰 폐기
    등 부수 효과는 이 계층에 존재하지 않는다(계약상 action 수용 확인)."""
    result = _create(store, world, action="disconnect")
    op = result["operation"]
    assert op["status"] == "planned"
    assert op["action"] == "disconnect"
