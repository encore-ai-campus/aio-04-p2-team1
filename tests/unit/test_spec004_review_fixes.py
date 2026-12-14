"""spec 004 adversarial-review 수정 회귀 테스트.

- F1: 기존 DB의 change_operations.merge_proposal_id 컬럼 마이그레이션.
- F2: conflict-check job 재시도 멱등성(completed 조기 반환 + 재실행 시
  conflicts 교체).
- F3: 대량 스냅샷에서의 분류 완주 + 역참조 인덱스.
- F7: normalize_endpoint 비정형 입력·민감 query 마스킹.
"""

from __future__ import annotations

import json
import sqlite3

from agentcenter.services import conflict_check as check_svc
from agentcenter.services import conflict_rules as rules
from agentcenter.store.db import Store


def _org_source(store: Store, name: str = "OrgR") -> tuple[str, str]:
    org = store.create_organization(name)
    source = store.create_source(
        organization_id=str(org["id"]), source_url="https://example.com"
    )
    return str(org["id"]), str(source["id"])


def _version(
    store: Store,
    org_id: str,
    source_id: str,
    *,
    name: str,
    source_ref: str,
    content_hash: str,
    manifest: dict | None = None,
    permissions: list | None = None,
    dependencies: list | None = None,
):
    asset = store.create_asset(
        organization_id=org_id,
        source_id=source_id,
        name=name,
        asset_type="skill",
        provider="acme",
        license="MIT",
    )
    version = store.create_asset_version(
        asset_id=str(asset["id"]),
        source_ref=source_ref,
        content_hash=content_hash,
        manifest=manifest or {},
        permissions=permissions or [],
        dependencies=dependencies or [],
    )
    return asset, version


def _check_world(store: Store, candidate_count: int = 3) -> dict:
    """대상 1 + 후보 N 버전의 스냅샷 세계."""
    org_id, source_id = _org_source(store)
    machine = store.create_machine(org_id, "r-box", os="linux")
    mid = str(machine["id"])

    _ta, tver = _version(
        store,
        org_id,
        source_id,
        name="target",
        source_ref="t@1",
        content_hash="h-t",
        manifest={"commands": ["deploy"], "policy": {"approval": "require"}},
        permissions=["command:deploy"],
        dependencies=["mcp:shared"],
    )
    entries = [{"asset_version_id": str(tver["id"]), "name": "target"}]
    installs = [
        {"asset_version_id": str(tver["id"]), "native_id": "target", "enabled": True}
    ]
    vids = [str(tver["id"])]
    for i in range(candidate_count):
        _ca, cver = _version(
            store,
            org_id,
            source_id,
            name=f"cand-{i}",
            source_ref=f"c{i}@1",
            content_hash=f"h-c{i}",
            manifest={
                "commands": ["deploy", f"cmd{i}"],
                "policy": {"approval": "forbid"},
            },
            permissions=["command:deploy"],
            dependencies=["mcp:shared"],
        )
        vid = str(cver["id"])
        vids.append(vid)
        entries.append({"asset_version_id": vid, "name": f"cand-{i}"})
        installs.append(
            {"asset_version_id": vid, "native_id": f"cand-{i}", "enabled": True}
        )
    snap = store.create_inventory_snapshot(
        organization_id=org_id,
        machine_id=mid,
        configuration_hash="cfg-r",
        entries=entries,
    )
    store.create_installed_assets(str(snap["id"]), installs)
    return {
        "org_id": org_id,
        "snapshot_id": str(snap["id"]),
        "target_version_id": vids[0],
        "candidate_version_ids": vids[1:],
    }


# ---- F1: merge_proposal_id 컬럼 마이그레이션 ----


def test_legacy_db_without_merge_proposal_id_is_migrated(tmp_path) -> None:
    """spec 002/003 시절 DB(change_operations에 merge_proposal_id 없음)를
    다시 열면 _ensure_pre_schema_columns가 컬럼을 보강하고
    create_change_operation이 성공한다."""
    path = tmp_path / "legacy.db"
    store = Store(path)
    org_id, _sid = _org_source(store, "OrgLegacy")
    store.close()

    # fix 이전 스키마 시뮬레이션 — 컬럼 제거.
    conn = sqlite3.connect(str(path))
    conn.execute("ALTER TABLE change_operations DROP COLUMN merge_proposal_id")
    conn.commit()
    conn.close()

    store2 = Store(path)
    try:
        cols = {
            str(r[1])
            for r in store2._conn.execute("PRAGMA table_info(change_operations)")
        }
        assert "merge_proposal_id" in cols
        op = store2.create_change_operation(
            organization_id=org_id,
            action="install",
            merge_proposal_id="prop-1",
        )
        assert op["merge_proposal_id"] == "prop-1"
    finally:
        store2.close()


# ---- F2: conflict-check job 멱등성 ----


