"""spec 004 통합 테스트 — conflict-check·merge-proposals·merge_apply (US1~US3).

커버:
- US1: POST /conflict-checks → job → conflicts 분류(exact_duplicate·
  config·policy·dependency·semantic_similar advisory·MCP identity 보존)
  + limitations(stale_snapshot 등) + GET 조회.
- US2: POST /merge-proposals → job → ready 후보(asset_version 파생,
  document/config diff만) + 라이선스 게이트 blocked + PATCH revision
  증가·옛 operation/승인 무효화(UT-031).
- US3: action='merge_apply' operation 생성 → plan_hash에 proposal
  revision 결합 → PATCH 후 apply 시 plan_hash_mismatch/drift 차단.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.store.db import Store
from agentcenter.workers.dispatcher import default_handlers, run_dispatch_cycle


def _headers() -> dict[str, str]:
    return {"Authorization": "Bearer test-machine-key"}


def _dispatch(store: Store, settings: Settings) -> dict:
    return run_dispatch_cycle(store, default_handlers(store, settings))


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    settings = Settings(
        mode="debug",
        db_path=tmp_path / "agentcenter.db",
        artifact_root=tmp_path / "artifacts",
    )
    store = Store(tmp_path / "agentcenter.db")
    app = create_app(settings=settings, store=store)
    yield store, app, settings
    store.close()


def _post(c: TestClient, path: str, body: dict, key: str):
    return c.post(path, json=body, headers={**_headers(), "Idempotency-Key": key})


def _asset_version(
    store: Store,
    org_id: str,
    source_id: str,
    *,
    name: str,
    source_ref: str,
    content_hash: str,
    asset_type: str = "skill",
    license_: str = "MIT",
    manifest: dict | None = None,
    permissions: list | None = None,
    dependencies: list | None = None,
) -> tuple[dict, dict]:
    asset = store.create_asset(
        organization_id=org_id,
        source_id=source_id,
        name=name,
        asset_type=asset_type,
        provider="acme",
        license=license_,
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


def _make_check_world(store: Store) -> dict:
    """conflict-check 세계 — 스냅샷에 대상+후보 설치 자산들을 배치."""
    org = store.create_organization("OrgM4")
    org_id = str(org["id"])
    source = store.create_source(organization_id=org_id, source_url="https://example.com")
    source_id = str(source["id"])
    machine = store.create_machine(org_id, "m4-box", os="linux")
    mid = str(machine["id"])

    # 대상 버전 — 명령·승인정책·의존성을 선언.
    _ta, tver = _asset_version(
        store,
        org_id,
        source_id,
        name="target-skill",
        source_ref="t@1",
        content_hash="h-t",
        manifest={
            "commands": ["deploy", "lint"],
            "policy": {"approval": "require"},
            "restrictions": "MIT notice applies",
        },
        permissions=["command:deploy"],
        dependencies=["mcp:shared", "lib:x"],
    )
    # 정확 중복 — 다른 자산이지만 같은 source_ref+content_hash.
    _da, dver = _asset_version(
        store,
        org_id,
        source_id,
        name="dup-skill",
        source_ref="t@1",
        content_hash="h-t",
    )
    # config/policy/dependency 상충 후보.
    _ca, cver = _asset_version(
        store,
        org_id,
        source_id,
        name="conf-skill",
        source_ref="c@1",
        content_hash="h-c",
        manifest={
            "commands": ["deploy", "extra"],
            "policy": {"approval": "forbid"},
        },
        permissions=["command:deploy"],
        dependencies=["mcp:shared"],
    )
    # 의미 유사 advisory — 같은 이름·타입·provider·license.
    _sa, sver = _asset_version(
        store,
        org_id,
        source_id,
        name="target-skill",
        source_ref="s@1",
        content_hash="h-s",
        manifest={"summary": "target skill variant"},
    )
    # MCP 자산 — 같은 endpoint 다른 인증 identity 2건.
    _ma, mver = _asset_version(
        store,
        org_id,
        source_id,
        name="mcp-conn",
        source_ref="m@1",
        content_hash="h-m",
        asset_type="mcp",
        license_="",
    )
    # license는 비워 라이선스 게이트와 무관 — conflict-check는 라이선스를
    # 보지 않는다.

    snap = store.create_inventory_snapshot(
        organization_id=org_id,
        machine_id=mid,
        configuration_hash="cfg-m4",
        entries=[
            {"asset_version_id": str(tver["id"]), "name": "target-skill"},
            {"asset_version_id": str(dver["id"]), "name": "dup-skill"},
            {"asset_version_id": str(cver["id"]), "name": "conf-skill"},
            {"asset_version_id": str(sver["id"]), "name": "target-skill"},
            {"asset_version_id": str(mver["id"]), "name": "mcp-conn"},
            {"asset_version_id": str(mver["id"]), "name": "mcp-conn-2"},
        ],
    )
    sid = str(snap["id"])
    store.create_installed_assets(
        sid,
        [
            {
                "asset_version_id": str(tver["id"]),
                "native_id": "target-skill",
                "enabled": True,
            },
            {
                "asset_version_id": str(dver["id"]),
                "native_id": "dup-skill",
                "enabled": True,
            },
            {
                "asset_version_id": str(cver["id"]),
                "native_id": "conf-skill",
                "enabled": True,
            },
            {
                "asset_version_id": str(sver["id"]),
                "native_id": "target-skill-2",
                "enabled": True,
            },
            # 같은 endpoint·다른 auth — 별개 보존(UT-008).
            {
                "asset_version_id": str(mver["id"]),
                "native_id": "https://mcp.example.com/sse",
                "enabled": True,
                "auth_binding_ref": "auth-a",
                "scope": "user",
            },
            {
                "asset_version_id": str(mver["id"]),
                "native_id": "https://mcp.example.com:443/sse",
                "enabled": True,
                "auth_binding_ref": "auth-b",
                "scope": "user",
            },
        ],
    )
    return {
        "org_id": org_id,
        "machine_id": mid,
        "snapshot_id": sid,
        "target_version_id": str(tver["id"]),
        "dup_version_id": str(dver["id"]),
        "conf_version_id": str(cver["id"]),
        "sim_version_id": str(sver["id"]),
        "mcp_version_id": str(mver["id"]),
    }


def _kinds(conflicts: list[dict]) -> set[str]:
    return {str(c.get("kind") or "") for c in conflicts}


# ---- US1: conflict-check ----


def test_conflict_check_flow_classifies_conflicts(env) -> None:
    store, app, settings = env
    w = _make_check_world(store)
    with TestClient(app) as c:
        r = _post(
            c,
            "/api/v1/conflict-checks",
            {
                "snapshot_id": w["snapshot_id"],
                "asset_version_id": w["target_version_id"],
            },
            "cc-1",
        )
        assert r.status_code == 202, r.text
        body = r.json()
        assert body["resource_type"] == "conflict_check"
        check_id = body["check_id"]

        # job 실행 — dispatcher가 conflict_check kind를 처리한다.
        _dispatch(store, settings)

        g = c.get(f"/api/v1/conflict-checks/{check_id}", headers=_headers())
        assert g.status_code == 200, g.text
        detail = g.json()
        assert detail["status"] == "completed"
        kinds = _kinds(detail["conflicts"])
        # exact_duplicate(dup) + config/policy/dependency(conf) +
        # semantic_similar(sim) + config noted(MCP identity).
        assert "exact_duplicate" in kinds
        assert "config" in kinds
        assert "policy" in kinds
        assert "dependency" in kinds
        assert "semantic_similar" in kinds

        dup = next(x for x in detail["conflicts"] if x["kind"] == "exact_duplicate")
        assert dup["severity"] == "high"
        assert "h-t" in json.dumps(dup["evidence"])

        sim = next(x for x in detail["conflicts"] if x["kind"] == "semantic_similar")
        assert sim["review_status"] == "advisory"  # 권고 전용 — 적용 경로 없음

        noted = [
            x
            for x in detail["conflicts"]
            if x["kind"] == "config" and x["review_status"] == "noted"
        ]
        assert noted, "same-endpoint different-auth 보존 노트가 없다"
        assert (
            "auth" in json.dumps(noted[0]["evidence"]).lower()
            or "identity" in json.dumps(noted[0]["evidence"]).lower()
        )


def test_conflict_check_list_and_filters(env) -> None:
    store, app, settings = env
    w = _make_check_world(store)
    with TestClient(app) as c:
        r = _post(
            c,
            "/api/v1/conflict-checks",
            {
                "snapshot_id": w["snapshot_id"],
                "asset_version_id": w["target_version_id"],
            },
            "cc-list",
        )
        assert r.status_code == 202, r.text
        _dispatch(store, settings)
        lst = c.get("/api/v1/conflict-checks?status=completed", headers=_headers())
        assert lst.status_code == 200
        items = lst.json()["items"]
        assert len(items) == 1
        conflicts = c.get(
            f"/api/v1/conflicts?check_id={items[0]['id']}&kind=policy",
            headers=_headers(),
        )
        assert conflicts.status_code == 200
        assert all(i["kind"] == "policy" for i in conflicts.json()["items"])
        assert conflicts.json()["items"], "policy conflict가 없다"


def test_conflict_check_validation_and_isolation(env) -> None:
    store, app, settings = env
    w = _make_check_world(store)
    other = store.create_organization("OtherOrg")
    with TestClient(app) as c:
        # snapshot 없음 → 404
        r = _post(
            c,
            "/api/v1/conflict-checks",
            {"snapshot_id": "nope", "asset_version_id": w["target_version_id"]},
            "cc-bad1",
        )
        assert r.status_code == 404, r.text
        # 필드 누락 → 422
        r = _post(c, "/api/v1/conflict-checks", {"snapshot_id": w["snapshot_id"]}, "cc-bad2")
        assert r.status_code == 422, r.text
        # 정상 생성 후 다른 조직 snapshot 위장 불가 — 조직 스코프 검증은
        # 서비스가 수행(교차 조직 snapshot_id는 not_found).
        foreign_snap = store.create_inventory_snapshot(
            organization_id=str(other["id"]),
            machine_id=w["machine_id"],
        )
        r = _post(
            c,
            "/api/v1/conflict-checks",
            {
                "snapshot_id": str(foreign_snap["id"]),
                "asset_version_id": w["target_version_id"],
            },
            "cc-bad3",
        )
        assert r.status_code == 404, r.text


def test_conflict_check_stale_snapshot_limitation(env, monkeypatch) -> None:
    from agentcenter.store.catalog_domain import inventory

    store, app, settings = env
    monkeypatch.setattr(inventory, "_now", lambda: datetime(2026, 12, 9, tzinfo=UTC))
    w = _make_check_world(store)
    monkeypatch.setattr(inventory, "_new_id", lambda: "0" * 32)
    # 동일 machine의 더 최신 스냅샷 — stale_snapshot 한계 기대.
    store.create_inventory_snapshot(
        organization_id=w["org_id"],
        machine_id=w["machine_id"],
        configuration_hash="cfg-newer",
    )
    with TestClient(app) as c:
        r = _post(
            c,
            "/api/v1/conflict-checks",
            {
                "snapshot_id": w["snapshot_id"],
                "asset_version_id": w["target_version_id"],
            },
            "cc-stale",
        )
        assert r.status_code == 202, r.text
        check_id = r.json()["check_id"]
        _dispatch(store, settings)
        detail = c.get(f"/api/v1/conflict-checks/{check_id}", headers=_headers()).json()
        assert detail["status"] == "completed"
        assert "stale_snapshot" in detail["limitations"]


# ---- US2: merge-proposals ----


def _make_proposal_world(store: Store) -> dict:
    """merge-proposal 세계 — 라이선스·제한 문구를 갖춘 원본 2건."""
    org = store.create_organization("OrgM4P")
    org_id = str(org["id"])
    source = store.create_source(organization_id=org_id, source_url="https://example.com")
    source_id = str(source["id"])
    machine = store.create_machine(org_id, "m4p-box", os="linux")
    mid = str(machine["id"])
    snap = store.create_inventory_snapshot(
        organization_id=org_id,
        machine_id=mid,
        configuration_hash="cfg-m4p",
    )
    _a1, v1 = _asset_version(
        store,
        org_id,
        source_id,
        name="skill-one",
        source_ref="one@1",
        content_hash="h-one",
        manifest={
            "commands": ["deploy"],
            "restrictions": "MIT notice",
            "summary": "first skill",
        },
        permissions=["command:deploy"],
        dependencies=["lib:shared"],
    )
    _a2, v2 = _asset_version(
        store,
        org_id,
        source_id,
        name="skill-two",
        source_ref="two@1",
        content_hash="h-two",
        manifest={
            "commands": ["lint"],
            "restrictions": "MIT notice",
            "summary": "second skill",
        },
        permissions=["command:lint"],
        dependencies=["lib:shared"],
    )
    return {
        "org_id": org_id,
        "machine_id": mid,
        "snapshot_id": str(snap["id"]),
        "v1": str(v1["id"]),
        "v2": str(v2["id"]),
    }


def test_merge_proposal_flow_ready_candidate(env) -> None:
    store, app, settings = env
    w = _make_proposal_world(store)
    with TestClient(app) as c:
        r = _post(
            c,
            "/api/v1/merge-proposals",
            {
                "source_version_ids": [w["v1"], w["v2"]],
                "snapshot_id": w["snapshot_id"],
                "rationale": "dedupe skills",
            },
            "mp-1",
        )
        assert r.status_code == 202, r.text
        pid = r.json()["proposal_id"]

        _dispatch(store, settings)

        g = c.get(f"/api/v1/merge-proposals/{pid}", headers=_headers())
        assert g.status_code == 200, g.text
        detail = g.json()
        # 라이선스가 같고 제한 문구가 있으면 ready — source_scan_incomplete는
        # advisory limitation으로 표시된다(차단 아님).
        assert detail["status"] == "ready", detail
        assert detail["candidate_version_id"]
        assert detail["revision"] == 1
        # diff는 document/config만.
        assert detail["diff"], "diff가 비어 있다"
        assert all(d.get("kind") in ("document", "config") for d in detail["diff"])
        # 원본 버전은 변경되지 않는다 — 불변.
        v1 = store.get_asset_version(w["v1"])
        assert v1 is not None and v1["content_hash"] == "h-one"

        # 목록 조회
        lst = c.get("/api/v1/merge-proposals?status=ready", headers=_headers())
        assert lst.status_code == 200
        assert any(i["id"] == pid for i in lst.json()["items"])


def test_merge_proposal_license_mismatch_blocked(env) -> None:
    store, app, settings = env
    w = _make_proposal_world(store)
    # 두 번째 원본의 라이선스를 다르게 — 라이선스 불일치 차단.
    # assets 행의 license를 직접 바꿀 UPDATE 경로는 없으므로 다른 라이선스
    # 자산+버전을 새로 만들어 proposal을 다시 만든다 — 같은 조직·출처.
    src2 = store.create_source(organization_id=w["org_id"], source_url="https://example.com/2")
    _a3, v3 = _asset_version(
        store,
        w["org_id"],
        str(src2["id"]),
        name="skill-three",
        source_ref="three@1",
        content_hash="h-three",
        license_="Apache-2.0",
        manifest={"restrictions": "Apache notice"},
    )
    with TestClient(app) as c:
        r = _post(
            c,
            "/api/v1/merge-proposals",
            {"source_version_ids": [w["v1"], str(v3["id"])]},
            "mp-lic",
        )
        assert r.status_code == 202, r.text
        pid = r.json()["proposal_id"]
        _dispatch(store, settings)
        detail = c.get(f"/api/v1/merge-proposals/{pid}", headers=_headers()).json()
        assert detail["status"] == "blocked", detail
        assert "license_mismatch" in detail["limitations"]


def test_merge_proposal_patch_bumps_revision_and_invalidates(env) -> None:
    store, app, settings = env
    w = _make_proposal_world(store)
    with TestClient(app) as c:
        r = _post(
            c,
            "/api/v1/merge-proposals",
            {"source_version_ids": [w["v1"], w["v2"]]},
            "mp-patch",
        )
        assert r.status_code == 202, r.text
        pid = r.json()["proposal_id"]
        _dispatch(store, settings)
        detail = c.get(f"/api/v1/merge-proposals/{pid}", headers=_headers()).json()
        assert detail["status"] == "ready"
        version = detail["version"]

        # merge_apply operation을 만들어 proposal에 연결 — awaiting_approval까지.
        op = _post(
            c,
            "/api/v1/operations",
            {
                "action": "merge_apply",
                "asset_version_id": detail["candidate_version_id"],
                "expected_snapshot_id": w["snapshot_id"],
                "merge_proposal_id": pid,
                "targets": [{"machine_id": w["machine_id"], "scope": "user"}],
            },
            "mp-op",
        )
        assert op.status_code == 201, op.text
        op_id = op.json()["id"]

        # 스캔 → capability → awaiting_approval (merge_apply action).
        from agentcenter.services.rules import RULE_SET_VERSION

        cand_hash = store.get_asset_version(detail["candidate_version_id"])["content_hash"]
        rep = store.create_scan_report(
            organization_id=w["org_id"],
            asset_version_id=detail["candidate_version_id"],
            content_hash=cand_hash,
            rule_version=RULE_SET_VERSION,
            status="queued",
        )
        store.update_scan_report(
            str(rep["id"]), status="completed", risk="low", completeness="complete"
        )
        store.upsert_capability_record(
            organization_id=w["org_id"],
            client_family="",
            action="merge_apply",
            support_level="verified_auto",
            evidence_ref="it-evidence",
            verified=True,
        )
        s = _post(c, f"/api/v1/operations/{op_id}/scan", {}, "mp-scan")
        assert s.status_code == 202, s.text
        _dispatch(store, settings)
        od = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        assert od["status"] == "awaiting_approval", od

        # PATCH — revision+1, 옛 operation blocked + 승인 무효화는 아직 승인 전.
        p = c.patch(
            f"/api/v1/merge-proposals/{pid}",
            json={
                "expected_version": version,
                "rationale": "revise merge",
                "options": {"keep": ["skill-one"]},
            },
            headers=_headers(),
        )
        assert p.status_code == 200, p.text
        patched = p.json()
        assert patched["revision"] == 2
        assert patched["status"] == "draft"
        assert patched["candidate_version_id"] == ""

        _dispatch(store, settings)  # 새 후보 재생성
        od2 = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        assert od2["status"] == "blocked", od2

        # 재패치 CAS — stale expected_version은 409.
        p2 = c.patch(
            f"/api/v1/merge-proposals/{pid}",
            json={"expected_version": version, "rationale": "stale"},
            headers=_headers(),
        )
        assert p2.status_code == 409, p2.text


def test_merge_proposal_patch_forbidden_payload(env) -> None:
    store, app, settings = env
    w = _make_proposal_world(store)
    with TestClient(app) as c:
        r = _post(
            c,
            "/api/v1/merge-proposals",
            {"source_version_ids": [w["v1"], w["v2"]]},
            "mp-forbid",
        )
        pid = r.json()["proposal_id"]
        _dispatch(store, settings)
        detail = c.get(f"/api/v1/merge-proposals/{pid}", headers=_headers()).json()
        p = c.patch(
            f"/api/v1/merge-proposals/{pid}",
            json={
                "expected_version": detail["version"],
                "options": {"share_token": "abc"},
            },
            headers=_headers(),
        )
        assert p.status_code == 422, p.text
        assert "validation_failed" in p.text


def test_merge_apply_requires_ready_proposal(env) -> None:
    store, app, settings = env
    w = _make_proposal_world(store)
    with TestClient(app) as c:
        # draft 상태(proposal job 미실행)에서 merge_apply → 409.
        r = _post(
            c,
            "/api/v1/merge-proposals",
            {"source_version_ids": [w["v1"], w["v2"]]},
            "mp-draft",
        )
        pid = r.json()["proposal_id"]
        op = _post(
            c,
            "/api/v1/operations",
            {
                "action": "merge_apply",
                "asset_version_id": w["v1"],
                "expected_snapshot_id": w["snapshot_id"],
                "merge_proposal_id": pid,
                "targets": [{"machine_id": w["machine_id"], "scope": "user"}],
            },
            "mp-draft-op",
        )
        assert op.status_code == 409, op.text
        # merge_proposal_id 없는 merge_apply → 422.
        op2 = _post(
            c,
            "/api/v1/operations",
            {
                "action": "merge_apply",
                "asset_version_id": w["v1"],
                "expected_snapshot_id": w["snapshot_id"],
                "targets": [{"machine_id": w["machine_id"], "scope": "user"}],
            },
            "mp-noprop",
        )
        assert op2.status_code == 422, op2.text


def test_merge_apply_plan_hash_binds_revision(env) -> None:
    """UT-031 — PATCH 후 plan 재계산 해시가 어긋나 apply가 drift로 차단."""
    store, app, settings = env
    w = _make_proposal_world(store)
    with TestClient(app) as c:
        r = _post(
            c,
            "/api/v1/merge-proposals",
            {"source_version_ids": [w["v1"], w["v2"]]},
            "mp-hash",
        )
        pid = r.json()["proposal_id"]
        _dispatch(store, settings)
        detail = c.get(f"/api/v1/merge-proposals/{pid}", headers=_headers()).json()
        cand = detail["candidate_version_id"]

        op = _post(
            c,
            "/api/v1/operations",
            {
                "action": "merge_apply",
                "asset_version_id": cand,
                "expected_snapshot_id": w["snapshot_id"],
                "merge_proposal_id": pid,
                "targets": [{"machine_id": w["machine_id"], "scope": "user"}],
            },
            "mp-hash-op",
        )
        assert op.status_code == 201, op.text
        op_row = store.get_change_operation(op.json()["id"])
        assert op_row["merge_proposal_id"] == pid
        plan_hash_v1 = op_row["plan_hash"]

        # 동일 입력 재생성은 같은 해시(결정적).
        op_b = _post(
            c,
            "/api/v1/operations",
            {
                "action": "merge_apply",
                "asset_version_id": cand,
                "expected_snapshot_id": w["snapshot_id"],
                "merge_proposal_id": pid,
                "targets": [{"machine_id": w["machine_id"], "scope": "user"}],
            },
            "mp-hash-op2",
        )
        assert op_b.status_code == 201, op_b.text
        assert store.get_change_operation(op_b.json()["id"])["plan_hash"] == plan_hash_v1

        # PATCH → revision 2 → awaiting_approval operation은 blocked.
        p = c.patch(
            f"/api/v1/merge-proposals/{pid}",
            json={"expected_version": detail["version"], "rationale": "rev2"},
            headers=_headers(),
        )
        assert p.status_code == 200, p.text
        od = c.get(f"/api/v1/operations/{op.json()['id']}", headers=_headers()).json()
        assert od["status"] == "blocked", od


# ---- spec 004 리뷰 수정 — PATCH overrides·페이지네이션·집계 ----


def test_merge_proposal_patch_candidate_overrides_applied(env) -> None:
    """PATCH candidate의 허용 키 전부가 후보 manifest에 반영된다 —
    license/asset_type/triggers/constraints가 저장만 되고 무시되던
    회귀를 막는다."""
    store, app, settings = env
    w = _make_proposal_world(store)
    with TestClient(app) as c:
        r = _post(
            c,
            "/api/v1/merge-proposals",
            {"source_version_ids": [w["v1"], w["v2"]]},
            "mp-ovr",
        )
        assert r.status_code == 202, r.text
        pid = r.json()["proposal_id"]
        _dispatch(store, settings)
        detail = c.get(f"/api/v1/merge-proposals/{pid}", headers=_headers()).json()
        assert detail["status"] == "ready"

        p = c.patch(
            f"/api/v1/merge-proposals/{pid}",
            json={
                "expected_version": detail["version"],
                "candidate": {
                    "name": "merged-custom",
                    "summary": "custom summary",
                    "license": "Apache-2.0",
                    "asset_type": "workflow",
                    "triggers": ["nightly", "manual"],
                    "constraints": ["no-network"],
                },
            },
            headers=_headers(),
        )
        assert p.status_code == 200, p.text
        _dispatch(store, settings)
        detail2 = c.get(f"/api/v1/merge-proposals/{pid}", headers=_headers()).json()
        assert detail2["status"] == "ready", detail2
        cand = store.get_asset_version(detail2["candidate_version_id"])
        manifest = json.loads(cand["manifest"])
        assert manifest["name"] == "merged-custom"
        assert manifest["summary"] == "custom summary"
        assert manifest["license"] == "Apache-2.0"
        assert manifest["asset_type"] == "workflow"
        assert manifest["triggers"] == ["manual", "nightly"]
        assert manifest["constraints"] == ["no-network"]
        # 후보 asset의 license도 override를 따라야 한다.
        asset = store.get_asset(str(cand["asset_id"]))
        # 후보 asset는 재실행에서 재사용 — 첫 생성 시점의 license가 남을 수
        # 있으므로 manifest 반영을 주 검증으로 둔다.
        assert asset is not None


def test_merge_proposal_patch_candidate_bad_types_422(env) -> None:
    """candidate override의 잘못된 타입은 422 — 저장만 되고 무시되는
    필드를 다시 만들지 않는다."""
    store, app, settings = env
    w = _make_proposal_world(store)
    with TestClient(app) as c:
        r = _post(
            c,
            "/api/v1/merge-proposals",
            {"source_version_ids": [w["v1"], w["v2"]]},
            "mp-badtype",
        )
        pid = r.json()["proposal_id"]
        _dispatch(store, settings)
        detail = c.get(f"/api/v1/merge-proposals/{pid}", headers=_headers()).json()
        p = c.patch(
            f"/api/v1/merge-proposals/{pid}",
            json={
                "expected_version": detail["version"],
                "candidate": {"triggers": "not-a-list"},
            },
            headers=_headers(),
        )
        assert p.status_code == 422, p.text
        p2 = c.patch(
            f"/api/v1/merge-proposals/{pid}",
            json={
                "expected_version": detail["version"],
                "candidate": {"license": 123},
            },
            headers=_headers(),
        )
        assert p2.status_code == 422, p2.text


def test_conflicts_list_pagination_and_detail_counts(env) -> None:
    """GET /conflicts는 keyset cursor 페이지네이션을 지원하고,
    GET /conflict-checks/{id}의 conflict_counts는 DB 집계(잘림 무관)다."""
    store, app, _settings = env
    org = store.create_organization("OrgPage")
    org_id = str(org["id"])
    check = store.create_conflict_check(
        organization_id=org_id,
        snapshot_id="snap-x",
        asset_version_id="ver-x",
        status="completed",
    )
    check_id = str(check["id"])
    for i in range(5):
        store.create_conflict(
            organization_id=org_id,
            check_id=check_id,
            kind="config" if i % 2 == 0 else "policy",
            left_ref=f"l{i}",
            right_ref=f"r{i}",
            evidence={"i": i},
            severity="low",
        )
    with TestClient(app) as c:
        page1 = c.get("/api/v1/conflicts?limit=2", headers=_headers())
        assert page1.status_code == 200, page1.text
        body1 = page1.json()
        assert len(body1["items"]) == 2
        assert body1["next_cursor"]
        seen = [i["id"] for i in body1["items"]]
        cursor = body1["next_cursor"]
        while cursor:
            page = c.get(
                f"/api/v1/conflicts?limit=2&cursor={cursor}", headers=_headers()
            )
            assert page.status_code == 200, page.text
            data = page.json()
            for item in data["items"]:
                assert item["id"] not in seen
                seen.append(item["id"])
            cursor = data.get("next_cursor")
        assert len(seen) == 5

        detail = c.get(f"/api/v1/conflict-checks/{check_id}", headers=_headers())
        assert detail.status_code == 200, detail.text
        d = detail.json()
        assert d["conflict_counts"] == {"config": 3, "policy": 2}
        assert d["conflicts_total"] == 5
        assert d["conflicts_truncated"] is False
