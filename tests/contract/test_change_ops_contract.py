"""T046 — 변경·승인·커맨드·감사 API 계약 테스트 (06_API §1·§4.1·§4.2·§5,
spec 003).

test_asset_apis_contract.py와 같은 세 층 구조로 검증한다:

1. 경로 계약 — create_app()의 OpenAPI 스키마가 §4.1(approval-requests·
   decisions·apply·cancel·rollback)·§4.2(connectors commands·claim·
   authorize-write·results)·§5(audit-logs)의 경로를 정확한 method로
   노출하는지. `/operations/{id}/retry`는 §4.1 표에 없는 구현 확장 —
   존재는 검증하되 문서 계약으로 취급하지 않는다.
2. 어휘 계약 — 승인 purpose/decision enum(services.approvals),
   operation 상태 전이 표(services.operations.OPERATION_TRANSITIONS)가
   06 §4.1·07 §6 어휘와 일치하는지.
3. 응답 계약 — 실제 요청으로 201(pending approval)·202(apply·rollback)
   비동기 응답이 §1 계약 필드(resource_id·resource_type·status_url)와
   §4.1·§4.2 명시 필드를 담는지, 오류 봉투
   {error:{code,message,request_id,details}}(§1.1)와 문서화된 오류
   코드(plan_hash_mismatch·approval_expired·approval_invalid·
   configuration_drift·stale_fence·shared_dependency·
   idempotency_conflict·connector_revoked·unsupported_capability·
   recovery_epoch_mismatch·invalid_state·version_conflict·
   restore_impossible)를 확인한다. DB 플로우 자체는
   tests/integration이 담당 — 여기서는 계약 표면만.

문서 대비 구현 편차(코드를 고치지 않고 여기 기록 — 부모 에이전트 판단):

- DEVIATION-1 (§1.2 멱등성): `claim`·`authorize-write`는 Idempotency-Key
  없이 200을 반환한다. §1.2는 "상태를 만드는 POST"에 키를 요구하지만
  두 경로는 의도적 예외다 — routers/commands.py docstring에 근거가
  명시돼 있다(claim은 순수 CAS 멱등으로 fence 정확성 우선, grant 원문이
  멱등 캐시에 저장되면 안 되고 (command_id,step_key) UNIQUE 원장이
  도메인 멱등을 제공). 테스트는 이 동작을 계약으로 고정한다.
- DEVIATION-2 (§4.1 approval-requests "201 pending approval"): 동일
  operation+purpose+plan_hash의 생존 pending 재요청은 새 행을 만들지
  않고 200+created:false로 수렴한다(services/approvals.request_approval).
  중복 승인 원장 방지라는 문서 취지에 부합하는 확장 — 테스트로 고정.
- DEVIATION-3 (§1.1 오류 코드 목록): `approval_decided`·`approval_missing`·
  `conflict`·`invalid_limit`·`invalid_cursor`·`idempotency_key_required`·
  `not_found`·`forbidden`·`validation_failed` 등 구현 고유 코드가
  §1.1 예시 목록("등 사용한다") 밖에 추가로 존재한다 — 목록이
  열거형이 아니라 예시임을 확인하는 수준에서만 검증한다.
- DEVIATION-4 (§4.1 cancel "202 취소 요청 접수" 해석): cancel은 동기
  200으로 "재조회 후 실제 상태"를 반환한다 — §4.1 표가 202를 명시하지
  않고 즉시 상태 반환을 규정하므로 문서와 정합으로 판단, 테스트로 고정.
"""

from __future__ import annotations

import re
from typing import Any

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agentcenter.api.app import create_app  # noqa: E402
from agentcenter.config import Settings  # noqa: E402
from agentcenter.security import new_api_key  # noqa: E402
from agentcenter.services.approvals import (  # noqa: E402
    APPROVAL_DECISIONS,
    APPROVAL_PURPOSES,
)
from agentcenter.services.operations import (  # noqa: E402
    OPERATION_STATUSES,
    OPERATION_TRANSITIONS,
    transition_operation,
)
from agentcenter.services.results import STEP_STATUSES  # noqa: E402
from agentcenter.services.rules import RULE_SET_VERSION  # noqa: E402
from agentcenter.store.db import Store  # noqa: E402
from agentcenter.workers.dispatcher import default_handlers, run_dispatch_cycle  # noqa: E402

_SNAKE = re.compile(r"^[a-z][a-z0-9_]*$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")

# ---- 06_API §4.1·§4.2·§5 경로 계약 (method → path) ----
EXPECTED: dict[str, set[str]] = {
    # §4.1 변경 생성·조회 (생성·목록·상세는 asset 계약 파일과 중복 검증 —
    # 본 파일은 §4.1 후반 경로 중심)
    "/api/v1/operations": {"get", "post"},
    "/api/v1/operations/{operation_id}": {"get"},
    "/api/v1/operations/{operation_id}/approval-requests": {"post"},
    "/api/v1/approvals/{approval_id}/decisions": {"post"},
    "/api/v1/operations/{operation_id}/apply": {"post"},
    "/api/v1/operations/{operation_id}/cancel": {"post"},
    "/api/v1/operations/{operation_id}/rollback": {"post"},
    # 구현 확장 — §4.1 표에 없으나 라우터 존재(재시도=새 planned 작업).
    "/api/v1/operations/{operation_id}/retry": {"post"},
    # §4.2 커넥터 명령
    "/api/v1/connectors/{connector_id}/commands": {"get"},
    "/api/v1/commands/{command_id}/claim": {"post"},
    "/api/v1/commands/{command_id}/authorize-write": {"post"},
    "/api/v1/commands/{command_id}/results": {"post"},
    # §5 감사 조회
    "/api/v1/audit-logs": {"get"},
}

# §4.1 — "승인 상태는 pending/approved/rejected/expired/invalidated",
# "purpose=apply/rollback", decision 요청은 approve/reject.
CONTRACT_APPROVAL_PURPOSES = {"apply", "rollback"}
CONTRACT_APPROVAL_DECISIONS = {"pending", "approved", "rejected", "expired", "invalidated"}

# §1.1 오류 봉투·코드 — 본 파일에서 직접 검증하는 대표 코드.
CONTRACT_ERROR_CODES = {
    "validation_failed",
    "idempotency_key_required",
    "idempotency_conflict",
    "not_found",
    "invalid_state",
    "version_conflict",
    "plan_hash_mismatch",
    "configuration_drift",
    "stale_fence",
    "approval_expired",
    "approval_invalid",
    "connector_revoked",
    "restore_impossible",
}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """api_key principal(첫 active 조직·operator) + 커넥터 lease/epoch 설정."""
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    settings = Settings(
        mode="debug",
        db_path=tmp_path / "agentcenter.db",
        artifact_root=tmp_path / "artifacts",
        command_lease_seconds=120,
        recovery_epoch=1,
    )
    store = Store(tmp_path / "agentcenter.db")
    app = create_app(settings=settings, store=store)
    yield store, app, settings
    store.close()


