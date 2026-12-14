"""spec 004 계약 테스트 — 06_API_설계서 §3 conflict-checks/merge-proposals.

대조 항목:
- §3 경로 표: POST /conflict-checks, GET /conflict-checks/{id},
  POST /merge-proposals, GET/PATCH /merge-proposals/{id} — OpenAPI 노출.
- §1 비동기 계약: 두 POST는 202 + check_id/proposal_id·job_id·resource_*
  필수 키를 반환한다(실제 라우트 호출로 검증).
- 07_DB §5 enum: conflicts.kind 5종·merge_proposals.status 4종이
  서비스·라우터 어휘와 일치한다.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.services import conflict_rules as rules
from agentcenter.store.db import Store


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


def _headers() -> dict[str, str]:
    return {"Authorization": "Bearer test-machine-key"}


EXPECTED = {
    "/api/v1/conflict-checks": {"post", "get"},
    "/api/v1/conflict-checks/{check_id}": {"get"},
    "/api/v1/conflicts": {"get"},
    "/api/v1/merge-proposals": {"post", "get"},
    "/api/v1/merge-proposals/{proposal_id}": {"get", "patch"},
}


def test_openapi_exposes_conflict_merge_routes(tmp_path) -> None:
    """06_API §3 — conflict-checks/merge-proposals 경로가 OpenAPI에 노출."""
    store = Store(tmp_path / "oa-cm.db")
    try:
        app = create_app(
            settings=Settings(mode="debug", db_path=tmp_path / "oa-cm.db"),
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
        assert not missing, f"OpenAPI에 누락된 M4 경로: {missing}"
    finally:
        store.close()


def test_conflict_check_202_contract(env) -> None:
    """POST /conflict-checks — §1 202 + check_id·job_id·resource_* 필수."""
    store, app, _settings = env
    org = store.create_organization("COrg")
    machine = store.create_machine(str(org["id"]), "c-box")
    snap = store.create_inventory_snapshot(
        organization_id=str(org["id"]),
        machine_id=str(machine["id"]),
        configuration_hash="cfg-c",
    )
    source = store.create_source(
        organization_id=str(org["id"]), source_url="https://example.com"
    )
    asset = store.create_asset(
        organization_id=str(org["id"]),
        source_id=str(source["id"]),
        name="c-skill",
        asset_type="skill",
    )
    version = store.create_asset_version(
        asset_id=str(asset["id"]), source_ref="v1", content_hash="h-c"
    )
    with TestClient(app) as c:
        r = c.post(
            "/api/v1/conflict-checks",
            json={
                "snapshot_id": str(snap["id"]),
                "asset_version_id": str(version["id"]),
            },
            headers={**_headers(), "Idempotency-Key": "cc-contract"},
        )
        assert r.status_code == 202, r.text
        body = r.json()
        for key in ("check_id", "job_id", "resource_id", "resource_type", "status_url"):
            assert key in body and body[key], f"202 응답 필드 누락: {key}"
        assert body["resource_type"] == "conflict_check"


def test_merge_proposal_202_contract(env) -> None:
    """POST /merge-proposals — §1 202 + proposal_id·job_id·resource_* 필수."""
    store, app, _settings = env
    org = store.create_organization("POrg")
    source = store.create_source(
        organization_id=str(org["id"]), source_url="https://example.com"
    )
    vids = []
    for i in range(2):
        asset = store.create_asset(
            organization_id=str(org["id"]),
            source_id=str(source["id"]),
            name=f"p-skill-{i}",
            asset_type="skill",
            license="MIT",
        )
        v = store.create_asset_version(
            asset_id=str(asset["id"]),
            source_ref=f"v{i}",
            content_hash=f"h-p{i}",
            manifest={"restrictions": "MIT notice"},
        )
        vids.append(str(v["id"]))
    with TestClient(app) as c:
        r = c.post(
            "/api/v1/merge-proposals",
            json={"source_version_ids": vids},
            headers={**_headers(), "Idempotency-Key": "mp-contract"},
        )
        assert r.status_code == 202, r.text
        body = r.json()
        for key in ("proposal_id", "job_id", "resource_id", "resource_type", "status_url"):
            assert key in body and body[key], f"202 응답 필드 누락: {key}"
        assert body["resource_type"] == "merge_proposal"


def test_enum_vocab_matches_contract() -> None:
    """07_DB §5 — conflicts.kind·review_status·severity, proposal.status."""
    assert rules.CONFLICT_KINDS == {
        "exact_duplicate",
        "semantic_similar",
        "config",
        "policy",
        "dependency",
    }
    assert rules.REVIEW_STATUSES == {"open", "advisory", "resolved", "dismissed", "noted"}
    assert rules.CONFLICT_SEVERITIES == {"info", "low", "medium", "high"}
    # merge_apply는 문서·설정 diff만 — 금지 kind는 계약상 존재하면 안 된다.
    assert rules.ALLOWED_DIFF_KINDS == {"document", "config"}
    assert not (rules.ALLOWED_DIFF_KINDS & rules.FORBIDDEN_DIFF_KINDS)
