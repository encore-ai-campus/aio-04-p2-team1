"""T053 — 자산 도메인 API 계약 테스트 (06_API_설계서 §1·§3~§4, spec 002).

세 층으로 검증한다:

1. 경로 계약 — create_app()의 OpenAPI 스키마가 06_API §3(자산·인벤토리·
   분석)·§4.1(변경·승인)의 신규 경로를 정확한 method로 노출하는지.
   `/asset-sources`는 §3에 경로가 명시되지 않은 설계 결정 확장
   (routers/assets.py docstring 참조) — 존재는 검증하되 계약 외
   경로로 취급하지 않는다.
2. 어휘 계약 — 스캔 상태·위험·완전성(§3), operation action·target
   scope·상태 enum(§4.1·07_DB §6)이 문서 정본과 일치하는지.
   서비스 상수를 문서 어휘와 직접 대조한다 — 라우터가 임의 문자열을
   새로 만들면 여기서 걸린다.
3. 응답 계약 — 실제 요청으로 201/202 비동기 응답이 계약 필드
   (job_id·resource_id·status_url 등, §1 "비동기")를 담는지,
   상태 생성 POST의 Idempotency-Key 필수(§1.2)·오류 봉투
   {error:{code,message,request_id,details}}(§1.1)를 확인한다.
   DB 플로우 자체는 tests/integration이 담당 — 여기서는 계약 표면만.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agentcenter.api.app import create_app  # noqa: E402
from agentcenter.config import Settings  # noqa: E402
from agentcenter.security import hash_token  # noqa: E402
from agentcenter.services.operations import (  # noqa: E402
    ACTIONS,
    OPERATION_STATUSES,
    TARGET_SCOPES,
)
from agentcenter.services.scanner import JOB_KIND as SCAN_JOB_KIND  # noqa: E402
from agentcenter.store.db import Store  # noqa: E402

_SNAKE = re.compile(r"^[a-z][a-z0-9_]*$")

# ---- 06_API §3~§4 경로 계약 (method → path) ----
# conflict-checks·merge-proposals·approval-requests·apply·cancel·
# rollback·connector commands는 M3/M4 범위 — tasks.md Notes에 따라
# 본 스펙에서 라우트를 만들지 않으므로 EXPECTED에 넣지 않는다.
EXPECTED: dict[str, set[str]] = {
    # §3 자산·인벤토리·분석
    "/api/v1/inventory": {"get"},
    "/api/v1/inventory-snapshots": {"post"},
    "/api/v1/assets": {"get"},
    "/api/v1/assets/{asset_id}": {"get"},
    "/api/v1/asset-imports": {"post"},
    "/api/v1/readme-analyses": {"post"},
    "/api/v1/readme-analyses/{analysis_id}": {"get"},
    "/api/v1/scans": {"post"},
    "/api/v1/scans/{scan_id}": {"get"},
    # §4.1 변경 생성·조회·스캔 (승인·apply·cancel·rollback은 M3)
    "/api/v1/operations": {"get", "post"},
    "/api/v1/operations/{operation_id}": {"get"},
    "/api/v1/operations/{operation_id}/scan": {"post"},
    # §3 미명시 확장 — 허용 출처 관리 진입점(T019, routers/assets.py 주석)
    "/api/v1/asset-sources": {"get", "post"},
    # M5 — capability 조회(06_API §3) 라우터 신설
    "/api/v1/capabilities": {"get"},
}

# 06_API §3 — "스캔 상태는 queued/running/completed/failed/timed_out,
# 위험은 low/medium/high/critical/unknown, 검사 완전성은
# complete/partial/unknown".
CONTRACT_SCAN_STATUSES = {"queued", "running", "completed", "failed", "timed_out"}
CONTRACT_SCAN_RISKS = {"low", "medium", "high", "critical", "unknown"}
CONTRACT_SCAN_COMPLETENESS = {"complete", "partial", "unknown"}

# 06_API §4.1 — action 예시 install + capability action enum 공유,
# scope는 "user, project, local, workspace 중 허용된 값".
# merge_apply는 spec 004(merge-proposals)에서 구현 — merge_proposal_id 필수.
CONTRACT_ACTIONS = {"install", "remove", "enable", "disable", "disconnect", "merge_apply"}
CONTRACT_TARGET_SCOPES = {"user", "project", "local", "workspace"}

# 07_DB §6 — "변경 상태는 planned/scanning/awaiting_approval/applying/
# verifying/completed/blocked/failed/rollback_pending/rolled_back/
# partial/cancelled".
CONTRACT_OPERATION_STATUSES = {
    "planned",
    "scanning",
    "awaiting_approval",
    "applying",
    "verifying",
    "completed",
    "blocked",
    "failed",
    "rollback_pending",
    "rolled_back",
    "partial",
    "cancelled",
}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """api_key principal(첫 active 조직·operator) + llm_model 설정 —
    readme-analyses의 외부 전송 정책(llm_model 존재)을 통과시키기 위함."""
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    settings = Settings(
        mode="debug",
        db_path=tmp_path / "agentcenter.db",
        artifact_root=tmp_path / "artifacts",
        llm_model="contract-test-model",
    )
    store = Store(tmp_path / "agentcenter.db")
    app = create_app(settings=settings, store=store)
    yield store, app, settings
    store.close()


def _headers() -> dict[str, str]:
    return {"Authorization": "Bearer test-machine-key"}


def _make_world(store: Store) -> dict[str, Any]:
    """계약 검증용 최소 세계 — 조직·머신·스냅샷·허용 출처·자산+버전.

    api_key principal은 멤버십 없이 첫 active 조직을 operator로 본다
    (deps.py 계약 — tests/integration과 동일 전제)."""
    org = store.create_organization("ContractOrg")
    org_id = str(org["id"])
    machine = store.create_machine(org_id, "contract-box", os="linux")
    snap = store.create_inventory_snapshot(
        organization_id=org_id,
        machine_id=str(machine["id"]),
        configuration_hash="cfg-contract",
    )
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
        name="contract-skill",
        asset_type="skill",
        provider="acme",
        license="MIT",
    )
    # manifest.readme.text — resolve_readme_input이 artifact 없이
    # README를 해석하는 경로(analyses 202 선행 조건).
    version = store.create_asset_version(
        asset_id=str(asset["id"]),
        source_ref="v1.0.0",
        content_hash="sha256:contract-demo",
        manifest={"readme": {"text": "# Contract Skill\n\nDoes contract things."}},
    )
    return {
        "org_id": org_id,
        "machine_id": str(machine["id"]),
        "snapshot_id": str(snap["id"]),
        "source_id": str(source["id"]),
        "asset_id": str(asset["id"]),
        "version_id": str(version["id"]),
    }


def _assert_error(resp: Any, status: int, code: str) -> dict[str, Any]:
    """오류 봉투 공통 검증 — test_error_contract.py와 동일 규약."""
    assert resp.status_code == status, resp.text
    body = resp.json()
    assert set(body["error"]) >= {"code", "message", "request_id", "details"}
    err = body["error"]
    assert err["code"] == code
    assert _SNAKE.match(err["code"]), f"non snake_case code: {err['code']}"
    assert isinstance(err["message"], str) and err["message"]
    assert isinstance(err["details"], dict)
    return err


def _assert_202(resp: Any, *required: str) -> dict[str, Any]:
    """06_API §1 비동기 계약 — 202 + job_id 등 필수 키."""
    assert resp.status_code == 202, resp.text
    body = resp.json()
    for key in required:
        assert key in body, f"202 응답에 계약 필드 누락: {key} (body={body})"
        assert body[key], f"202 응답 필드가 비어 있음: {key}"
    return body


def test_openapi_exposes_asset_routes(tmp_path) -> None:
    """§3~§4 경로가 OpenAPI 스키마에 method와 함께 노출된다."""
    store = Store(tmp_path / "oa-assets.db")
    try:
        app = create_app(
            settings=Settings(mode="debug", db_path=tmp_path / "oa-assets.db"),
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
        assert not missing, f"OpenAPI에 누락된 자산 경로: {missing}"
    finally:
        store.close()


def test_enum_vocab_matches_contract() -> None:
    """서비스 enum 상수가 06_API §3·§4.1·07_DB §6 어휘와 정확히 일치."""
    # scans.py의 _SCAN_STATUSES/_RISKS/_COMPLETENESS는 비공개 —
    # 공개 상수(SCAN job kind)와 별개로 라우터 응답 경로를 검증하기 위해
    # services 계층의 정본 집합을 직접 대조한다.
    from agentcenter.api.routers import scans as scans_router

    assert scans_router._SCAN_STATUSES == CONTRACT_SCAN_STATUSES
    assert scans_router._RISKS == CONTRACT_SCAN_RISKS
    assert scans_router._COMPLETENESS == CONTRACT_SCAN_COMPLETENESS
    assert ACTIONS == CONTRACT_ACTIONS
    assert TARGET_SCOPES == CONTRACT_TARGET_SCOPES
    assert OPERATION_STATUSES == CONTRACT_OPERATION_STATUSES
    # scan job kind는 workers 등록 kind와 동일 문자열 — dispatcher 계약.
    assert SCAN_JOB_KIND == "asset_scan"


def test_asset_imports_202_contract_and_idempotency(env) -> None:
    """POST /asset-imports — §3 202 job + §1.2 Idempotency-Key 필수."""
    store, app, _settings = env
    _make_world(store)
    body = {"source_url": "https://github.com/acme/demo/archive.zip", "ref": "v1.0.0"}
    with TestClient(app) as c:
        # Idempotency-Key 누락 → 422 idempotency_key_required (§1.2).
        _assert_error(
            c.post("/api/v1/asset-imports", json=body, headers=_headers()),
            422,
            "idempotency_key_required",
        )
        r = c.post(
            "/api/v1/asset-imports",
            json=body,
            headers={**_headers(), "Idempotency-Key": "contract-imp-1"},
        )
        data = _assert_202(r, "job_id", "resource_id", "status_url")
        # §1 비동기 + §3 "202 job, 고정 ref의 asset_version_id" —
        # resource_type은 완료 시 asset_version_id로 확정되는 자원 종류.
        assert data["resource_type"] == "asset_version"
        assert data["status"] == "queued"
        assert data["status_url"] == f"/api/v1/jobs/{data['job_id']}"
        # 멱등 재생 — 같은 키+body는 같은 job_id.
        r2 = c.post(
            "/api/v1/asset-imports",
            json=body,
            headers={**_headers(), "Idempotency-Key": "contract-imp-1"},
        )
        assert r2.status_code == 202
        assert r2.json()["job_id"] == data["job_id"]
        # allowlist 밖 호스트 → 403 asset_source_not_allowed.
        _assert_error(
            c.post(
                "/api/v1/asset-imports",
                json={"source_url": "https://evil.example.com/x.zip", "ref": "v1"},
                headers={**_headers(), "Idempotency-Key": "contract-imp-2"},
            ),
            403,
            "asset_source_not_allowed",
        )


def test_asset_sources_contract(env) -> None:
    """GET/POST /asset-sources — §3 확장 경로, 201 생성 + 목록 items."""
    store, app, _settings = env
    _make_world(store)
    with TestClient(app) as c:
        # 목록 — viewer+ (api_key는 operator 취급).
        r = c.get("/api/v1/asset-sources", headers=_headers())
        assert r.status_code == 200
        items = r.json()["items"]
        assert any(i["source_url"] == "https://github.com/acme" for i in items)
        # 생성 — Idempotency-Key 필수, 201 + source 필드.
        _assert_error(
            c.post(
                "/api/v1/asset-sources",
                json={"source_url": "https://gitlab.com/acme"},
                headers=_headers(),
            ),
            422,
            "idempotency_key_required",
        )
        r2 = c.post(
            "/api/v1/asset-sources",
            json={"source_url": "https://gitlab.com/acme", "allowed": True},
            headers={**_headers(), "Idempotency-Key": "contract-src-1"},
        )
        assert r2.status_code == 201, r2.text
        src = r2.json()
        assert src["id"] and src["source_url"] == "https://gitlab.com/acme"
        assert src["allowed"] is True
        # 동일 URL 재등록 → 409 source_exists.
        _assert_error(
            c.post(
                "/api/v1/asset-sources",
                json={"source_url": "https://gitlab.com/acme"},
                headers={**_headers(), "Idempotency-Key": "contract-src-2"},
            ),
            409,
            "source_exists",
        )


def test_assets_list_and_detail_contract(env) -> None:
    """GET /assets·GET /assets/{id} — §3 목록/상세 필드."""
    store, app, _settings = env
    w = _make_world(store)
    with TestClient(app) as c:
        r = c.get("/api/v1/assets", params={"query": "contract-skill"}, headers=_headers())
        assert r.status_code == 200
        body = r.json()
        assert set(body) >= {"items", "next_cursor"}
        assert len(body["items"]) == 1
        asset = body["items"][0]
        # §1 "이름·summary 등 표시 필드는 모델 ID·내부 ID를 대체하지 않는다"
        # + US2 description_ko/recommendation 자리.
        for key in (
            "id",
            "name",
            "provider",
            "license",
            "license_status",
            "source",
            "latest_version",
        ):
            assert key in asset, f"asset 목록 항목에 필드 누락: {key}"
        assert asset["license_status"] == "declared"
        assert asset["latest_version"]["source_ref"] == "v1.0.0"

        d = c.get(f"/api/v1/assets/{w['asset_id']}", headers=_headers())
        assert d.status_code == 200
        detail = d.json()
        # §3 "출처·버전·권한·호환성과 README 참조".
        for key in ("versions", "compatibility", "source"):
            assert key in detail, f"asset 상세에 필드 누락: {key}"
        assert detail["versions"][0]["manifest"]["readme"]["text"]
        assert detail["compatibility"]["status"] == "unknown"
        # 존재 은닉 — 다른 ID는 404 not_found.
        _assert_error(
            c.get("/api/v1/assets/no-such-asset", headers=_headers()),
            404,
            "not_found",
        )


def test_asset_detail_versions_newest_first(env, monkeypatch) -> None:
    """C4 — 상세 versions는 최신 우선(DESC) — versions[0]==latest_version."""
    store, app, _settings = env
    from agentcenter.store.catalog_domain import assets

    monkeypatch.setattr(assets, "_now", lambda: datetime(2026, 12, 9, tzinfo=UTC))
    w = _make_world(store)
    v_old = w["version_id"]
    monkeypatch.setattr(assets, "_new_id", lambda: "0" * 32)
    v_new = store.create_asset_version(
        asset_id=w["asset_id"],
        source_ref="v2.0.0",
        content_hash="sha256:newer",
    )
    with TestClient(app) as c:
        detail = c.get(f"/api/v1/assets/{w['asset_id']}", headers=_headers()).json()
        assert [v["id"] for v in detail["versions"]] == [
            str(v_new["id"]),
            str(v_old),
        ]
        assert detail["versions"][0]["id"] == detail["latest_version"]["id"]


def test_inventory_contract(env) -> None:
    """POST /inventory-snapshots(커넥터 전용)·GET /inventory — §3."""
    store, app, _settings = env
    w = _make_world(store)
    connector_cred = "conn-cred-contract"
    store.create_connector(w["org_id"], w["machine_id"], hash_token(connector_cred))
    snap_body = {
        "client_id": "client-1",
        "scope": "project",
        "configuration_hash": "cfg-contract-2",
        "entries": [{"native_id": "skill:contract", "name": "contract-skill", "enabled": True}],
    }
    with TestClient(app) as c:
        # 커넥터 전용 — api_key principal은 403.
        _assert_error(
            c.post(
                "/api/v1/inventory-snapshots",
                json=snap_body,
                headers={**_headers(), "Idempotency-Key": "contract-snap-0"},
            ),
            403,
            "forbidden",
        )
        conn = {"Authorization": f"Bearer {connector_cred}"}
        # Idempotency-Key 누락 → 422.
        _assert_error(
            c.post("/api/v1/inventory-snapshots", json=snap_body, headers=conn),
            422,
            "idempotency_key_required",
        )
        r = c.post(
            "/api/v1/inventory-snapshots",
            json=snap_body,
            headers={**conn, "Idempotency-Key": "contract-snap-1"},
        )
        assert r.status_code == 201, r.text
        data = r.json()
        # §3 "불변 snapshot_id" — 201 동기 응답(비동기 아님).
        assert data["snapshot_id"] and data["machine_id"] == w["machine_id"]
        assert data["entry_count"] == 1

        # GET /inventory — machine_id 필터 + items/next_cursor.
        g = c.get(
            "/api/v1/inventory",
            params={"machine_id": w["machine_id"]},
            headers=_headers(),
        )
        assert g.status_code == 200
        inv = g.json()
        assert set(inv) >= {"items", "next_cursor"}
        assert any(i.get("native_id") == "skill:contract" for i in inv["items"])
        # §3 "대상별 자산과 활성·공유 의존성" — 항목은 machine/asset/
        # dependencies/shared 필드를 담는다(이름은 asset 브리프 안).
        item = inv["items"][0]
        for key in ("machine_id", "asset", "asset_version", "dependencies", "shared"):
            assert key in item, f"inventory 항목에 필드 누락: {key}"


def test_readme_analyses_contract(env) -> None:
    """POST/GET /readme-analyses — §3 202 analysis_id·job_id + 상세 필드."""
    store, app, _settings = env
    w = _make_world(store)
    with TestClient(app) as c:
        _assert_error(
            c.post(
                "/api/v1/readme-analyses",
                json={"asset_version_id": w["version_id"]},
                headers=_headers(),
            ),
            422,
            "idempotency_key_required",
        )
        r = c.post(
            "/api/v1/readme-analyses",
            json={"asset_version_id": w["version_id"], "target_language": "ko"},
            headers={**_headers(), "Idempotency-Key": "contract-an-1"},
        )
        data = _assert_202(
            r, "analysis_id", "job_id", "resource_id", "resource_type", "status_url"
        )
        assert data["status"] == "queued"
        # M4 — 06 §1 비동기 계약: resource_id는 분석 행 id, status_url은 조회 경로.
        assert data["resource_id"] == data["analysis_id"]
        assert data["resource_type"] == "readme_analysis"
        assert data["status_url"] == f"/api/v1/readme-analyses/{data['analysis_id']}"

        g = c.get(f"/api/v1/readme-analyses/{data['analysis_id']}", headers=_headers())
        assert g.status_code == 200
        detail = g.json()
        # §3 "요약·번역·원문 링크·해시·읽은 범위" + 조직 스코프 404.
        for key in (
            "id",
            "asset_version_id",
            "language",
            "status",
            "source_hash",
            "source_link",
            "commit",
            "summary",
            "translation",
            "covered_ranges",
            "unverified",
        ):
            assert key in detail, f"analysis 상세에 필드 누락: {key}"
        assert detail["status"] == "queued"
        assert detail["commit"] == "v1.0.0"
        _assert_error(
            c.get("/api/v1/readme-analyses/no-such", headers=_headers()),
            404,
            "not_found",
        )


def test_scans_contract(env) -> None:
    """POST/GET /scans — §3 202 scan_id·job_id + 상태·위험·완전성 enum."""
    store, app, _settings = env
    w = _make_world(store)
    with TestClient(app) as c:
        _assert_error(
            c.post(
                "/api/v1/scans",
                json={"asset_version_id": w["version_id"]},
                headers=_headers(),
            ),
            422,
            "idempotency_key_required",
        )
        r = c.post(
            "/api/v1/scans",
            json={"asset_version_id": w["version_id"]},
            headers={**_headers(), "Idempotency-Key": "contract-scan-1"},
        )
        data = _assert_202(
            r, "scan_id", "job_id", "resource_id", "resource_type", "status_url"
        )
        assert data["status"] == "queued"
        # M4 — resource_id는 scan_report id, status_url은 스캔 조회 경로.
        assert data["resource_id"] == data["scan_id"]
        assert data["resource_type"] == "scan_report"
        assert data["status_url"] == f"/api/v1/scans/{data['scan_id']}"

        g = c.get(f"/api/v1/scans/{data['scan_id']}", headers=_headers())
        assert g.status_code == 200
        scan = g.json()
        # §3 "상태·위험·근거·미검사 범위·규칙 버전" — enum은 §3 어휘 안.
        assert scan["status"] in CONTRACT_SCAN_STATUSES
        assert scan["risk"] in CONTRACT_SCAN_RISKS
        assert scan["completeness"] in CONTRACT_SCAN_COMPLETENESS
        for key in ("findings", "uninspected", "rule_version", "content_hash"):
            assert key in scan, f"scan 상세에 필드 누락: {key}"
        _assert_error(
            c.get("/api/v1/scans/no-such", headers=_headers()),
            404,
            "not_found",
        )


def test_operations_contract(env) -> None:
    """POST/GET /operations + POST /operations/{id}/scan — §4.1."""
    store, app, _settings = env
    w = _make_world(store)
    op_body = {
        "action": "install",
        "asset_version_id": w["version_id"],
        "expected_snapshot_id": w["snapshot_id"],
        "targets": [{"machine_id": w["machine_id"], "scope": "user"}],
    }
    with TestClient(app) as c:
        # Idempotency-Key 누락 → 422.
        _assert_error(
            c.post("/api/v1/operations", json=op_body, headers=_headers()),
            422,
            "idempotency_key_required",
        )
        r = c.post(
            "/api/v1/operations",
            json=op_body,
            headers={**_headers(), "Idempotency-Key": "contract-op-1"},
        )
        assert r.status_code == 201, r.text
        op = r.json()
        # §4.1 "201 planned·plan_hash·version".
        assert op["status"] == "planned"
        assert op["status"] in CONTRACT_OPERATION_STATUSES
        assert len(op["plan_hash"]) == 64
        assert op["version"] == 1
        assert op["expected_snapshot_id"] == w["snapshot_id"]
        assert op["targets"][0]["machine_id"] == w["machine_id"]
        assert op["targets"][0]["expected_snapshot_id"] == w["snapshot_id"]

        # 목록 — items/next_cursor + 상태 필터 enum 검증.
        g = c.get("/api/v1/operations", headers=_headers())
        assert g.status_code == 200
        assert set(g.json()) >= {"items", "next_cursor"}
        assert any(i["id"] == op["id"] for i in g.json()["items"])
        _assert_error(
            c.get("/api/v1/operations", params={"status": "bogus"}, headers=_headers()),
            422,
            "validation_failed",
        )

        # 상세 — 계획·검사·승인 자리.
        d = c.get(f"/api/v1/operations/{op['id']}", headers=_headers())
        assert d.status_code == 200
        detail = d.json()
        assert detail["plan_hash"] == op["plan_hash"]
        assert "scan" in detail and "approvals" in detail

        # POST /operations/{id}/scan — 202 scanning (§4.1).
        _assert_error(
            c.post(
                f"/api/v1/operations/{op['id']}/scan",
                json={},
                headers=_headers(),
            ),
            422,
            "idempotency_key_required",
        )
        s = c.post(
            f"/api/v1/operations/{op['id']}/scan",
            json={},
            headers={**_headers(), "Idempotency-Key": "contract-opscan-1"},
        )
        data = _assert_202(
            s, "job_id", "status_url", "resource_id", "resource_type"
        )
        assert data["operation_id"] == op["id"]
        assert data["status"] == "scanning"
        # M4 — 202 비동기 계약 필드.
        assert data["resource_id"] == op["id"]
        assert data["resource_type"] == "operation"
        assert data["status_url"] == f"/api/v1/operations/{op['id']}"

        # 존재 은닉 — 다른 ID는 404.
        _assert_error(
            c.get("/api/v1/operations/no-such", headers=_headers()),
            404,
            "not_found",
        )


def test_capabilities_contract(env) -> None:
    """GET /capabilities — M5: 조직+전역 레코드, 같은 자연키는 조직 우선."""
    store, app, _settings = env
    w = _make_world(store)
    org_id = w["org_id"]
    # 전역 레코드 + 같은 자연키의 조직 레코드 — 조직이 덮어써야 한다.
    store.upsert_capability_record(
        organization_id="",
        client_family="claude",
        action="install",
        support_level="manual",
        version_range=">=1.0",
        os="linux",
        asset_type="skill",
        verified=True,
    )
    store.upsert_capability_record(
        organization_id=org_id,
        client_family="claude",
        action="install",
        support_level="verified_auto",
        version_range=">=1.0",
        os="linux",
        asset_type="skill",
        verified=True,
    )
    # 다른 자연키 전역 레코드 — 필터 없이도 노출된다.
    store.upsert_capability_record(
        organization_id="",
        client_family="codex",
        action="install",
        support_level="unsupported",
        asset_type="skill",
    )
    with TestClient(app) as c:
        r = c.get(
            "/api/v1/capabilities",
            params={"client_family": "claude"},
            headers=_headers(),
        )
        assert r.status_code == 200, r.text
        items = r.json()["items"]
        assert len(items) == 1
        assert items[0]["support_level"] == "verified_auto"  # org가 전역 manual을 덮어씀
        assert items[0]["verified_at"]
        assert items[0]["organization_id"] == org_id
        # 필터 없는 목록 — codex 전역 레코드도 보인다.
        r2 = c.get("/api/v1/capabilities", headers=_headers())
        fams = {i["client_family"] for i in r2.json()["items"]}
        assert {"claude", "codex"} <= fams
        # 존재하지 않는 필터 → 빈 items.
        r3 = c.get(
            "/api/v1/capabilities",
            params={"client_family": "no-such"},
            headers=_headers(),
        )
        assert r3.json()["items"] == []


def test_session_secret_not_leaked_in_error(env) -> None:
    """§1 "민감한 토큰·원문은 오류에 넣지 않음" — credential 원문 비포함."""
    _store, app, _settings = env
    with TestClient(app) as c:
        r = c.post("/api/v1/connectors/enroll", json={"token": "enr_supersecret-xyz"})
        assert r.status_code == 401
        assert "enr_supersecret-xyz" not in r.text
