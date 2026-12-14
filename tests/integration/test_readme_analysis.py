"""IT-005 — README 비동기 분석 통합 테스트 (06_API §3, spec US3, UT-032).

API → 202 → job dispatch → GET /readme-analyses/{id} 전체 흐름을 검증한다.
LLM은 FakeProvider로 대체 — 실제 모델 API를 호출하지 않는다.

- 202는 분석 완료가 아니다 — dispatch 전 GET은 queued.
- 완료 후 원문 해시·커밋·분석 시각·읽은 범위(covered_ranges)·미확인 표시.
- 큰 README는 프롬프트 창 밖 구간이 covered=false로 남고 status=partial.
- 분석 호출 예산 소진 시 job은 completed지만 분석은 partial+미완료 근거.
- 원문(content_hash)이 다른 asset_version은 별개 분석 — 기존 결과 재사용 없음.
"""

from __future__ import annotations

import json

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agentcenter.api.app import create_app  # noqa: E402
from agentcenter.artifacts.local import LocalArtifactStore  # noqa: E402
from agentcenter.config import Settings  # noqa: E402
from agentcenter.llm.provider import FakeProvider  # noqa: E402
from agentcenter.services import readme_analysis as ra  # noqa: E402
from agentcenter.store.db import Store  # noqa: E402
from agentcenter.workers.dispatcher import default_handlers, run_dispatch_cycle  # noqa: E402

README_EN = """# Demo Tool

Set `OPENAI_API_KEY`, run `npm run build`, config at /etc/demo/app.yaml.
Works with gpt-4o. License: MIT.

```bash
$ python -m demo.cli --serve
```
"""

EXTRACT = {
    "purpose": "asset CLI",
    "features": ["management"],
    "prerequisites": ["OPENAI_API_KEY"],
    "install_scope": "user",
    "config_items": ["/etc/demo/app.yaml"],
    "code_samples": ["python -m demo.cli --serve"],
    "permissions": [],
    "constraints": [],
    "license": "MIT",
}
SUMMARY = {
    "summary": "자산 관리 CLI입니다.",
    "fields": {
        "purpose": "자산 관리 CLI",
        "features": ["관리"],
        "prerequisites": ["OPENAI_API_KEY"],
        "install_scope": "사용자",
        "config_items": ["/etc/demo/app.yaml"],
        "code_notes": "python -m demo.cli --serve",
        "permissions": [],
        "constraints": [],
        "license": "MIT",
    },
}
TRANSLATION = (
    "데모 도구입니다. `OPENAI_API_KEY`를 설정하고 `npm run build`를 실행하세요. "
    "/etc/demo/app.yaml 설정, gpt-4o 지원, 라이선스 MIT.\n"
    "```bash\n$ python -m demo.cli --serve\n```"
)


def _canned() -> FakeProvider:
    return FakeProvider([EXTRACT, SUMMARY, TRANSLATION])


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """엄격 인증 + 분석 스토어 fixture — (store, settings, app, org)."""
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "agentcenter.db")
    settings = Settings(
        mode="debug",
        db_path=tmp_path / "agentcenter.db",
        artifact_root=tmp_path / "artifacts",
        llm_model="fake-model",
    )
    app = create_app(settings=settings, store=store)
    org = store.create_organization("OrgIT")
    yield store, settings, app, org
    store.close()


def _make_version(
    store: Store, settings: Settings, org: dict, *, readme: str, content_hash: str
) -> dict:
    """README artifact + asset + asset_version 생성."""
    org_id = str(org["id"])
    asset = store.create_asset(
        organization_id=org_id, name="demo", asset_type="skill", license="MIT"
    )
    astore = LocalArtifactStore(settings.artifact_root)
    put = astore.put(org_id, readme.encode("utf-8"), media_type="text/markdown")
    ref = store.create_artifact_ref(
        org_id,
        storage_key=put["storage_key"],
        sha256=put["sha256"],
        size_bytes=put["size_bytes"],
        media_type="text/markdown",
    )
    return store.create_asset_version(
        asset_id=str(asset["id"]),
        source_ref="commit-deadbeef",
        content_hash=content_hash,
        manifest={"source_link": "https://example.com/demo"},
        artifact_ref_id=str(ref["id"]),
    )


