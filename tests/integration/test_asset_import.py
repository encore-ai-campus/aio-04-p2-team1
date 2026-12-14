"""IT-004 — 자산 검색·고정 import 통합 테스트 (spec US1, T014).

검증:
- POST /asset-imports → 202 {job_id, resource_id} + Idempotency-Key
  재생/충돌, operator+ 권한, 허용 출처 allowlist 거부.
- dispatcher run_dispatch_cycle → asset_import handler → job completed,
  resource_id가 asset_version_id로 확정.
- GET /assets 검색 필터·GET /assets/{id} 상세, 조직 격리(404).
- fetch 실패(SSRF 차단 등) → job failed, 자산 미등록.

네트워크는 monkeypatch로 차단 — fetcher의 SSRF 단위 테스트(UT-016)가
실제 방어를 담당하고, 여기서는 job→handler→store 경로를 검증한다.

주의: TestClient의 `with` 블록은 종료 시 lifespan shutdown으로 store를
닫으므로 테스트당 하나의 블록만 연다(dispatcher 호출도 블록 안에서).
"""

from __future__ import annotations

import io
import json
import secrets
import zipfile
from datetime import timedelta
from typing import Any

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agentcenter.api.app import create_app  # noqa: E402
from agentcenter.config import Settings  # noqa: E402
from agentcenter.security import SESSION_COOKIE, hash_token  # noqa: E402
from agentcenter.services import catalog  # noqa: E402
from agentcenter.services.fetcher import FetchError, FetchResult  # noqa: E402
from agentcenter.store.db import Store  # noqa: E402
from agentcenter.store.util import _iso, _now  # noqa: E402
from agentcenter.workers.dispatcher import (  # noqa: E402
    default_handlers,
    run_dispatch_cycle,
)

SOURCE_URL = "https://github.com/acme/demo-skill/archive/refs/tags/v1.0.0.zip"
REF = "v1.0.0"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """엄격 인증 + 임시 artifact root 환경 — (store, app, settings)."""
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


def _user_org(store, *, org_name: str, role: str, sub: str):
    user = store.upsert_oidc_user(
        "https://idp.test", sub, display_name=sub, email=f"{sub}@example.com"
    )
    org = store.create_organization(org_name)
    store.ensure_membership(str(org["id"]), str(user["id"]), role=role)
    return org, user


def _session_token(store, user_id: str, org_id: str) -> str:
    token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(user_id, hash_token(token), org_id=org_id)
    return token


def _zip_pkg() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "manifest.json",
            json.dumps(
                {
                    "name": "demo-skill",
                    "version": "1.0.0",
                    "license": "MIT",
                    "dependencies": {"dep-a": "^1.0"},
                }
            ).encode(),
        )
        zf.writestr("SKILL.md", b"# Demo Skill\n")
        zf.writestr("README.md", b"# Demo\n\nLicense: MIT\n")
    return buf.getvalue()


def _fake_fetch(data: bytes):
    def _fetch(*args: Any, **kwargs: Any) -> FetchResult:
        return FetchResult(
            data=data,
            final_url=SOURCE_URL,
            content_type="application/zip",
            status_code=200,
        )

    return _fetch


def _force_available(store: Store, job_id: str) -> None:
    with store.tx() as c:
        c.execute(
            "UPDATE jobs SET available_at=? WHERE id=?",
            (_iso(_now() - timedelta(seconds=1)), job_id),
        )


