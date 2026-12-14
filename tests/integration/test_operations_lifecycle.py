"""US5 통합 테스트 — operations API 라이프사이클 (10_통합_test_cases, spec US5).

- POST /api/v1/operations → 201 planned + plan_hash + version + targets.
  Idempotency-Key 재전송 재생·충돌·누락 422.
- GET /api/v1/operations(필터)·GET /api/v1/operations/{id} 조직 스코프.
- POST /api/v1/operations/{id}/scan → 202 scanning → operation_scan job
  디스패치 → awaiting_approval(안전 스캔+verified_auto) / blocked
  (capability 없음·스캔 실패) 전이.
- planned 외 상태 재스캔 409, 교차 조직 404.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.services.rules import RULE_SET_VERSION
from agentcenter.store.db import Store
from agentcenter.workers.dispatcher import default_handlers, run_dispatch_cycle


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """엄격 인증 환경 — api_key principal은 첫 active 조직·operator."""
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "agentcenter.db")
    settings = Settings(
        mode="debug",
        db_path=tmp_path / "agentcenter.db",
        artifact_root=tmp_path / "artifacts",
    )
    app = create_app(settings=settings, store=store)
    yield store, app, settings
    store.close()


def _headers() -> dict[str, str]:
    return {"Authorization": "Bearer test-machine-key"}


def _dispatch(store: Store, settings: Settings) -> dict:
    return run_dispatch_cycle(store, default_handlers(store, settings))


def _make_world(store: Store, *, org_name: str = "OrgOps", content_hash: str = "ch-1") -> dict:
    """조직·머신·스냅샷·자산 버전 fixture — POST /operations 입력.

    아티팩트 없이 버전만 만든다 — 스캔은 완료 보고서를 미리 심거나
    (재사용 경로) artifact_missing failed로 수렴한다(실행 경로)."""
    org = store.create_organization(org_name)
    org_id = str(org["id"])
    machine = store.create_machine(org_id, "mac-1")
    snap = store.create_inventory_snapshot(
        organization_id=org_id,
        machine_id=str(machine["id"]),
        configuration_hash="cfg-1",
    )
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
        content_hash=content_hash,
    )
    return {
        "org_id": org_id,
        "machine_id": str(machine["id"]),
        "snapshot_id": str(snap["id"]),
        "version_id": str(version["id"]),
    }


def _op_body(w: dict, **overrides) -> dict:
    body = {
        "action": "install",
        "asset_version_id": w["version_id"],
        "expected_snapshot_id": w["snapshot_id"],
        "targets": [{"machine_id": w["machine_id"], "scope": "user"}],
    }
    body.update(overrides)
    return body


def _post_operation(c: TestClient, body: dict, key: str = "op-1"):
    return c.post(
        "/api/v1/operations",
        json=body,
        headers={**_headers(), "Idempotency-Key": key},
    )


def _safe_scan(store: Store, w: dict) -> None:
    """content_hash+rule_version 결합의 완료·안전 스캔 보고 심기."""
    report = store.create_scan_report(
        organization_id=w["org_id"],
        asset_version_id=w["version_id"],
        content_hash="ch-1",
        rule_version=RULE_SET_VERSION,
        status="queued",
    )
    store.update_scan_report(
        str(report["id"]), status="completed", risk="low", completeness="complete"
    )


def _verified_capability(store: Store, w: dict, action: str = "install") -> None:
    store.upsert_capability_record(
        organization_id=w["org_id"],
        client_family="",
        action=action,
        support_level="verified_auto",
        verified=True,
    )


def test_create_operation_201_and_idempotent(env) -> None:
    store, app, _ = env
    w = _make_world(store)
    body = _op_body(w)
    with TestClient(app) as c:
        r = _post_operation(c, body, key="op-create")
        assert r.status_code == 201
        data = r.json()
        assert data["status"] == "planned"
        assert data["version"] == 1
        assert len(data["plan_hash"]) == 64
        assert data["expected_snapshot_id"] == w["snapshot_id"]
        assert len(data["targets"]) == 1
        t = data["targets"][0]
        assert t["machine_id"] == w["machine_id"]
        assert t["expected_snapshot_id"] == w["snapshot_id"]
        assert t["expected_configuration_hash"] == "cfg-1"
        assert t["status"] == "pending"
        # 동일 키+본문 재전송 → 첫 응답 재사용, 중복 계획 없음
        r2 = _post_operation(c, body, key="op-create")
        assert r2.status_code == 201
        assert r2.json()["id"] == data["id"]
        ops = store.list_change_operations(w["org_id"])
        assert len(ops) == 1
        # 동일 키+다른 본문 → 409
        r3 = _post_operation(c, _op_body(w, action="remove"), key="op-create")
        assert r3.status_code == 409
        assert r3.json()["error"]["code"] == "idempotency_conflict"
        # Idempotency-Key 누락 → 422
        r4 = c.post("/api/v1/operations", json=body, headers=_headers())
        assert r4.status_code == 422
        assert r4.json()["error"]["code"] == "idempotency_key_required"


def test_create_operation_validation_errors(env) -> None:
    store, app, _ = env
    w = _make_world(store)
    with TestClient(app) as c:
        # 허용되지 않은 action → 422
        r = _post_operation(c, _op_body(w, action="merge_apply"), key="op-bad-action")
        assert r.status_code == 422
        # 허용되지 않은 scope → 422
        r = _post_operation(
            c,
            _op_body(w, targets=[{"machine_id": w["machine_id"], "scope": "cluster"}]),
            key="op-bad-scope",
        )
        assert r.status_code == 422
        # 미존재 machine → 404(존재 비공개)
        r = _post_operation(
            c,
            _op_body(w, targets=[{"machine_id": "nope"}]),
            key="op-bad-machine",
        )
        assert r.status_code == 404
        # expected_snapshot_id 누락 → 422
        r = _post_operation(c, _op_body(w, expected_snapshot_id=""), key="op-no-snap")
        assert r.status_code == 422


def test_get_operations_list_and_detail(env) -> None:
    store, app, _ = env
    w = _make_world(store)
    with TestClient(app) as c:
        r = _post_operation(c, _op_body(w), key="op-list")
        op_id = r.json()["id"]
        # 목록 — status/action/machine 필터
        g = c.get("/api/v1/operations?status=planned&action=install", headers=_headers())
        assert g.status_code == 200
        items = g.json()["items"]
        assert len(items) == 1
        assert items[0]["id"] == op_id
        assert items[0]["expected_snapshot_id"] == w["snapshot_id"]
        assert items[0]["target_count"] == 1
        # machine_id 대상 필터 — 매칭/비매칭
        g2 = c.get(f"/api/v1/operations?machine_id={w['machine_id']}", headers=_headers())
        assert len(g2.json()["items"]) == 1
        other = store.create_machine(w["org_id"], "mac-2")
        g3 = c.get(f"/api/v1/operations?machine_id={other['id']}", headers=_headers())
        assert g3.json()["items"] == []
        # 잘못된 status 필터 → 422
        g4 = c.get("/api/v1/operations?status=bogus", headers=_headers())
        assert g4.status_code == 422
        # 상세 — 계획·targets·scan 자리·approvals 명시
        d = c.get(f"/api/v1/operations/{op_id}", headers=_headers())
        assert d.status_code == 200
        body = d.json()
        assert body["status"] == "planned"
        assert body["plan_hash"]
        assert len(body["targets"]) == 1
        assert body["scan"] is None  # 스캔 전 — 미검사를 None으로 명시
        assert body["approvals"] == []
        # 미존재 → 404
        assert c.get("/api/v1/operations/nope", headers=_headers()).status_code == 404


def test_operation_scan_lifecycle_awaiting_approval(env) -> None:
    """POST → scan 202 scanning → dispatch → awaiting_approval."""
    store, app, settings = env
    w = _make_world(store)
    _safe_scan(store, w)
    _verified_capability(store, w)
    with TestClient(app) as c:
        r = _post_operation(c, _op_body(w), key="op-scan-ok")
        op_id = r.json()["id"]
        s = c.post(
            f"/api/v1/operations/{op_id}/scan",
            json={},
            headers={**_headers(), "Idempotency-Key": "op-scan-1"},
        )
        assert s.status_code == 202
        data = s.json()
        assert data["status"] == "scanning"
        assert data["operation_id"] == op_id
        assert data["job_id"]
        # scanning 상태 재확인
        d = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        assert d["status"] == "scanning"
        # Idempotency-Key 재전송 → 같은 202 재생
        s2 = c.post(
            f"/api/v1/operations/{op_id}/scan",
            json={},
            headers={**_headers(), "Idempotency-Key": "op-scan-1"},
        )
        assert s2.status_code == 202
        assert s2.json()["job_id"] == data["job_id"]

        stats = _dispatch(store, settings)
        assert stats["claimed"] >= 1 and stats["completed"] >= 1
        job = store.get_job(data["job_id"])
        assert job is not None and job["state"] == "completed"

        d2 = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        assert d2["status"] == "awaiting_approval"
        assert d2["scan"] is not None
        assert d2["scan"]["status"] == "completed"
        assert d2["scan"]["risk"] == "low"
        # 재스캔 — planned가 아니므로 409
        s3 = c.post(
            f"/api/v1/operations/{op_id}/scan",
            json={},
            headers={**_headers(), "Idempotency-Key": "op-scan-2"},
        )
        assert s3.status_code == 409


def test_operation_scan_blocked_without_capability(env) -> None:
    """안전 스캔이 있어도 verified_auto capability 없음 → blocked."""
    store, app, settings = env
    w = _make_world(store)
    _safe_scan(store, w)
    with TestClient(app) as c:
        r = _post_operation(c, _op_body(w), key="op-scan-blocked")
        op_id = r.json()["id"]
        s = c.post(
            f"/api/v1/operations/{op_id}/scan",
            json={},
            headers={**_headers(), "Idempotency-Key": "op-scan-b1"},
        )
        assert s.status_code == 202
        _dispatch(store, settings)
        d = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        assert d["status"] == "blocked"


def test_operation_scan_blocked_when_capability_unverified(env) -> None:
    """C12 — support_level='verified_auto'여도 verified_at 없으면 미검증 → blocked."""
    store, app, settings = env
    w = _make_world(store)
    _safe_scan(store, w)
    # verified=False → verified_at이 채워지지 않는다 — deny-by-default.
    store.upsert_capability_record(
        organization_id=w["org_id"],
        client_family="",
        action="install",
        support_level="verified_auto",
        verified=False,
    )
    with TestClient(app) as c:
        r = _post_operation(c, _op_body(w), key="op-scan-unver")
        op_id = r.json()["id"]
        s = c.post(
            f"/api/v1/operations/{op_id}/scan",
            json={},
            headers={**_headers(), "Idempotency-Key": "op-scan-u1"},
        )
        assert s.status_code == 202
        _dispatch(store, settings)
        d = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        assert d["status"] == "blocked"


def test_operation_scan_public_catalog_asset(env) -> None:
    """C16 — 공개 카탈로그(org='') 자산 버전도 operation 계획·스캔 대상."""
    store, app, settings = env
    w = _make_world(store)
    pub_asset = store.create_asset(
        organization_id="", name="pub-tool", asset_type="skill"
    )
    pub_version = store.create_asset_version(
        asset_id=str(pub_asset["id"]),
        source_ref="v1",
        content_hash="pub-ch",
    )
    body = _op_body({**w, "version_id": str(pub_version["id"])})
    with TestClient(app) as c:
        r = _post_operation(c, body, key="op-pub")
        assert r.status_code == 201, r.text
        op_id = r.json()["id"]
        s = c.post(
            f"/api/v1/operations/{op_id}/scan",
            json={},
            headers={**_headers(), "Idempotency-Key": "op-pub-scan"},
        )
        assert s.status_code == 202, s.text
        assert s.json()["status"] == "scanning"
        # 디스패치까지 — 아티팩트 없는 공개 버전은 failed 스캔 → blocked.
        _dispatch(store, settings)
        d = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        assert d["status"] == "blocked"


def test_operation_scan_blocked_on_scan_failure(env) -> None:
    """아티팩트 없는 버전 → execute_scan failed → blocked(안전 변환 금지)."""
    store, app, settings = env
    w = _make_world(store)
    _verified_capability(store, w)
    with TestClient(app) as c:
        r = _post_operation(c, _op_body(w), key="op-scan-fail")
        op_id = r.json()["id"]
        s = c.post(
            f"/api/v1/operations/{op_id}/scan",
            json={},
            headers={**_headers(), "Idempotency-Key": "op-scan-f2"},
        )
        assert s.status_code == 202
        _dispatch(store, settings)
        d = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        assert d["status"] == "blocked"
        assert d["scan"]["status"] == "failed"
        assert d["scan"]["risk"] == "unknown"


def test_operation_cross_org_isolation(env) -> None:
    """두 번째 조직의 operation은 첫 조직(api_key)에서 404 — 존재 비공개."""
    store, app, _ = env
    w1 = _make_world(store, org_name="OrgFirst")
    w2 = _make_world(store, org_name="OrgSecond", content_hash="ch-2")
    # OrgSecond 소속 operation을 store로 직접 생성(api_key는 첫 조직).
    op2 = store.create_change_operation(
        organization_id=w2["org_id"],
        action="install",
        asset_version_id=w2["version_id"],
        plan_hash="x" * 64,
    )
    store.create_operation_targets(
        str(op2["id"]),
        [
            {
                "machine_id": w2["machine_id"],
                "expected_snapshot_id": w2["snapshot_id"],
                "expected_configuration_hash": "cfg-1",
            }
        ],
    )
    with TestClient(app) as c:
        r1 = _post_operation(c, _op_body(w1), key="op-org1")
        assert r1.status_code == 201
        op1_id = r1.json()["id"]
        assert c.get(f"/api/v1/operations/{op1_id}", headers=_headers()).status_code == 200
        # OrgSecond operation → 첫 조직 컨텍스트에서 404
        assert c.get(f"/api/v1/operations/{op2['id']}", headers=_headers()).status_code == 404
        # OrgSecond machine을 target으로 한 생성 시도 → 404
        r_bad = _post_operation(
            c,
            _op_body(w1, targets=[{"machine_id": w2["machine_id"]}]),
            key="op-org-cross",
        )
        assert r_bad.status_code == 404


def test_scan_requires_idempotency_key(env) -> None:
    store, app, _ = env
    w = _make_world(store)
    with TestClient(app) as c:
        r = _post_operation(c, _op_body(w), key="op-key-req")
        op_id = r.json()["id"]
        s = c.post(f"/api/v1/operations/{op_id}/scan", json={}, headers=_headers())
        assert s.status_code == 422
        assert s.json()["error"]["code"] == "idempotency_key_required"
        # scan 대상 없음 → 404
        s2 = c.post(
            "/api/v1/operations/nope/scan",
            json={},
            headers={**_headers(), "Idempotency-Key": "op-scan-x"},
        )
        assert s2.status_code == 404