def _dispatch(store: Store, settings: Settings) -> dict:
    return run_dispatch_cycle(store, default_handlers(store, settings))


def _auth() -> dict[str, str]:
    return {"X-API-Key": "test-machine-key"}


def test_it005_post_dispatch_get_completed(env, monkeypatch) -> None:
    """202→job→analysis 완료 조회 — 해시·커밋·범위·미확인 포함."""
    store, settings, app, org = env
    version = _make_version(store, settings, org, readme=README_EN, content_hash="h1")
    provider = _canned()
    monkeypatch.setattr(ra, "_make_provider", lambda _s: provider)

    with TestClient(app) as c:
        r = c.post(
            "/api/v1/readme-analyses",
            json={"asset_version_id": version["id"], "target_language": "ko"},
            headers={**_auth(), "Idempotency-Key": "it005-1"},
        )
        assert r.status_code == 202, r.text
        body = r.json()
        assert body["status"] == "queued"
        analysis_id, job_id = body["analysis_id"], body["job_id"]

        # 202는 완료가 아니다 — dispatch 전에는 queued.
        g = c.get(f"/api/v1/readme-analyses/{analysis_id}", headers=_auth())
        assert g.status_code == 200
        assert g.json()["status"] == "queued"

        # 멱등 재생 — 같은 키+본문은 같은 analysis_id.
        r2 = c.post(
            "/api/v1/readme-analyses",
            json={"asset_version_id": version["id"], "target_language": "ko"},
            headers={**_auth(), "Idempotency-Key": "it005-1"},
        )
        assert r2.status_code == 202
        assert r2.json()["analysis_id"] == analysis_id

        # job dispatch — TestClient lifespan이 종료 시 store를 닫으므로
        # dispatch도 같은 컨텍스트 안에서 실행한다.
        stats = _dispatch(store, settings)
        assert stats["completed"] >= 1
        assert store.get_job(job_id)["state"] == "completed"  # type: ignore[index]

        g = c.get(f"/api/v1/readme-analyses/{analysis_id}", headers=_auth())
        assert g.status_code == 200
        data = g.json()
        assert data["status"] == "completed"
        assert data["source_hash"] == "h1"
        assert data["commit"] == "commit-deadbeef"
        assert data["source_link"] == "https://example.com/demo"
        assert data["job_id"] == job_id
        assert "analysis=readme-analysis-1" in data["model_version"]
        assert data["summary"]["fields"]["license"] == "MIT"
        assert data["translation"]
        assert data["covered_ranges"]
        assert all(r["covered"] for r in data["covered_ranges"])
        assert isinstance(data["unverified"], list)


def test_it005_partial_input_covered_ranges(env, monkeypatch) -> None:
    """프롬프트 창 밖 원문은 covered=false — 부분 입력이 표시된다."""
    store, settings, app, org = env
    big = "# Big\n" + ("filler line with token\n" * 9000)  # > PROMPT_MAX_CHARS
    version = _make_version(store, settings, org, readme=big, content_hash="h-big")
    monkeypatch.setattr(ra, "_make_provider", lambda _s: _canned())
    monkeypatch.setattr(ra, "PROMPT_MAX_CHARS", 3000)

    with TestClient(app) as c:
        r = c.post(
            "/api/v1/readme-analyses",
            json={"asset_version_id": version["id"]},
            headers={**_auth(), "Idempotency-Key": "it005-big"},
        )
        assert r.status_code == 202, r.text
        analysis_id = r.json()["analysis_id"]

        _dispatch(store, settings)

        row = store.get_readme_analysis(analysis_id)
        assert row is not None
        assert row["status"] == "partial"
        covered = json.loads(str(row["covered_ranges"]))
        assert any(r["covered"] is False for r in covered)