def test_asset_import_end_to_end(env, monkeypatch) -> None:
    """IT-004 본류 — 202→dispatch→completed→asset_version 조회·검색."""
    store, app, settings = env
    org, user = _user_org(store, org_name="OrgImport", role="operator", sub="op1")
    token = _session_token(store, str(user["id"]), str(org["id"]))
    store.create_source(
        organization_id=str(org["id"]),
        source_url="https://github.com/acme",
        allowed=True,
        source_type="github",
        policy_version="pol-1",
    )
    monkeypatch.setattr(catalog, "fetch_url", _fake_fetch(_zip_pkg()))

    with TestClient(app) as c:
        c.cookies.set(SESSION_COOKIE, token)
        r = c.post(
            "/api/v1/asset-imports",
            json={"source_url": SOURCE_URL, "ref": REF},
            headers={"Idempotency-Key": "imp-1"},
        )
        assert r.status_code == 202, r.text
        body = r.json()
        assert body["job_id"] and body["resource_id"]
        assert body["resource_type"] == "asset_version"
        assert body["status"] == "queued"
        job_id = body["job_id"]

        # 멱등 재생 — 같은 키+body는 같은 job_id.
        r2 = c.post(
            "/api/v1/asset-imports",
            json={"source_url": SOURCE_URL, "ref": REF},
            headers={"Idempotency-Key": "imp-1"},
        )
        assert r2.status_code == 202
        assert r2.json()["job_id"] == job_id
        # 같은 키 다른 body → 409.
        r3 = c.post(
            "/api/v1/asset-imports",
            json={"source_url": SOURCE_URL, "ref": "other-ref"},
            headers={"Idempotency-Key": "imp-1"},
        )
        assert r3.status_code == 409

        # job 상태 조회 — 아직 queued, resource_id는 요청 기술자.
        jr = c.get(f"/api/v1/jobs/{job_id}")
        assert jr.status_code == 200
        assert jr.json()["state"] == "queued"
        assert jr.json()["kind"] == "asset_import"

        # dispatcher 1사이클 — asset_import handler가 job을 처리한다.
        stats = run_dispatch_cycle(store, default_handlers(store, settings))
        assert stats["completed"] == 1

        jr = c.get(f"/api/v1/jobs/{job_id}")
        assert jr.json()["state"] == "completed"
        version_id = jr.json()["resource_id"]
        assert version_id and not version_id.startswith("{")

        # 검색 — 이름/제공자 필터.
        lr = c.get("/api/v1/assets", params={"query": "demo-skill"})
        assert lr.status_code == 200
        items = lr.json()["items"]
        assert len(items) == 1
        asset = items[0]
        assert asset["name"] == "demo-skill"
        assert asset["license"] == "MIT"
        assert asset["license_status"] == "declared"
        assert asset["latest_version"]["source_ref"] == REF
        assert asset["latest_version"]["id"] == version_id
        assert asset["source"]["source_url"] == "https://github.com/acme"

        # provider 필터 — provider는 manifest에 없으면 host로 채워진다.
        pr = c.get("/api/v1/assets", params={"provider": "github.com"})
        assert any(i["id"] == asset["id"] for i in pr.json()["items"])
        none = c.get("/api/v1/assets", params={"provider": "nonexistent"})
        assert none.json()["items"] == []

        # 상세 — 버전·권한·artifact·출처.
        dr = c.get(f"/api/v1/assets/{asset['id']}")
        assert dr.status_code == 200
        detail = dr.json()
        assert detail["versions"][0]["content_hash"]
        assert detail["versions"][0]["artifact"]["sha256"]
        assert detail["versions"][0]["permissions"] == []
        assert detail["compatibility"]["status"] == "unknown"


def test_asset_import_rejections(env) -> None:
    """권한·멱등·allowlist 거부 경로."""
    store, app, _settings = env
    org, user = _user_org(store, org_name="OrgDeny", role="operator", sub="op2")
    token = _session_token(store, str(user["id"]), str(org["id"]))
    store.create_source(
        organization_id=str(org["id"]),
        source_url="https://github.com/acme",
        allowed=True,
    )
    org2, user2 = _user_org(store, org_name="OrgOther", role="viewer", sub="view1")
    token2 = _session_token(store, str(user2["id"]), str(org2["id"]))

    with TestClient(app) as c:
        # Idempotency-Key 누락 → 422.
        c.cookies.set(SESSION_COOKIE, token)
        r = c.post("/api/v1/asset-imports", json={"source_url": SOURCE_URL, "ref": REF})
        assert r.status_code == 422
        assert r.json()["error"]["code"] == "idempotency_key_required"

        # 허용 출처 밖 호스트 → 403 asset_source_not_allowed.
        r = c.post(
            "/api/v1/asset-imports",
            json={"source_url": "https://evil.example.net/x.zip", "ref": "r"},
            headers={"Idempotency-Key": "k-evil"},
        )
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "asset_source_not_allowed"

        # 비https 스킴 → 422.
        r = c.post(
            "/api/v1/asset-imports",
            json={"source_url": "http://github.com/acme/x.zip", "ref": "r"},
            headers={"Idempotency-Key": "k-http"},
        )
        assert r.status_code == 422

        # URL 내 자격증명 → 422.
        r = c.post(
            "/api/v1/asset-imports",
            json={"source_url": "https://u:p@github.com/acme/x.zip", "ref": "r"},
            headers={"Idempotency-Key": "k-cred"},
        )
        assert r.status_code == 422

        # viewer는 import 불가 → 403.
        c.cookies.set(SESSION_COOKIE, token2)
        r = c.post(
            "/api/v1/asset-imports",
            json={"source_url": SOURCE_URL, "ref": REF},
            headers={"Idempotency-Key": "k-viewer"},
        )
        assert r.status_code == 403