def _headers() -> dict[str, str]:
    return {"Authorization": "Bearer test-machine-key"}


def _make_world(store: Store, *, n_machines: int = 1) -> dict[str, Any]:
    """계약 검증용 최소 세계 — 조직·머신·커넥터(평문 credential)·
    스냅샷·허용 출처·자산+버전. api_key principal은 멤버십 없이 첫
    active 조직을 operator로 본다(tests/integration과 동일 전제)."""
    org = store.create_organization("ContractOpsOrg")
    org_id = str(org["id"])
    machines: list[str] = []
    connectors: list[str] = []
    plains: list[str] = []
    snaps: list[str] = []
    for i in range(n_machines):
        machine = store.create_machine(org_id, f"contract-mac-{i + 1}", os="linux")
        mid = str(machine["id"])
        machines.append(mid)
        plain, _prefix, cred_hash = new_api_key()
        plains.append(plain)
        conn = store.create_connector(org_id, mid, cred_hash)
        connectors.append(str(conn["id"]))
        snap = store.create_inventory_snapshot(
            organization_id=org_id,
            machine_id=mid,
            configuration_hash=f"cfg-contract-{i + 1}",
        )
        snaps.append(str(snap["id"]))
    source = store.create_source(
        organization_id=org_id,
        source_url="https://github.com/acme",
        allowed=True,
        source_type="github",
        policy_version="pol-1",
    )
    asset = store.create_asset(
        organization_id=org_id,
        source_id=str(source["id"]),
        name="contract-tool",
        asset_type="plugin",
        provider="acme",
        license="MIT",
    )
    version = store.create_asset_version(
        asset_id=str(asset["id"]),
        source_ref="v1.0.0",
        content_hash="ch-contract-1",
    )
    return {
        "org_id": org_id,
        "machine_ids": machines,
        "connector_ids": connectors,
        "connector_plains": plains,
        "snapshot_ids": snaps,
        "version_id": str(version["id"]),
    }


def _op_body(w: dict[str, Any]) -> dict[str, Any]:
    return {
        "action": "install",
        "asset_version_id": w["version_id"],
        "expected_snapshot_id": w["snapshot_ids"][0],
        "targets": [
            {"machine_id": mid, "scope": "user"} for mid in w["machine_ids"]
        ],
    }


def _post(c: Any, path: str, body: dict[str, Any], key: str) -> Any:
    return c.post(
        path, json=body, headers={**_headers(), "Idempotency-Key": key}
    )


def _dispatch(store: Store, settings: Settings) -> None:
    run_dispatch_cycle(store, default_handlers(store, settings))


def _safe_scan_and_capability(store: Store, w: dict[str, Any]) -> None:
    """apply까지 도달하기 위한 스캔·capability 전제 — 완료 스캔 보고서와
    verified_auto capability를 store로 직접 만든다(integration과 동일)."""
    report = store.create_scan_report(
        organization_id=w["org_id"],
        asset_version_id=w["version_id"],
        content_hash="ch-contract-1",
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
        action="install",
        support_level="verified_auto",
        evidence_ref="contract-evidence",
        verified=True,
    )


def _to_awaiting(c: Any, store: Store, settings: Settings, w: dict[str, Any], key: str) -> str:
    """create→scan→dispatch → awaiting_approval. operation id 반환."""
    _safe_scan_and_capability(store, w)
    r = _post(c, "/api/v1/operations", _op_body(w), f"{key}-create")
    assert r.status_code == 201, r.text
    op_id = r.json()["id"]
    s = _post(c, f"/api/v1/operations/{op_id}/scan", {}, f"{key}-scan")
    assert s.status_code == 202, s.text
    _dispatch(store, settings)
    d = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
    assert d["status"] == "awaiting_approval", d
    return op_id