def test_it005_budget_exhausted_incomplete(env, monkeypatch) -> None:
    """UT-032 — llm_calls 한도 소진 시 job completed·분석 partial+근거."""
    store, settings, app, org = env
    version = _make_version(store, settings, org, readme=README_EN, content_hash="h-budget")
    tight = Settings(
        mode="debug",
        db_path=settings.db_path,
        artifact_root=settings.artifact_root,
        llm_model="fake-model",
        analysis_max_llm_calls=1,
    )
    app.state.settings = tight
    provider = _canned()
    monkeypatch.setattr(ra, "_make_provider", lambda _s: provider)

    with TestClient(app) as c:
        r = c.post(
            "/api/v1/readme-analyses",
            json={"asset_version_id": version["id"]},
            headers={**_auth(), "Idempotency-Key": "it005-budget"},
        )
        assert r.status_code == 202, r.text
        analysis_id, job_id = r.json()["analysis_id"], r.json()["job_id"]

        _dispatch(store, tight)

        row = store.get_readme_analysis(analysis_id)
        assert row is not None
        assert row["status"] == "partial"
        summary = json.loads(str(row["summary"]))
        assert any("budget_exhausted" in u for u in summary["unverified"])
        assert store.get_job(job_id)["state"] == "completed"  # type: ignore[index]


def test_it005_new_content_hash_gets_new_analysis(env, monkeypatch) -> None:
    """원문 변경(content_hash 상이) → 기존 분석 재사용 없이 새 분석."""
    store, settings, app, org = env
    v1 = _make_version(store, settings, org, readme=README_EN, content_hash="hash-A")
    v2 = _make_version(
        store, settings, org, readme=README_EN + "\nchanged\n", content_hash="hash-B"
    )
    monkeypatch.setattr(ra, "_make_provider", lambda _s: _canned())

    with TestClient(app) as c:
        r1 = c.post(
            "/api/v1/readme-analyses",
            json={"asset_version_id": v1["id"]},
            headers={**_auth(), "Idempotency-Key": "it005-a"},
        )
        r2 = c.post(
            "/api/v1/readme-analyses",
            json={"asset_version_id": v2["id"]},
            headers={**_auth(), "Idempotency-Key": "it005-b"},
        )
        assert r1.status_code == 202 and r2.status_code == 202
        a1, a2 = r1.json()["analysis_id"], r2.json()["analysis_id"]
        assert a1 != a2

        _dispatch(store, settings)

        row1 = store.get_readme_analysis(a1)
        row2 = store.get_readme_analysis(a2)
        assert row1 is not None and row2 is not None
        assert row1["source_hash"] == "hash-A"
        assert row2["source_hash"] == "hash-B"
        assert row1["id"] != row2["id"]


def test_it005_cross_org_and_missing_version_404(env) -> None:
    """다른 조직 버전·미존재 버전 → 404(존재 은닉)."""
    store, settings, app, org = env
    other = store.create_organization("OrgOther")
    v_other = _make_version(store, settings, other, readme=README_EN, content_hash="h-x")
    with TestClient(app) as c:
        # api_key principal은 첫 번째 active 조직(OrgIT)에 귀속.
        r = c.post(
            "/api/v1/readme-analyses",
            json={"asset_version_id": v_other["id"]},
            headers={**_auth(), "Idempotency-Key": "it005-x"},
        )
        assert r.status_code == 404
        r = c.post(
            "/api/v1/readme-analyses",
            json={"asset_version_id": "missing"},
            headers={**_auth(), "Idempotency-Key": "it005-y"},
        )
        assert r.status_code == 404
        g = c.get("/api/v1/readme-analyses/nonexistent", headers=_auth())
        assert g.status_code == 404