def test_asset_import_fetch_failure_marks_job_failed(env, monkeypatch) -> None:
    """fetch 정책 거부(사설 IP 등) → 재시도 후 job failed, 자산 미등록."""
    store, app, settings = env
    org, user = _user_org(store, org_name="OrgFail", role="operator", sub="op3")
    token = _session_token(store, str(user["id"]), str(org["id"]))
    store.create_source(
        organization_id=str(org["id"]),
        source_url="https://github.com/acme",
        allowed=True,
    )

    def _blocked(*args: Any, **kwargs: Any) -> FetchResult:
        raise FetchError("private_address", "resolved address is not public")

    monkeypatch.setattr(catalog, "fetch_url", _blocked)

    with TestClient(app) as c:
        c.cookies.set(SESSION_COOKIE, token)
        r = c.post(
            "/api/v1/asset-imports",
            json={"source_url": SOURCE_URL, "ref": REF},
            headers={"Idempotency-Key": "imp-fail"},
        )
        assert r.status_code == 202
        job_id = r.json()["job_id"]

        # 최대 3회 시도 — 매 사이클 available_at을 과거로 돌려 재시도시킨다.
        for _ in range(3):
            stats = run_dispatch_cycle(store, default_handlers(store, settings))
            assert stats["claimed"] >= 1
            _force_available(store, job_id)
        job = store.get_job(job_id)
        assert job is not None and job["state"] == "failed"
        assert job["error_code"] == "AssetImportError"
        assert store.list_assets(str(org["id"])) == []


def test_asset_cross_org_isolation(env, monkeypatch) -> None:
    """조직 A가 import한 자산은 조직 B에 404 — 목록에도 나타나지 않는다."""
    store, app, settings = env
    org_a, user_a = _user_org(store, org_name="OrgA", role="operator", sub="opa")
    org_b, user_b = _user_org(store, org_name="OrgB", role="viewer", sub="opb")
    tok_a = _session_token(store, str(user_a["id"]), str(org_a["id"]))
    tok_b = _session_token(store, str(user_b["id"]), str(org_b["id"]))
    store.create_source(
        organization_id=str(org_a["id"]),
        source_url="https://github.com/acme",
        allowed=True,
    )
    monkeypatch.setattr(catalog, "fetch_url", _fake_fetch(_zip_pkg()))

    with TestClient(app) as c:
        c.cookies.set(SESSION_COOKIE, tok_a)
        r = c.post(
            "/api/v1/asset-imports",
            json={"source_url": SOURCE_URL, "ref": REF},
            headers={"Idempotency-Key": "imp-iso"},
        )
        job_id = r.json()["job_id"]

        stats = run_dispatch_cycle(store, default_handlers(store, settings))
        assert stats["completed"] == 1
        job = store.get_job(job_id)
        assert job is not None
        version = store.get_asset_version(str(job["resource_id"]))
        assert version is not None
        asset_id = str(version["asset_id"])

        c.cookies.set(SESSION_COOKIE, tok_b)
        # 목록에 조직 A 자산이 없다.
        lr = c.get("/api/v1/assets")
        assert all(i["id"] != asset_id for i in lr.json()["items"])
        # 상세 직접 접근도 404.
        dr = c.get(f"/api/v1/assets/{asset_id}")
        assert dr.status_code == 404
        # 다른 조직의 job도 404.
        jr = c.get(f"/api/v1/jobs/{job_id}")
        assert jr.status_code == 404