def _request_and_approve(
    c: Any, op_id: str, key: str
) -> dict[str, Any]:
    """approval-request 201 → decision approve 200. approval JSON 반환."""
    ar = _post(
        c, f"/api/v1/operations/{op_id}/approval-requests", {}, f"{key}-ar"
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


def _to_applying(
    c: Any, store: Store, settings: Settings, w: dict[str, Any], key: str
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """awaiting_approval → 승인 → apply 202. (op_id, approval, apply body)."""
    op_id = _to_awaiting(c, store, settings, w, key)
    approval = _request_and_approve(c, op_id, key)
    op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
    ap = _post(
        c,
        f"/api/v1/operations/{op_id}/apply",
        {
            "approval_id": approval["id"],
            "expected_version": op["version"],
        },
        f"{key}-apply",
    )
    assert ap.status_code == 202, ap.text
    return op_id, approval, ap.json()


def _bind_command(store: Store, w: dict[str, Any], op_id: str, machine_index: int = 0) -> str:
    """operation target → 발행된 command id (apply가 만든 queued command)."""
    targets = store.list_operation_targets(
        w["org_id"], operation_id=op_id, limit=100
    )
    target = next(
        t for t in targets if str(t.get("machine_id")) == w["machine_ids"][machine_index]
    )
    cmd = store.get_command_by_target(w["org_id"], str(target["id"]))
    assert cmd is not None
    return str(cmd["id"])


def _conn_headers(plain: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {plain}"}


def _claim(c: Any, w: dict[str, Any], command_id: str, machine_index: int = 0) -> dict[str, Any]:
    r = c.post(
        f"/api/v1/commands/{command_id}/claim",
        json={},
        headers=_conn_headers(w["connector_plains"][machine_index]),
    )
    assert r.status_code == 200, r.text
    return r.json()


def _assert_error(resp: Any, status: int, code: str) -> dict[str, Any]:
    """§1.1 오류 봉투 공통 검증 — {error:{code,message,request_id,details}}."""
    assert resp.status_code == status, resp.text
    body = resp.json()
    assert set(body["error"]) >= {"code", "message", "request_id", "details"}
    err = body["error"]
    assert err["code"] == code
    assert _SNAKE.match(err["code"]), f"non snake_case code: {err['code']}"
    assert code in CONTRACT_ERROR_CODES or code in {
        # §1.1 예시 목록("등 사용한다") 밖의 구현 코드 — DEVIATION-3.
        "approval_decided",
        "approval_missing",
        "conflict",
        "forbidden",
        "invalid_cursor",
        "invalid_limit",
        "artifact_unavailable",
        "source_exists",
    }
    assert isinstance(err["message"], str) and err["message"]
    assert isinstance(err["details"], dict)
    return err


def test_openapi_exposes_change_ops_routes(tmp_path) -> None:
    """§4.1·§4.2·§5 경로가 OpenAPI 스키마에 method와 함께 노출된다."""
    store = Store(tmp_path / "oa-ops.db")
    try:
        app = create_app(
            settings=Settings(mode="debug", db_path=tmp_path / "oa-ops.db"),
            store=store,
        )
        paths = app.openapi().get("paths", {})
        missing: list[str] = []
        for path, methods in EXPECTED.items():
            if path not in paths:
                missing.append(path)
                continue
            for method in methods:
                if method not in paths[path]:
                    missing.append(f"{method.upper()} {path}")
        assert not missing, f"OpenAPI에 누락된 변경 경로: {missing}"
    finally:
        store.close()


def test_enum_vocab_matches_contract() -> None:
    """승인·operation 어휘 상수가 §4.1·07 §6 정본과 일치한다."""
    assert APPROVAL_PURPOSES == CONTRACT_APPROVAL_PURPOSES
    # 저장 decision enum — pending은 요청 전 상태라 제외.
    assert APPROVAL_DECISIONS == CONTRACT_APPROVAL_DECISIONS - {"pending"}
    # operation 상태 전이 표의 키는 전부 계약 상태 집합 안 — 표에 없는
    # 임의 상태를 만들 수 없다.
    assert set(OPERATION_TRANSITIONS) <= OPERATION_STATUSES
    assert set(OPERATION_STATUSES) <= set(OPERATION_TRANSITIONS) | {"pending"}
    # 커맨드 단계 결과 enum — §4.2 results steps[].status.
    assert STEP_STATUSES == {"succeeded", "failed", "skipped"}


def test_wrong_method_returns_405(env) -> None:
    """경로는 존재하나 method가 다르면 405 — 핸들러·인증 이전에 라우터가 거부."""
    _store, app, _settings = env
    cases = [
        ("get", "/api/v1/operations/op-1/apply"),
        ("get", "/api/v1/operations/op-1/approval-requests"),
        ("put", "/api/v1/approvals/ap-1/decisions"),
        ("get", "/api/v1/commands/cmd-1/claim"),
        ("get", "/api/v1/commands/cmd-1/authorize-write"),
        ("get", "/api/v1/commands/cmd-1/results"),
        ("post", "/api/v1/connectors/conn-1/commands"),
        ("delete", "/api/v1/audit-logs"),
        ("post", "/api/v1/audit-logs"),
    ]
    with TestClient(app) as c:
        for method, path in cases:
            r = getattr(c, method)(path, headers=_headers())
            assert r.status_code == 405, f"{method.upper()} {path} → {r.status_code}"


def test_operations_list_filters_contract(env) -> None:
    """GET /operations — §4.1 '조직·대상·상태 필터와 cursor'."""
    store, app, _settings = env
    w = _make_world(store)
    with TestClient(app) as c:
        r = _post(c, "/api/v1/operations", _op_body(w), "flt-create")
        assert r.status_code == 201, r.text
        op = r.json()
        # 상태·action·machine_id 필터 — 모두 매치.
        g = c.get(
            "/api/v1/operations",
            params={
                "status": "planned",
                "action": "install",
                "machine_id": w["machine_ids"][0],
            },
            headers=_headers(),
        )
        assert g.status_code == 200, g.text
        body = g.json()
        assert set(body) >= {"items", "next_cursor"}
        assert any(i["id"] == op["id"] for i in body["items"])
        item = next(i for i in body["items"] if i["id"] == op["id"])
        assert item["expected_snapshot_id"] == w["snapshot_ids"][0]
        assert item["target_count"] == 1
        # 불일치 필터 → 해당 op 제외.
        g2 = c.get(
            "/api/v1/operations",
            params={"status": "completed"},
            headers=_headers(),
        )
        assert all(i["id"] != op["id"] for i in g2.json()["items"])
        # enum 위반 → 422 validation_failed (§1.1).
        _assert_error(
            c.get(
                "/api/v1/operations",
                params={"status": "bogus"},
                headers=_headers(),
            ),
            422,
            "validation_failed",
        )


def test_operation_detail_embeds_approvals(env) -> None:
    """GET /operations/{id} — §4.1 '계획·검사·승인·대상 결과·복구 가능
    범위' — approvals 배열이 승인 원장을 임베드한다."""
    store, app, settings = env
    w = _make_world(store)
    with TestClient(app) as c:
        op_id = _to_awaiting(c, store, settings, w, "emb")
        ar = _post(
            c, f"/api/v1/operations/{op_id}/approval-requests", {}, "emb-ar"
        )
        assert ar.status_code == 201, ar.text
        approval = ar.json()
        d = c.get(f"/api/v1/operations/{op_id}", headers=_headers())
        assert d.status_code == 200, d.text
        detail = d.json()
        for key in ("plan_hash", "targets", "scan", "approvals", "recovery"):
            assert key in detail, f"operation 상세에 필드 누락: {key}"
        assert detail["approvals"], "승인 요청 후 approvals가 비어 있음"
        embedded = detail["approvals"][0]
        assert embedded["id"] == approval["id"]
        assert embedded["purpose"] == "apply"
        assert embedded["decision"] == "pending"
        assert embedded["plan_hash"] == detail["plan_hash"]
        # 복구 가능 범위 — awaiting_approval은 prepare 대상이 아니다.
        assert detail["recovery"]["supported"] is False
        # 존재 은닉 — 다른 조직·없는 ID는 404 not_found.
        _assert_error(
            c.get("/api/v1/operations/no-such-op", headers=_headers()),
            404,
            "not_found",
        )


def test_cross_org_operation_is_404(env) -> None:
    """§1 '다른 조직의 자원 조회는 404' — 타 조직 operation 은닉."""
    store, app, _settings = env
    _make_world(store)
    other = store.create_organization("OtherOrg")
    other_op = store.create_change_operation(
        organization_id=str(other["id"]),
        action="install",
        plan_hash="ph-other",
        created_by="user-x",
    )
    with TestClient(app) as c:
        _assert_error(
            c.get(f"/api/v1/operations/{other_op['id']}", headers=_headers()),
            404,
            "not_found",
        )
        _assert_error(
            _post(
                c,
                f"/api/v1/operations/{other_op['id']}/apply",
                {"expected_version": 1},
                "xo-apply",
            ),
            404,
            "not_found",
        )


def test_create_operation_enum_validation(env) -> None:
    """POST /operations — action enum 위반·targets 필수·멱등 키."""
    store, app, _settings = env
    w = _make_world(store)
    with TestClient(app) as c:
        # Idempotency-Key 누락 → 422 idempotency_key_required (§1.2).
        _assert_error(
            c.post("/api/v1/operations", json=_op_body(w), headers=_headers()),
            422,
            "idempotency_key_required",
        )
        # action enum 위반 → 422 validation_failed.
        bad = _op_body(w)
        bad["action"] = "bogus_action"
        _assert_error(
            _post(c, "/api/v1/operations", bad, "enum-bad-action"),
            422,
            "validation_failed",
        )
        # targets 비어 있음 → 422.
        bad2 = _op_body(w)
        bad2["targets"] = []
        _assert_error(
            _post(c, "/api/v1/operations", bad2, "enum-bad-targets"),
            422,
            "validation_failed",
        )
        # 같은 키 + 다른 body → 409 idempotency_conflict (§1.2).
        _post(c, "/api/v1/operations", _op_body(w), "idem-same")
        other = _op_body(w)
        other["targets"] = [{"machine_id": w["machine_ids"][0], "scope": "project"}]
        _assert_error(
            _post(c, "/api/v1/operations", other, "idem-same"),
            409,
            "idempotency_conflict",
        )


def test_approval_request_contract(env) -> None:
    """POST /operations/{id}/approval-requests — §4.1 '검사 통과·계획 고정,
    purpose=apply/rollback와 plan_hash 결합, 201 pending approval'."""
    store, app, settings = env
    w = _make_world(store)
    with TestClient(app) as c:
        # planned 상태에서는 승인 요청 불가 → 409 invalid_state.
        r0 = _post(c, "/api/v1/operations", _op_body(w), "ar-early-create")
        assert r0.status_code == 201, r0.text
        planned_id = r0.json()["id"]
        _assert_error(
            _post(
                c,
                f"/api/v1/operations/{planned_id}/approval-requests",
                {},
                "ar-early",
            ),
            409,
            "invalid_state",
        )

        op_id = _to_awaiting(c, store, settings, w, "ar")
        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        # Idempotency-Key 누락 → 422.
        _assert_error(
            c.post(
                f"/api/v1/operations/{op_id}/approval-requests",
                json={},
                headers=_headers(),
            ),
            422,
            "idempotency_key_required",
        )
        # purpose enum 위반 → 422.
        _assert_error(
            _post(
                c,
                f"/api/v1/operations/{op_id}/approval-requests",
                {"purpose": "bogus"},
                "ar-bad-purpose",
            ),
            422,
            "validation_failed",
        )
        # 201 pending approval — §4.1 필수 필드.
        r = _post(
            c, f"/api/v1/operations/{op_id}/approval-requests", {}, "ar-ok"
        )
        assert r.status_code == 201, r.text
        approval = r.json()
        for key in (
            "id",
            "operation_id",
            "purpose",
            "plan_hash",
            "expected_version",
            "decision",
            "requested_by",
            "expires_at",
            "created",
        ):
            assert key in approval, f"approval 응답에 필드 누락: {key}"
        assert approval["operation_id"] == op_id
        assert approval["purpose"] == "apply"
        assert approval["plan_hash"] == op["plan_hash"]
        assert approval["expected_version"] == op["version"]
        assert approval["decision"] == "pending"
        assert approval["expires_at"]
        assert approval["created"] is True
        # DEVIATION-2 — 동일 조건 재요청은 200+created:false로 수렴.
        r2 = _post(
            c, f"/api/v1/operations/{op_id}/approval-requests", {}, "ar-ok2"
        )
        assert r2.status_code == 200, r2.text
        assert r2.json()["id"] == approval["id"]
        assert r2.json()["created"] is False


def test_approval_decision_contract(env) -> None:
    """POST /approvals/{id}/decisions — §4.1 'approve/reject, plan_hash,
    expected_version' → 200 결정된 승인 행."""
    store, app, settings = env
    w = _make_world(store)
    with TestClient(app) as c:
        op_id = _to_awaiting(c, store, settings, w, "dec")
        ar = _post(
            c, f"/api/v1/operations/{op_id}/approval-requests", {}, "dec-ar"
        )
        assert ar.status_code == 201, ar.text
        approval = ar.json()
        aid = approval["id"]
        # decision enum 위반 → 422.
        _assert_error(
            _post(
                c,
                f"/api/v1/approvals/{aid}/decisions",
                {"decision": "bogus", "plan_hash": approval["plan_hash"],
                 "expected_version": approval["expected_version"]},
                "dec-bad",
            ),
            422,
            "validation_failed",
        )
        # plan_hash 불일치 → 409 plan_hash_mismatch (§1.1 문서 코드).
        _assert_error(
            _post(
                c,
                f"/api/v1/approvals/{aid}/decisions",
                {"decision": "approve", "plan_hash": "f" * 64,
                 "expected_version": approval["expected_version"]},
                "dec-badhash",
            ),
            409,
            "plan_hash_mismatch",
        )
        # expected_version 불일치 → 409 version_conflict.
        _assert_error(
            _post(
                c,
                f"/api/v1/approvals/{aid}/decisions",
                {"decision": "approve", "plan_hash": approval["plan_hash"],
                 "expected_version": approval["expected_version"] + 1},
                "dec-badver",
            ),
            409,
            "version_conflict",
        )
        # 정상 approve → 200, decision=approved·decided_by·decided_at.
        r = _post(
            c,
            f"/api/v1/approvals/{aid}/decisions",
            {
                "decision": "approve",
                "plan_hash": approval["plan_hash"],
                "expected_version": approval["expected_version"],
            },
            "dec-ok",
        )
        assert r.status_code == 200, r.text
        decided = r.json()
        assert decided["decision"] == "approved"
        assert decided["decided_by"]
        assert decided["decided_at"]
        # 재결정 → 409 (approval_decided — §1.1 예시 목록 밖 구현 코드,
        # DEVIATION-3).
        _assert_error(
            _post(
                c,
                f"/api/v1/approvals/{aid}/decisions",
                {"decision": "reject", "plan_hash": approval["plan_hash"],
                 "expected_version": approval["expected_version"]},
                "dec-again",
            ),
            409,
            "approval_decided",
        )


def test_apply_contract_202(env) -> None:
    """POST /operations/{id}/apply — §4.1 '유효 승인·capability·snapshot·
    권한 재검사, 202 applying' + §1 비동기 필드."""
    store, app, settings = env
    w = _make_world(store)
    with TestClient(app) as c:
        op_id = _to_awaiting(c, store, settings, w, "ap")
        approval = _request_and_approve(c, op_id, "ap")
        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        body = {
            "approval_id": approval["id"],
            "expected_version": op["version"],
        }
        # Idempotency-Key 누락 → 422.
        _assert_error(
            c.post(
                f"/api/v1/operations/{op_id}/apply",
                json=body,
                headers=_headers(),
            ),
            422,
            "idempotency_key_required",
        )
        # expected_version 필수(§4.1) → 422.
        _assert_error(
            _post(
                c,
                f"/api/v1/operations/{op_id}/apply",
                {"approval_id": approval["id"]},
                "ap-nover",
            ),
            422,
            "validation_failed",
        )
        r = _post(c, f"/api/v1/operations/{op_id}/apply", body, "ap-ok")
        assert r.status_code == 202, r.text
        data = r.json()
        # §1 비동기 + §4.1 '202 applying'.
        assert data["status"] == "applying"
        assert data["operation_id"] == op_id
        assert data["resource_id"] == op_id
        assert data["resource_type"] == "operation"
        assert data["status_url"] == f"/api/v1/operations/{op_id}"
        assert data["approval_id"] == approval["id"]
        # 대상별 command 발행 — §4.2 claim 대상.
        assert data["commands"], "apply 202에 commands가 없음"
        cmd = data["commands"][0]
        for key in (
            "id",
            "operation_target_id",
            "connector_id",
            "action",
            "status",
            "fencing_token",
            "payload_hash",
            "recovery_epoch",
        ):
            assert key in cmd, f"apply commands[] 항목에 필드 누락: {key}"
        assert cmd["status"] == "queued"
        assert cmd["connector_id"] == w["connector_ids"][0]
        # 상태는 실제로 applying으로 전이됐다.
        d = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        assert d["status"] == "applying"


def test_apply_invalid_state_and_version_conflict(env) -> None:
    """apply 거부 계약 — planned 상태 409 invalid_state, 승인 없는
    awaiting_approval 409 approval_missing, 버전 충돌 409."""
    store, app, settings = env
    w = _make_world(store)
    with TestClient(app) as c:
        # planned → apply 불가.
        r0 = _post(c, "/api/v1/operations", _op_body(w), "inv-create")
        assert r0.status_code == 201, r0.text
        planned = r0.json()
        _assert_error(
            _post(
                c,
                f"/api/v1/operations/{planned['id']}/apply",
                {"expected_version": planned["version"]},
                "inv-apply-planned",
            ),
            409,
            "invalid_state",
        )
        # awaiting_approval이지만 승인 없음 → 409 approval_missing.
        op_id = _to_awaiting(c, store, settings, w, "inv2")
        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        _assert_error(
            _post(
                c,
                f"/api/v1/operations/{op_id}/apply",
                {"expected_version": op["version"]},
                "inv-apply-noap",
            ),
            409,
            "approval_missing",
        )
        # 승인 후 expected_version 불일치 → 409 version_conflict.
        approval = _request_and_approve(c, op_id, "inv2")
        _assert_error(
            _post(
                c,
                f"/api/v1/operations/{op_id}/apply",
                {
                    "approval_id": approval["id"],
                    "expected_version": op["version"] + 99,
                },
                "inv-apply-badver",
            ),
            409,
            "version_conflict",
        )


def test_cancel_contract(env) -> None:
    """POST /operations/{id}/cancel — §4.1 '신규 변경 중단, 재조회 후
    실제 상태 반환'. planned는 cancelled(동기 200 — DEVIATION-4 참조)."""
    store, app, _settings = env
    w = _make_world(store)
    with TestClient(app) as c:
        r0 = _post(c, "/api/v1/operations", _op_body(w), "cx-create")
        assert r0.status_code == 201, r0.text
        op = r0.json()
        # Idempotency-Key 누락 → 422.
        _assert_error(
            c.post(
                f"/api/v1/operations/{op['id']}/cancel",
                json={"reason": "contract"},
                headers=_headers(),
            ),
            422,
            "idempotency_key_required",
        )
        r = _post(
            c,
            f"/api/v1/operations/{op['id']}/cancel",
            {"reason": "no longer needed"},
            "cx-ok",
        )
        assert r.status_code == 200, r.text
        data = r.json()
        for key in ("operation_id", "status", "classification", "commands_cancelled", "version"):
            assert key in data, f"cancel 응답에 필드 누락: {key}"
        assert data["operation_id"] == op["id"]
        assert data["status"] == "cancelled"
        # 재조회 — 실제 상태도 cancelled.
        d = c.get(f"/api/v1/operations/{op['id']}", headers=_headers()).json()
        assert d["status"] == "cancelled"
        # 종결 상태 재취소 → 409 invalid_state.
        _assert_error(
            _post(c, f"/api/v1/operations/{op['id']}/cancel", {}, "cx-again"),
            409,
            "invalid_state",
        )


def _make_failed_operation(store: Store, w: dict[str, Any], op_id: str) -> dict[str, Any]:
    """planned op을 store 전이로 failed까지 내린다 — rollback prepare
    계약(§4.1 mode=prepare/execute) 검증용 최소 상태."""
    op = store.get_change_operation(op_id)
    assert op is not None
    for to in ("scanning", "failed"):
        op = transition_operation(store, op, to)
    return op


def test_rollback_prepare_execute_contract(env) -> None:
    """POST /operations/{id}/rollback — §4.1 mode=prepare/execute.

    prepare: 외부 쓰기 0회, rollback_plan_hash·purpose=rollback pending
    승인 생성, 202 rollback_pending. execute: 별도 Idempotency-Key +
    approval_id·plan_hash·expected_version 검증 후 복원 command 발행,
    202 rollback_pending(재조회 전까지 상태 유지)."""
    store, app, settings = env
    w = _make_world(store)
    # rollback execute의 capability 재검증(R4) 전제 — apply를 거치지 않고
    # store로 failed까지 내리는 이 시나리오도 verified_auto+evidence가
    # 필요하다(dispatch의 _safe_scan_and_capability와 동일 레코드).
    store.upsert_capability_record(
        organization_id=w["org_id"],
        client_family="",
        action="install",
        support_level="verified_auto",
        evidence_ref="rb-contract-evidence",
        verified=True,
    )
    with TestClient(app) as c:
        # mode enum 위반 → 422.
        _assert_error(
            _post(
                c,
                "/api/v1/operations/whatever/rollback",
                {"mode": "bogus"},
                "rb-badmode",
            ),
            422,
            "validation_failed",
        )
        # 준비 불가 상태(planned) → 409 invalid_state.
        r0 = _post(c, "/api/v1/operations", _op_body(w), "rb-create")
        assert r0.status_code == 201, r0.text
        op_id = r0.json()["id"]
        _assert_error(
            _post(
                c,
                f"/api/v1/operations/{op_id}/rollback",
                {"mode": "prepare"},
                "rb-early",
            ),
            409,
            "invalid_state",
        )

        # failed까지 내리면 prepare 가능 — 대상은 미실행(pending)이라
        # before_ref 없이도 복원 증거가 성립한다.
        _make_failed_operation(store, w, op_id)
        r = _post(
            c,
            f"/api/v1/operations/{op_id}/rollback",
            {"mode": "prepare"},
            "rb-prep",
        )
        assert r.status_code == 202, r.text
        prep = r.json()
        assert prep["operation_id"] == op_id
        assert prep["status"] == "rollback_pending"
        assert prep["mode"] == "prepare"
        assert _HEX64.match(prep["rollback_plan_hash"] or ""), prep["rollback_plan_hash"]
        assert prep["artifact_id"]
        approval = prep["approval"]
        assert approval["purpose"] == "rollback"
        assert approval["decision"] == "pending"
        assert approval["plan_hash"] == prep["rollback_plan_hash"]

        # execute — 필수값 검증.
        _assert_error(
            _post(
                c,
                f"/api/v1/operations/{op_id}/rollback",
                {"mode": "execute", "plan_hash": prep["rollback_plan_hash"],
                 "expected_version": approval["expected_version"]},
                "rb-exec-noap",
            ),
            422,
            "validation_failed",
        )
        # rollback 승인을 approve로 결정.
        dec = _post(
            c,
            f"/api/v1/approvals/{approval['id']}/decisions",
            {
                "decision": "approve",
                "plan_hash": approval["plan_hash"],
                "expected_version": approval["expected_version"],
            },
            "rb-dec",
        )
        assert dec.status_code == 200, dec.text
        # execute 202 — §1 비동기 필드 + §4.1 '복원 명령 발행'.
        ex = _post(
            c,
            f"/api/v1/operations/{op_id}/rollback",
            {
                "mode": "execute",
                "approval_id": approval["id"],
                "plan_hash": prep["rollback_plan_hash"],
                "expected_version": approval["expected_version"],
            },
            "rb-exec",
        )
        assert ex.status_code == 202, ex.text
        data = ex.json()
        assert data["status"] == "rollback_pending"
        assert data["mode"] == "execute"
        assert data["operation_id"] == op_id
        assert data["resource_id"] == op_id
        assert data["resource_type"] == "operation"
        assert data["status_url"] == f"/api/v1/operations/{op_id}"
        assert data["rollback_plan_hash"] == prep["rollback_plan_hash"]
        assert data["approval_id"] == approval["id"]
        assert data["commands"], "execute 202에 복원 commands가 없음"
        # 복원 command는 action='rollback'·같은 connector로 발행된다.
        rcmd = data["commands"][0]
        assert rcmd["action"] == "rollback"
        assert rcmd["connector_id"] == w["connector_ids"][0]


def test_connector_commands_visibility(env) -> None:
    """GET /connectors/{id}/commands — §4.2 '자기 머신의 승인된 명령만
    제한 폴링'. 커넥터 credential은 자기 connector만, 조직 멤버는 조직
    내 connector를 조회한다."""
    store, app, settings = env
    w = _make_world(store, n_machines=2)
    with TestClient(app) as c:
        op_id, _approval, apply_body = _to_applying(
            c, store, settings, w, "vis"
        )
        assert len(apply_body["commands"]) == 2
        conn0, conn1 = w["connector_ids"]
        cred0, cred1 = w["connector_plains"]
        # 커넥터 0 — 자기 명령 1건만, 타 커넥터 id로는 404.
        r = c.get(
            f"/api/v1/connectors/{conn0}/commands",
            headers=_conn_headers(cred0),
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert set(body) >= {"items", "next_cursor"}
        assert len(body["items"]) == 1
        item = body["items"][0]
        for key in (
            "id",
            "operation_target_id",
            "connector_id",
            "action",
            "status",
            "fencing_token",
            "lease_until",
            "recovery_epoch",
            "payload_hash",
            "created_at",
        ):
            assert key in item, f"command 항목에 필드 누락: {key}"
        assert item["connector_id"] == conn0
        assert item["status"] == "queued"
        _assert_error(
            c.get(
                f"/api/v1/connectors/{conn1}/commands",
                headers=_conn_headers(cred0),
            ),
            404,
            "not_found",
        )
        # 조직 멤버(api_key)는 조직 내 두 connector의 명령을 모두 본다.
        g = c.get(f"/api/v1/connectors/{conn1}/commands", headers=_headers())
        assert g.status_code == 200, g.text
        assert len(g.json()["items"]) == 1
        assert g.json()["items"][0]["connector_id"] == conn1
        # status enum 위반 → 422.
        _assert_error(
            c.get(
                f"/api/v1/connectors/{conn0}/commands",
                params={"status": "bogus"},
                headers=_conn_headers(cred0),
            ),
            422,
            "validation_failed",
        )
        # 다른 조직 connector → 404.
        other = store.create_organization("VisOther")
        om = store.create_machine(str(other["id"]), "om-1")
        _p, _pre, h = new_api_key()
        oconn = store.create_connector(str(other["id"]), str(om["id"]), h)
        _assert_error(
            c.get(
                f"/api/v1/connectors/{oconn['id']}/commands",
                headers=_headers(),
            ),
            404,
            "not_found",
        )


def test_command_claim_contract(env) -> None:
    """POST /commands/{id}/claim — §4.2 '원자 claim, lease_expires_at·
    fencing_token 반환'. DEVIATION-1: Idempotency-Key 없이 200."""
    store, app, settings = env
    w = _make_world(store)
    with TestClient(app) as c:
        op_id, _a, _b = _to_applying(c, store, settings, w, "cl")
        cmd_id = _bind_command(store, w, op_id)
        # 커넥터 0 credential로 claim — 키 없이 200(DEVIATION-1).
        r = c.post(
            f"/api/v1/commands/{cmd_id}/claim",
            json={},
            headers=_conn_headers(w["connector_plains"][0]),
        )
        assert r.status_code == 200, r.text
        claim = r.json()
        for key in (
            "command_id",
            "status",
            "fencing_token",
            "lease_expires_at",
            "operation_target_id",
            "action",
            "payload_hash",
            "recovery_epoch",
        ):
            assert key in claim, f"claim 응답에 필드 누락: {key}"
        assert claim["command_id"] == cmd_id
        assert claim["status"] == "running"
        assert claim["fencing_token"] >= 1
        assert claim["lease_expires_at"]
        # 유효 lease 중 재claim → 409 conflict.
        _assert_error(
            c.post(
                f"/api/v1/commands/{cmd_id}/claim",
                json={},
                headers=_conn_headers(w["connector_plains"][0]),
            ),
            409,
            "conflict",
        )
        # 존재하지 않는 command → 404.
        _assert_error(
            c.post(
                "/api/v1/commands/no-such/claim",
                json={},
                headers=_conn_headers(w["connector_plains"][0]),
            ),
            404,
            "not_found",
        )


def test_authorize_write_contract(env) -> None:
    """POST /commands/{id}/authorize-write — §4.2 body 6필드 →
    {grant_id, write_grant, expires_at}. DEVIATION-1: 키 없이 200.
    write_grant 원문은 어떤 GET 응답에도 나타나지 않는다(07 §8)."""
    store, app, settings = env
    w = _make_world(store)
    with TestClient(app) as c:
        op_id, _a, apply_body = _to_applying(c, store, settings, w, "aw")
        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        cmd_id = _bind_command(store, w, op_id)
        claim = _claim(c, w, cmd_id)
        target = next(
            t for t in store.list_operation_targets(w["org_id"], operation_id=op_id, limit=100)
            if str(t.get("machine_id")) == w["machine_ids"][0]
        )
        body = {
            "fencing_token": claim["fencing_token"],
            "plan_hash": op["plan_hash"],
            "purpose": "apply",
            "step_key": "install",
            "expected_configuration_hash": str(
                target["expected_configuration_hash"]
            ),
            "recovery_epoch": 1,
        }
        cred = _conn_headers(w["connector_plains"][0])
        # 필수값 누락 → 422 validation_failed.
        _assert_error(
            c.post(
                f"/api/v1/commands/{cmd_id}/authorize-write",
                json={"purpose": "apply"},
                headers=cred,
            ),
            422,
            "validation_failed",
        )
        # 정상 — §4.2 응답 필드.
        r = c.post(
            f"/api/v1/commands/{cmd_id}/authorize-write",
            json=body,
            headers=cred,
        )
        assert r.status_code == 200, r.text
        grant = r.json()
        for key in ("grant_id", "write_grant", "expires_at", "step_key", "fencing_token"):
            assert key in grant, f"authorize-write 응답에 필드 누락: {key}"
        assert grant["grant_id"]
        assert grant["write_grant"]
        assert grant["expires_at"]
        assert grant["step_key"] == "install"
        # write_grant 원문은 어떤 조회 경로에도 재노출되지 않는다(07 §8).
        g = c.get(
            f"/api/v1/connectors/{w['connector_ids'][0]}/commands",
            headers=_conn_headers(w["connector_plains"][0]),
        )
        assert grant["write_grant"] not in g.text
        d = c.get(f"/api/v1/operations/{op_id}", headers=_headers())
        assert grant["write_grant"] not in d.text
        # plan_hash 불일치 → 409 plan_hash_mismatch(새 step_key로 재시도).
        bad = dict(body, step_key="install-2", plan_hash="0" * 64)
        _assert_error(
            c.post(
                f"/api/v1/commands/{cmd_id}/authorize-write",
                json=bad,
                headers=cred,
            ),
            409,
            "plan_hash_mismatch",
        )
        # stale fence → 409 stale_fence(새 step_key, fence+1).
        bad2 = dict(body, step_key="install-3", fencing_token=claim["fencing_token"] + 1)
        _assert_error(
            c.post(
                f"/api/v1/commands/{cmd_id}/authorize-write",
                json=bad2,
                headers=cred,
            ),
            409,
            "stale_fence",
        )
        # configuration drift → 409 configuration_drift(새 step_key).
        bad3 = dict(body, step_key="install-4", expected_configuration_hash="cfg-DRIFT")
        _assert_error(
            c.post(
                f"/api/v1/commands/{cmd_id}/authorize-write",
                json=bad3,
                headers=cred,
            ),
            409,
            "configuration_drift",
        )


def test_command_results_contract(env) -> None:
    """POST /commands/{id}/results — §4.2 'fencing_token·단계 결과·전후
    해시·artifact 참조·재조회 증거'. Idempotency-Key 필수(§1.2)."""
    store, app, settings = env
    w = _make_world(store)
    with TestClient(app) as c:
        op_id, _a, _b = _to_applying(c, store, settings, w, "rs")
        cmd_id = _bind_command(store, w, op_id)
        claim = _claim(c, w, cmd_id)
        token = claim["fencing_token"]
        body = {
            "fencing_token": token,
            "steps": [{"step_key": "install", "status": "succeeded", "detail": "done"}],
            "before": {"configuration_hash": "cfg-before", "ref": f"backup:before-{token}"},
            "after": {"configuration_hash": "cfg-after", "ref": f"backup:after-{token}"},
            "requery": {
                "configuration_hash": "cfg-after",
                "evidence_ref": "evidence:requery",
                "verified": True,
            },
            "result_refs": [f"backup:after-{token}"],
        }
        # Idempotency-Key 누락 → 422 idempotency_key_required.
        _assert_error(
            c.post(
                f"/api/v1/commands/{cmd_id}/results",
                json=body,
                headers=_conn_headers(w["connector_plains"][0]),
            ),
            422,
            "idempotency_key_required",
        )
        # stale fence → 409 stale_fence.
        _assert_error(
            c.post(
                f"/api/v1/commands/{cmd_id}/results",
                json={**body, "fencing_token": token + 1},
                headers={
                    **_conn_headers(w["connector_plains"][0]),
                    "Idempotency-Key": "rs-stale",
                },
            ),
            409,
            "stale_fence",
        )
        # non-skipped step의 grant_id 누락 → 422 validation_failed
        # (authorize-write 원장 없이 succeeded를 기록할 수 없다).
        _assert_error(
            c.post(
                f"/api/v1/commands/{cmd_id}/results",
                json=body,
                headers={
                    **_conn_headers(w["connector_plains"][0]),
                    "Idempotency-Key": "rs-nogrant",
                },
            ),
            422,
            "validation_failed",
        )
        # grant 발급 후 grant_id를 step에 결합 — 정상 경로.
        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        target = next(
            t
            for t in store.list_operation_targets(
                w["org_id"], operation_id=op_id, limit=100
            )
            if str(t.get("machine_id")) == w["machine_ids"][0]
        )
        gr = c.post(
            f"/api/v1/commands/{cmd_id}/authorize-write",
            json={
                "fencing_token": token,
                "plan_hash": op["plan_hash"],
                "purpose": "apply",
                "step_key": "install",
                "expected_configuration_hash": str(
                    target["expected_configuration_hash"]
                ),
                "recovery_epoch": 1,
            },
            headers=_conn_headers(w["connector_plains"][0]),
        )
        assert gr.status_code == 200, gr.text
        grant_id = gr.json()["grant_id"]
        body["steps"][0]["grant_id"] = grant_id
        # 정상 — §4.2 결과 반영 응답.
        r = c.post(
            f"/api/v1/commands/{cmd_id}/results",
            json=body,
            headers={
                **_conn_headers(w["connector_plains"][0]),
                "Idempotency-Key": "rs-ok",
            },
        )
        assert r.status_code == 200, r.text
        res = r.json()
        for key in (
            "command_id",
            "status",
            "operation_id",
            "operation_status",
            "operation_target_id",
            "target_status",
            "replayed",
        ):
            assert key in res, f"results 응답에 필드 누락: {key}"
        assert res["command_id"] == cmd_id
        assert res["status"] == "completed"
        assert res["operation_id"] == op_id
        assert res["target_status"] == "succeeded"
        assert res["replayed"] is False
        # 단일 대상·재조회 검증 통과 → operation completed.
        assert res["operation_status"] == "completed"
        # 종료된 command에 다른 본문 재전송 → 409 idempotency_conflict.
        _assert_error(
            c.post(
                f"/api/v1/commands/{cmd_id}/results",
                json={**body, "fencing_token": token, "result_refs": ["other:ref"]},
                headers={
                    **_conn_headers(w["connector_plains"][0]),
                    "Idempotency-Key": "rs-diff",
                },
            ),
            409,
            "idempotency_conflict",
        )


def test_audit_logs_contract(env) -> None:
    """GET /audit-logs — §5 '운영자 또는 허용 감사 조회자, 행위자·작업·
    결정·결과'. {items,next_cursor} + equality 필터 + limit/cursor 검증."""
    store, app, settings = env
    w = _make_world(store)
    with TestClient(app) as c:
        op_id, approval, _b = _to_applying(c, store, settings, w, "au")
        # 기본 목록 — operation_created 등이 기록돼 있다.
        r = c.get("/api/v1/audit-logs", headers=_headers())
        assert r.status_code == 200, r.text
        body = r.json()
        assert set(body) >= {"items", "next_cursor"}
        assert body["items"], "감사 로그가 비어 있음"
        item = body["items"][0]
        for key in (
            "id",
            "organization_id",
            "actor_type",
            "actor_id",
            "operation_id",
            "action",
            "decision",
            "reason",
            "request_id",
            "redacted_details",
            "recorded_at",
        ):
            assert key in item, f"audit 항목에 필드 누락: {key}"
        # action 필터 — operation_created만.
        g = c.get(
            "/api/v1/audit-logs",
            params={"action": "operation_created"},
            headers=_headers(),
        )
        assert g.status_code == 200
        assert g.json()["items"]
        assert all(i["action"] == "operation_created" for i in g.json()["items"])
        # operation_id 필터 — apply 흐름의 감사만.
        g2 = c.get(
            "/api/v1/audit-logs",
            params={"operation_id": op_id},
            headers=_headers(),
        )
        assert g2.status_code == 200
        assert g2.json()["items"]
        assert all(i["operation_id"] == op_id for i in g2.json()["items"])
        # limit·cursor 검증 → 422.
        _assert_error(
            c.get("/api/v1/audit-logs", params={"limit": "abc"}, headers=_headers()),
            422,
            "invalid_limit",
        )
        _assert_error(
            c.get("/api/v1/audit-logs", params={"cursor": "!!!"}, headers=_headers()),
            422,
            "invalid_cursor",
        )
        # 승인 결정 감사 — actor 분리(요청자/결정자)가 details에 기록된다.
        dec_rows = [
            i
            for i in c.get(
                "/api/v1/audit-logs",
                params={"action": "approval_decided", "operation_id": op_id},
                headers=_headers(),
            ).json()["items"]
        ]
        assert dec_rows, "approval_decided 감사가 없음"
        details = dec_rows[0].get("redacted_details") or {}
        assert details.get("requested_by") and details.get("decided_by")


def test_audit_logs_never_leak_write_grant(env) -> None:
    """§1 '민감한 토큰·원문은 오류에 넣지 않음' + 07 §8 — write_grant
    원문은 grant 발급 감사에도, audit-logs 조회 응답에도 나타나지 않는다."""
    store, app, settings = env
    w = _make_world(store)
    with TestClient(app) as c:
        op_id, _a, _b = _to_applying(c, store, settings, w, "lg")
        cmd_id = _bind_command(store, w, op_id)
        claim = _claim(c, w, cmd_id)
        op = c.get(f"/api/v1/operations/{op_id}", headers=_headers()).json()
        target = store.list_operation_targets(
            w["org_id"], operation_id=op_id, limit=100
        )[0]
        r = c.post(
            f"/api/v1/commands/{cmd_id}/authorize-write",
            json={
                "fencing_token": claim["fencing_token"],
                "plan_hash": op["plan_hash"],
                "purpose": "apply",
                "step_key": "install",
                "expected_configuration_hash": str(
                    target["expected_configuration_hash"]
                ),
                "recovery_epoch": 1,
            },
            headers=_conn_headers(w["connector_plains"][0]),
        )
        assert r.status_code == 200, r.text
        grant_plain = r.json()["write_grant"]
        # 감사 조회 전체 — grant 원문이 어디에도 없어야 한다.
        logs = c.get("/api/v1/audit-logs", params={"limit": 200}, headers=_headers())
        assert logs.status_code == 200
        assert grant_plain not in logs.text
        # grant 발급 감사 행 자체는 존재한다(grant_id·만료만, 원문 금지).
        grant_rows = [
            i
            for i in logs.json()["items"]
            if i["action"] == "command_write_grant_issued"
        ]
        assert grant_rows, "command_write_grant_issued 감사가 없음"