def test_conflict_check_completed_job_retry_is_noop(tmp_path) -> None:
    """완료된 check의 job 재실행은 conflicts를 다시 만들지 않는다 —
    검토 상태(review_status)도 보존된다."""
    store = Store(tmp_path / "cc.db")
    try:
        w = _check_world(store)
        created = check_svc.create_conflict_check(
            store,
            organization_id=w["org_id"],
            snapshot_id=w["snapshot_id"],
            asset_version_id=w["target_version_id"],
        )
        check = created["check"]
        check_id = str(check["id"])
        first = check_svc.run_conflict_check(store, None, check)
        assert first["status"] == "completed"
        before = store.list_conflicts(w["org_id"], check_id=check_id, limit=5000)
        assert before, "1차 실행에 conflicts가 없다"

        # 검토 상태 변경을 시뮬레이션 — 재실행이 이를 지우면 안 된다.
        victim = before[0]
        store.update_conflict_review(str(victim["id"]), review_status="dismissed")

        second = check_svc.run_conflict_check(store, None, first)
        assert second["status"] == "completed"
        after = store.list_conflicts(w["org_id"], check_id=check_id, limit=5000)
        assert len(after) == len(before), "재시도가 conflicts를 중복 생성했다"
        assert {str(c["id"]) for c in after} == {str(c["id"]) for c in before}
        assert (
            store.get_conflict_check(check_id) is not None
        )
        still = store._conn.execute(
            "SELECT review_status FROM conflicts WHERE id=?", (str(victim["id"]),)
        ).fetchone()
        assert str(still["review_status"]) == "dismissed"
    finally:
        store.close()


def test_conflict_check_rerun_replaces_partial_results(tmp_path) -> None:
    """failed/running 재실행은 이전 시도의 잔여 conflicts를 지우고
    동일 결과로 교체한다 — 중복 누적이 없다."""
    store = Store(tmp_path / "cc2.db")
    try:
        w = _check_world(store)
        created = check_svc.create_conflict_check(
            store,
            organization_id=w["org_id"],
            snapshot_id=w["snapshot_id"],
            asset_version_id=w["target_version_id"],
        )
        check = created["check"]
        check_id = str(check["id"])

        # 이전 실패 시도의 잔여 행 시뮬레이션 — 같은 check_id의 stale 행.
        store.create_conflict(
            organization_id=w["org_id"],
            check_id=check_id,
            kind="config",
            left_ref="stale:left",
            right_ref="stale:right",
            evidence={"stale": True},
            severity="low",
        )
        # running 상태로 되돌려 재시도 경로를 탄다.
        store.update_conflict_check(check_id, status="running")

        done = check_svc.run_conflict_check(store, None, check)
        assert done["status"] == "completed"
        rows = store.list_conflicts(w["org_id"], check_id=check_id, limit=5000)
        assert not any(
            str(c.get("left_ref") or "").startswith("stale:") for c in rows
        ), "이전 시도의 잔여 conflicts가 남아 있다"
        kinds = {str(c.get("kind") or "") for c in rows}
        assert {"config", "policy", "dependency"} <= kinds
    finally:
        store.close()


# ---- F3: 대량 스냅샷 완주 + 결과 동일성 ----


def test_conflict_check_large_snapshot_completes(tmp_path) -> None:
    """후보 40건(대상 대비 40쌍) 스냅샷에서도 분류가 완주하고
    각 후보별 상충이 누락 없이 기록된다."""
    store = Store(tmp_path / "cc3.db")
    try:
        w = _check_world(store, candidate_count=40)
        created = check_svc.create_conflict_check(
            store,
            organization_id=w["org_id"],
            snapshot_id=w["snapshot_id"],
            asset_version_id=w["target_version_id"],
        )
        check = created["check"]
        done = check_svc.run_conflict_check(store, None, check)
        assert done["status"] == "completed"
        rows = store.list_conflicts(
            w["org_id"], check_id=str(check["id"]), limit=5000
        )
        # 후보마다 config(공유 명령)·policy·dependency 상충 1건씩 = 40×3.
        pair_rows = [
            r
            for r in rows
            if str(r.get("review_status") or "") != "noted"
        ]
        assert len(pair_rows) == 40 * 3, (
            f"expected 120 pair conflicts, got {len(pair_rows)}"
        )
        # dependency evidence의 reverse_refs는 조직 설치 자산을 포함한다.
        dep = next(r for r in rows if r["kind"] == "dependency")
        evidence = dep["evidence"]
        if isinstance(evidence, str):
            evidence = json.loads(evidence)
        assert evidence["shared_dependencies"] == ["mcp:shared"]
        assert evidence["reverse_refs"], "reverse_refs가 비어 있다"
    finally:
        store.close()


# ---- F7: normalize_endpoint ----


def test_normalize_endpoint_masks_sensitive_query() -> None:
    out = rules.normalize_endpoint(
        "https://EXAMPLE.com:443/sse?token=abc123&ok=1&sig=zzz"
    )
    assert out == "https://example.com/sse?token=%2A%2A%2A&ok=1&sig=%2A%2A%2A"
    assert "abc123" not in out and "zzz" not in out


def test_normalize_endpoint_malformed_port_falls_back_without_leak() -> None:
    """비정형 포트로 parts.port가 ValueError를 던져도 전체 정규화가
    죽지 않고, userinfo·민감 query는 노출되지 않는다."""
    out = rules.normalize_endpoint("https://user:pw@example.com:bad/x?token=sec")
    assert "sec" not in out and "pw" not in out
    assert out.startswith("https://example.com:bad/x")
    assert "token=" in out  # 키는 남기고 값만 마스킹
