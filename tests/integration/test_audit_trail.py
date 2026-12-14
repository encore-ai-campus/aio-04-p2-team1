"""spec 003 US1 IT-021 — 감사 추적·actor 분리·canary 마스킹·필터.

- GET /api/v1/audit-logs: org 스코프 + actor_type/actor_id/action/
  decision/request_id/operation_id/project_id/machine_id 필터,
  cursor 페이지네이션.
- 승인 수명주기의 감사 행: operation_created → operation_scan_queued →
  operation_scan_evaluated → approval_requested → approval_decided →
  operation_apply_dispatched — 요청자·결정자·수행 주체가 분리 기록된다.
- canary: 비밀 키 이름의 details 값은 "***"로 마스킹된다
  (services.audit.sanitize_details 경유 기록만 조회 가능).
- 교차 조직 감사 로그는 보이지 않는다.

주의: TestClient `with` 종료 시 lifespan이 store.close() — store 접근도
같은 블록 안에서만 한다.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.services import audit as audit_svc
from agentcenter.services.rules import RULE_SET_VERSION
from agentcenter.store.db import Store
from agentcenter.workers.dispatcher import default_handlers, run_dispatch_cycle


@pytest.fixture()
def env(tmp_path, monkeypatch):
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


def _post(c: TestClient, path: str, body: dict, key: str):
    return c.post(path, json=body, headers={**_headers(), "Idempotency-Key": key})


def _world(store: Store, org_name: str = "OrgAudit") -> dict:
    org = store.create_organization(org_name)
    org_id = str(org["id"])
    machine = store.create_machine(org_id, "mac-a")
    snap = store.create_inventory_snapshot(
        organization_id=org_id,
        machine_id=str(machine["id"]),
        configuration_hash="cfg-1",
    )
    source = store.create_source(organization_id=org_id, source_url="https://example.com")
    asset = store.create_asset(
        organization_id=org_id, source_id=str(source["id"]), name="tool", asset_type="plugin"
    )
    version = store.create_asset_version(
        asset_id=str(asset["id"]), source_ref="v1", content_hash="ch-a"
    )
    store.create_connector(org_id, str(machine["id"]), credential_hash=f"cred-{org_name}")
    report = store.create_scan_report(
        organization_id=org_id,
        asset_version_id=str(version["id"]),
        content_hash="ch-a",
        rule_version=RULE_SET_VERSION,
        status="queued",
    )
    store.update_scan_report(
        str(report["id"]), status="completed", risk="low", completeness="complete"
    )
    store.upsert_capability_record(
        organization_id=org_id,
        client_family="",
        action="install",
        support_level="verified_auto",
        evidence_ref="ev-a",
        verified=True,
    )
    return {
        "org_id": org_id,
        "machine_id": str(machine["id"]),
        "snapshot_id": str(snap["id"]),
        "version_id": str(version["id"]),
    }


def _run_lifecycle(store: Store, settings: Settings, c: TestClient, w: dict) -> dict:
    """create→scan→dispatch→approval-request→approve→apply 전체 수행."""
    body = {
        "action": "install",
        "asset_version_id": w["version_id"],
        "expected_snapshot_id": w["snapshot_id"],
        "targets": [{"machine_id": w["machine_id"], "scope": "user"}],
    }
    r = _post(c, "/api/v1/operations", body, "aud-create")
    assert r.status_code == 201, r.text
    op_id = r.json()["id"]
    s = _post(c, f"/api/v1/operations/{op_id}/scan", {}, "aud-scan")
    assert s.status_code == 202, s.text
    run_dispatch_cycle(store, default_handlers(store, settings))
    ar = _post(c, f"/api/v1/operations/{op_id}/approval-requests", {}, "aud-ar")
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
        "aud-dec",
    )
    assert dec.status_code == 200, dec.text
    ap = _post(
        c,
        f"/api/v1/operations/{op_id}/apply",
        {
            "expected_version": approval["expected_version"],
            "approval_id": approval["id"],
        },
        "aud-apply",
    )
    assert ap.status_code == 202, ap.text
    return {"operation_id": op_id, "approval_id": approval["id"]}


def _audit_items(c: TestClient, query: str = "") -> list[dict]:
    r = c.get(f"/api/v1/audit-logs{query}", headers=_headers())
    assert r.status_code == 200, r.text
    return r.json()["items"]


def test_audit_trail_lifecycle_and_actor_separation(env) -> None:
    """US1 수명주기의 감사 행이 순서대로 남고 행위자가 분리 기록된다."""
    store, app, settings = env
    w = _world(store)
    with TestClient(app) as c:
        ctx = _run_lifecycle(store, settings, c, w)
        items = _audit_items(c, f"?operation_id={ctx['operation_id']}&limit=100")
        actions = {i["action"] for i in items}
        # 생성·스캔·승인 요청·결정·적용 디스패치가 모두 기록됐는가.
        for expected in (
            "operation_created",
            "operation_scan_queued",
            "operation_scan_evaluated",
            "approval_requested",
            "approval_decided",
            "operation_apply_dispatched",
        ):
            assert expected in actions, f"missing audit action {expected}: {actions}"
        # actor separation — 결정 감사는 요청자(requested_by)와
        # 결정자(decided_by)를 details로 분리한다.
        decided = [i for i in items if i["action"] == "approval_decided"]
        assert decided, "approval_decided audit missing"
        details = decided[0]["redacted_details"]
        assert details["requested_by"] == "api_key"
        assert details["decided_by"] == "api_key"
        assert details["approval_id"] == ctx["approval_id"]
        assert decided[0]["decision"] == "approved"
        # 적용 디스패치 감사 — decision=applying, command_ids 포함.
        dispatched = [i for i in items if i["action"] == "operation_apply_dispatched"]
        assert dispatched
        assert dispatched[0]["decision"] == "applying"
        d = dispatched[0]["redacted_details"]
        assert d["plan_hash"]
        assert len(d["command_ids"]) == 1
        # 요청 ID 연결 — API 기원 행은 request_id가 있다. 워커 기원
        # (operation_scan_evaluated)은 HTTP 요청이 없으므로 job_id로 연결된다.
        api_actions = {
            "operation_created",
            "operation_scan_queued",
            "approval_requested",
            "approval_decided",
            "operation_apply_dispatched",
        }
        for i in items:
            if i["action"] in api_actions:
                assert i["request_id"], f"missing request_id on {i['action']}"


def test_audit_filters(env) -> None:
    """action·decision·actor·request_id·operation_id·project/machine 필터."""
    store, app, settings = env
    w = _world(store)
    with TestClient(app) as c:
        ctx = _run_lifecycle(store, settings, c, w)
        # action 필터
        items = _audit_items(c, "?action=approval_decided")
        assert items and all(i["action"] == "approval_decided" for i in items)
        # decision 필터
        items = _audit_items(c, "?decision=applying")
        assert items and all(i["decision"] == "applying" for i in items)
        # actor_id 필터 — api_key principal
        items = _audit_items(c, "?actor_id=api_key&action=approval_decided")
        assert items
        # 존재하지 않는 action → 빈 목록
        assert _audit_items(c, "?action=no_such_action") == []
        # machine_id scope 필터 — 대상 머신의 작업 감사만 남는다.
        items = _audit_items(c, f"?machine_id={w['machine_id']}&action=approval_decided")
        assert items
        other = store.create_machine(w["org_id"], "mac-other")
        assert _audit_items(c, f"?machine_id={other['id']}") == []
        # operation_id 필터 — 다른 operation의 감사는 제외.
        assert _audit_items(c, f"?operation_id={ctx['operation_id']}&action=approval_decided")
        # 잘못된 limit → 422
        r = c.get("/api/v1/audit-logs?limit=abc", headers=_headers())
        assert r.status_code == 422
        # cursor 페이지네이션 — limit=2로 두 페이지에 걸쳐 전체 수집.
        seen: list[str] = []
        cursor = ""
        for _ in range(50):
            q = f"?operation_id={ctx['operation_id']}&limit=2"
            if cursor:
                q += f"&cursor={cursor}"
            page = c.get(f"/api/v1/audit-logs{q}", headers=_headers()).json()
            seen.extend(i["id"] for i in page["items"])
            cursor = page.get("next_cursor") or ""
            if not cursor:
                break
        assert len(seen) >= 6  # 라이프사이클 감사 6종 이상
        assert len(seen) == len(set(seen))  # 중복 없음


def test_audit_canary_masking(env) -> None:
    """비밀 키 이름의 details는 '***'로 마스킹 — canary 원문이 감사에 없다."""
    store, app, _ = env
    w = _world(store)
    canary = "sk-canary-DO-NOT-LEAK-12345"
    # request=None — record()는 request_id를 비워 두고 기록한다.
    audit_svc.record(
        store,
        None,
        "test_secret_action",
        organization_id=w["org_id"],
        actor_type="user",
        actor_id="canary-user",
        details={
            "api_key": canary,
            "nested": {"password": "pw-secret", "note": "ok"},
            "tokens": ["t1", "t2"],
        },
    )
    with TestClient(app) as c:
        items = _audit_items(c, "?action=test_secret_action")
        assert len(items) == 1
        details = items[0]["redacted_details"]
        assert details["api_key"] == "***"
        assert details["nested"]["password"] == "***"
        assert details["nested"]["note"] == "ok"
        assert details["tokens"] == "***"
        # 응답 본문 어디에도 canary 원문이 없다.
        r = c.get("/api/v1/audit-logs?action=test_secret_action", headers=_headers())
        assert canary not in r.text
        assert "pw-secret" not in r.text


def test_audit_cross_org_hidden(env) -> None:
    """OrgSecond의 감사 행은 OrgFirst(api_key=첫 조직) 목록에 나타나지 않는다."""
    store, app, _ = env
    w1 = _world(store, "OrgFirst")
    w2 = _world(store, "OrgSecond")
    audit_svc.record(
        store,
        None,
        "org2_only_action",
        organization_id=w2["org_id"],
        actor_type="user",
        actor_id="u2",
    )
    audit_svc.record(
        store,
        None,
        "org1_only_action",
        organization_id=w1["org_id"],
        actor_type="user",
        actor_id="u1",
    )
    with TestClient(app) as c:
        items = _audit_items(c, "")
        actions = {i["action"] for i in items}
        assert "org1_only_action" in actions
        assert "org2_only_action" not in actions
        # 명시 필터로도 OrgSecond 행은 조회되지 않는다.
        assert _audit_items(c, "?action=org2_only_action") == []
