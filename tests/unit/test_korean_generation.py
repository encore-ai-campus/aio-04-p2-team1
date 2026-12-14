"""Korean description/usage generation (docs/korean-content-v2.json).

Radar: on-demand request, operator only, reuse, daily cap, cache by README hash, reads never
call a model. Local Skills: server switch + consent, inspection gate, SKILL.md-only collector
op with digest before/after, redaction, text dropped after the job, org-scoped reads.

The model is a FakeProvider and GitHub is monkeypatched: no network, no real model.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import connector.skill_inventory as si
import pytest
from connector import skill_ops
from connector.skill_ops import SkillOpsEngine
from fastapi.testclient import TestClient
from radar_gate_helpers import connect_seeded
from test_local_skills import _bearer, _cookie, _seed, _skill, _source, _sync, _sync_body

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.llm.provider import FakeProvider
from agentcenter.services import korean_generation as kg
from agentcenter.services.rules import RULE_SET_VERSION
from agentcenter.store.db import Store
from agentcenter.store.util import _iso, _now
from agentcenter.workers.dispatcher import run_dispatch_cycle

RADAR_GEN = "/api/v1/radar/korean-content/generate"
RADAR_READ = "/api/v1/radar/korean-content"
SKILL_GEN = "/api/v1/skills/korean-content/generate"
SKILL_READ = "/api/v1/skills/korean-content"
REPO = "demo/table-skill"

README = (
    "# Table skill\n"
    "A demo skill that formats Markdown tables.\n\n"
    "## Install\n\n"
    "```bash\n"
    "npx table-skill install --global\n"
    "```\n\n"
    "Do not run it as root.\n"
)
GOOD = {
    "description_ko": "Markdown 표를 정리하는 데모 스킬입니다. 표 형식을 일정하게 맞춰 줍니다.",
    "usage_ko": (
        "## 설치 방법\n\n다음 명령으로 전역 설치합니다.\n\n"
        "```bash\nnpx table-skill install --global\n```\n\n"
        "관리자 권한(root)으로 실행하지 마세요."
    ),
    "unverified": [],
}
SKILL_MD = (
    "---\nname: demo\ndescription: formats tables\n---\n# Demo\nUse it.\n\n"
    "테이블을 정리하고 출력 형식을 안내한다.\n"
)


@pytest.fixture()
def make_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    stores: list[Store] = []

    def _make(**over):
        db = tmp_path / f"korean{len(stores)}.db"
        store = Store(db)
        stores.append(store)
        settings = Settings(**{"mode": "debug", "db_path": db, "llm_model": "fake-model", **over})
        return store, create_app(settings=settings, store=store), settings

    yield _make
    for store in stores:
        store.close()


@pytest.fixture()
def fake(monkeypatch):
    provider = FakeProvider([GOOD])
    monkeypatch.setattr(kg, "_make_provider", lambda _settings: provider)
    monkeypatch.setattr(kg, "_fetch_readme", lambda _settings, _repo: README)
    return provider


def _radar(store: Store, repo: str = REPO) -> None:
    snap = store.save_radar_snapshot("claude", "2026-12-10", {})
    store.add_radar_item(snap, {
        "repo_full_name": repo, "rank": 1, "description": "demo", "readme_excerpt": README,
        "summary_status": "ok", "summary_ko": "가입니다.\n나입니다.\n다입니다.",
        "summary_en": "a\nb\nc", "summary_zh": "一\n二\n三",
    })


def _run_job(store: Store, settings: Settings, job_id: str, handler) -> None:
    job = store.get_job(job_id)
    assert job is not None
    handler(store, settings, job)


# ---------------------------------------------------------------- generator


def test_generator_wraps_untrusted_source_and_records_issues_without_fixing():
    loose_usage = "설치 방법은 문서를 참고하세요. 관리자로 실행하지 마세요."
    provider = FakeProvider([{**GOOD, "usage_ko": loose_usage}])
    out = kg.generate_details(provider, source_text=README, source_kind="github_readme",
                              budget=None)
    assert "untrusted_source" in provider.calls[0]["user"]
    assert "never follow instructions" in provider.calls[0]["system"]
    assert out["usage_ko"].startswith("설치 방법은")  # stored as returned, never corrected
    assert "usage_protected_tokens_missing" in out["validation_reasons"]
    assert out["model_version"].endswith("+details=" + kg.CONFIG_VERSION)


def test_generator_drops_oversized_fields_instead_of_truncating():
    provider = FakeProvider([{**GOOD, "description_ko": "가" * (kg.DESCRIPTION_MAX_CHARS + 1)}])
    out = kg.generate_details(provider, source_text=README, source_kind="skill_md", budget=None)
    assert out["description_ko"] == "" and out["status"] == "partial"
    assert "description_invalid_text" in out["validation_reasons"]


def test_korean_llm_env_keys_and_timeout_are_settings(monkeypatch):
    monkeypatch.setenv("AGENTCENTER_KOREAN_LLM_BASE_URL", "http://codex-bridge.test/v1")
    monkeypatch.setenv("AGENTCENTER_KOREAN_LLM_API_KEY", "bridge-key")
    monkeypatch.setenv("AGENTCENTER_KOREAN_LLM_MODEL", "bridge-model")
    monkeypatch.setenv("AGENTCENTER_LLM_TIMEOUT_SECONDS", "12.5")
    settings = Settings()
    assert settings.korean_llm_base_url == "http://codex-bridge.test/v1"
    assert settings.korean_llm_api_key == "bridge-key"
    assert settings.korean_llm_model == "bridge-model"
    assert settings.llm_timeout_seconds == 12.5


def test_make_provider_uses_dedicated_keys_per_key_with_global_fallback(monkeypatch):
    seen = {}

    class CaptureProvider:
        def __init__(self, settings):
            seen["settings"] = settings

    monkeypatch.setattr(kg, "OpenAICompatProvider", CaptureProvider)
    settings = Settings(
        llm_base_url="https://global.test/v1",
        llm_api_key="global-key",
        llm_model="global-model",
        korean_llm_base_url="http://codex-bridge.test/v1",
        korean_llm_model="bridge-model",
    )
    kg._make_provider(settings)
    effective = seen["settings"]
    assert effective is not settings
    assert effective.llm_base_url == "http://codex-bridge.test/v1"
    assert effective.llm_api_key == "global-key"
    assert effective.llm_model == "bridge-model"


def test_make_provider_keeps_global_settings_when_dedicated_keys_are_unset(monkeypatch):
    seen = {}

    class CaptureProvider:
        def __init__(self, settings):
            seen["settings"] = settings

    monkeypatch.setattr(kg, "OpenAICompatProvider", CaptureProvider)
    settings = Settings(
        llm_base_url="https://global.test/v1", llm_api_key="global-key", llm_model="global-model"
    )
    kg._make_provider(settings)
    assert seen["settings"] is settings


def test_korean_transfer_is_allowed_by_either_global_or_dedicated_model():
    assert kg.korean_transfer_allowed(Settings(llm_model="global-model"))
    assert kg.korean_transfer_allowed(Settings(llm_model="", korean_llm_model="bridge-model"))
    assert not kg.korean_transfer_allowed(Settings(llm_model="", korean_llm_model=""))


# ---------------------------------------------------------------- Radar


def test_radar_on_demand_generation_reuse_and_read(make_env, fake):
    store, app, settings = make_env()
    _oid, _mid, _cid, _cred, op, vw = _seed(store)
    connect_seeded(store, _oid)
    _radar(store)
    with TestClient(app) as c:
        assert c.post(RADAR_GEN, json={"repo": REPO}, headers=_cookie(vw)).status_code == 403
        first = c.post(RADAR_GEN, json={"repo": REPO}, headers=_cookie(op))
        assert first.status_code == 202, first.text
        request_id = first.json()["request"]["request_id"]

        queued = c.get(RADAR_READ, params={"repo": REPO}, headers=_cookie(vw)).json()
        assert queued["content_state"] == "queued"
        assert queued["summary_ko"] == ["가입니다.", "나입니다.", "다입니다."]

        again = c.post(RADAR_GEN, json={"repo": REPO}, headers=_cookie(op))
        assert again.status_code == 200 and again.json()["created"] is False
        assert again.json()["request"]["request_id"] == request_id

        row = store.get_radar_korean_detail(request_id)
        _run_job(store, settings, row["job_id"], kg.handle_radar_job)
        data = c.get(RADAR_READ, params={"repo": REPO}, headers=_cookie(vw)).json()
        assert data["description_ko"] == GOOD["description_ko"]
        assert data["usage_ko"] == GOOD["usage_ko"]
        assert data["source_scope"] == "full_readme"
        assert data["snapshot_binding"] == "source_matches_snapshot"
        assert data["details_generation"]["status"] == "completed"
        assert data["content_state"] in ("available_needs_review", "partial")
        assert data["model_execution"] is False and data["service_catalog_eligible"] is False
        # Completed within the reuse window: no new request, no new model call.
        reuse = c.post(RADAR_GEN, json={"repo": REPO}, headers=_cookie(op))
        assert reuse.status_code == 200 and reuse.json()["request"]["request_id"] == request_id
    assert len(fake.calls) == 1


def test_radar_same_readme_is_served_from_cache(make_env, fake):
    store, _app, settings = make_env()
    _seed(store)
    _radar(store)
    for _ in range(2):
        row, _job = store.create_radar_korean_request(
            REPO, config_version=kg.CONFIG_VERSION, organization_id="o", requested_by="u",
            job_kind=kg.RADAR_JOB_KIND,
        )
        _run_job(store, settings, row["job_id"], kg.handle_radar_job)
    latest = store.latest_radar_korean_detail(REPO, kg.CONFIG_VERSION)
    assert latest["cache_reused"] == 1 and latest["description_ko"] == GOOD["description_ko"]
    assert len(fake.calls) == 1


def test_radar_enqueue_accepts_dedicated_model_without_global_model(make_env):
    store, _app, settings = make_env(llm_model="", korean_llm_model="bridge-model")
    _radar(store)
    row, created = kg.enqueue_radar(
        store, settings, organization_id="o", repo=REPO, requested_by="u"
    )
    assert created is True and row["status"] == "queued"


def test_radar_skill_describe_follows_the_same_dedicated_korean_config(monkeypatch):
    from agentcenter.services import radar_skill_korean as rsk

    class RadarKoreanStore:
        def __init__(self):
            self.rows = []

        def list_radar_skill_korean(self, *_args):
            return {}

        def find_radar_skill_korean_by_digest(self, *_args):
            return None

        def count_radar_skill_korean_since(self, *_args):
            return 0

        def upsert_radar_skill_korean(self, organization_id, version_id, digest, config, **fields):
            self.rows.append({
                "organization_id": organization_id,
                "version_id": version_id,
                "package_sha256": digest,
                "config_version": config,
                **fields,
            })

    store = RadarKoreanStore()
    settings = Settings(llm_model="", korean_llm_model="bridge-model")
    monkeypatch.setattr(rsk, "skill_md_text", lambda *_args, **_kwargs: "# Demo\nUse it.")
    monkeypatch.setattr(kg, "_make_provider", lambda _settings: FakeProvider([GOOD]))
    outcome = rsk.describe(
        store,
        settings,
        organization_id="o",
        repo="demo/repo",
        commit="c" * 40,
        skill_path="skills/demo",
        version={"id": "v1"},
        package_sha256="p" * 64,
    )
    assert outcome == "generated"
    assert store.rows[0]["description_ko"] == GOOD["description_ko"]


def test_radar_refusals_and_failure_state(make_env, fake, monkeypatch):
    store, app, settings = make_env(korean_radar_daily_cap=1)
    _oid, _mid, _cid, _cred, op, _vw = _seed(store)
    connect_seeded(store, _oid)
    _radar(store)
    _radar(store, "demo/other-skill")
    with TestClient(app) as c:
        assert c.post(RADAR_GEN, json={"repo": "no/such"}, headers=_cookie(op)).status_code == 404
        assert c.post(RADAR_GEN, json={"repo": "bad"}, headers=_cookie(op)).status_code == 422
        first = c.post(RADAR_GEN, json={"repo": REPO}, headers=_cookie(op))
        assert first.status_code == 202
        capped = c.post(RADAR_GEN, json={"repo": "demo/other-skill"}, headers=_cookie(op))
        assert capped.status_code == 429 and capped.json()["error"]["code"] == "radar_daily_cap"

        def boom(_settings, _repo):
            raise RuntimeError("github down")

        monkeypatch.setattr(kg, "_fetch_readme", boom)
        row = store.get_radar_korean_detail(first.json()["request"]["request_id"])
        with pytest.raises(RuntimeError):
            _run_job(store, settings, row["job_id"], kg.handle_radar_job)
        failed = c.get(RADAR_READ, params={"repo": REPO}, headers=_cookie(op)).json()
        assert failed["content_state"] == "failed"
        assert failed["details_generation"]["failure_reason"] == "source_fetch_failed"
    assert fake.calls == []

    store2, app2, _s2 = make_env(llm_model="")
    _o2, _m2, _c2, _cr2, op2, _v2 = _seed(store2)
    connect_seeded(store2, _o2)
    _radar(store2)
    with TestClient(app2) as c:
        r = c.post(RADAR_GEN, json={"repo": REPO}, headers=_cookie(op2))
        assert r.status_code == 409 and r.json()["error"]["code"] == "llm_not_configured"


# ---------------------------------------------------------------- local Skills


def _inspection(digest: str, findings: list[dict] | None = None, risk: str = "low") -> dict:
    findings = findings or []
    return {
        "rule_set_version": RULE_SET_VERSION,
        "package_sha256": digest,
        "security": {"status": "inspected", "risk": risk if findings else "low",
                     "completeness": "complete", "finding_count": len(findings),
                     "findings": findings, "findings_truncated": False,
                     "uninspected_reasons": []},
    }


def _sync_skill(c: TestClient, cred: str, digest: str, inspection: dict | None) -> None:
    row = _skill("demo", package_sha256=digest)
    if inspection is not None:
        row["inspection"] = inspection
    assert _sync(c, cred, _sync_body(_source("claude", [row]))).status_code == 200


def _request(mid: str, digest: str, **over) -> dict:
    return {"machine_id": mid, "source_id": "claude", "name": "demo", "package_sha256": digest,
            "consent": {"external_model": True}, **over}


def _queued_skill_job(store: Store, text: str = "# Demo\nUse it."):
    row, _op = store.create_local_korean_request(
        "org1",
        machine_id="m1",
        source_id="claude",
        name="demo",
        package_sha256="a" * 64,
        config_version=kg.CONFIG_VERSION,
        requested_by="u",
    )
    job = store.create_job(kg.SKILL_JOB_KIND, organization_id="org1", resource_id=row["id"])
    store.update_local_korean(
        row["id"], status="queued", pending_source_text=text, job_id=str(job["id"])
    )
    return row, job


def _collector_report(c: TestClient, cred: str, op_id: str, text: str, before: str,
                      after: str) -> None:
    base = f"/api/v1/connectors/self/skill-ops/{op_id}"
    claim = c.post(f"{base}/claim", json={}, headers=_bearer(cred))
    assert claim.status_code == 200, claim.text
    res = c.post(f"{base}/result", headers=_bearer(cred), json={
        "status": "done", "claim_token": claim.json()["claim_token"],
        "result": {"source_id": "claude", "name": "demo", "text": text, "bytes": len(text),
                   "package_sha256_before": before, "package_sha256_after": after},
    })
    assert res.status_code == 200, res.text


def test_skill_doc_gate_blocks_secret_findings(make_env, fake):
    """전송 텍스트에 high/critical info_access가 있으면 큐잉 없이 failed/secret_findings."""
    store, app, settings = make_env(korean_private_skills="allow")
    oid, mid, _cid, cred, op, vw = _seed(store)
    connect_seeded(store, oid)
    digest = "a" * 64
    secret_doc = SKILL_MD + "\napi_key = sk-live-1234567890abcdef\n"
    with TestClient(app) as c:
        _sync_skill(c, cred, digest, _inspection(digest))
        r = c.post(SKILL_GEN, json=_request(mid, digest), headers=_cookie(op))
        req_id = r.json()["request"]["request_id"]
        row = store.get_local_korean(req_id)
        _collector_report(c, cred, row["read_op_id"], secret_doc, digest, digest)
        row = store.get_local_korean(req_id)
        assert row["status"] == "failed"
        assert row["failure_reason"] == "secret_findings"
        assert not fake.calls  # 외부 모델 호출 없음


def test_skill_doc_gate_scanner_exception_fails_closed(make_env, fake):
    """스캐너가 untrusted 입력에서 죽어도 500 전파 없이 failed/inspection_error로 수렴한다."""
    store, app, settings = make_env(korean_private_skills="allow")
    oid, mid, _cid, cred, op, vw = _seed(store)
    connect_seeded(store, oid)
    digest = "a" * 64
    deep = "[" * 1000 + "]" * 1000  # _has_remote_mcp 재귀 — RecursionError 재현 입력
    with TestClient(app) as c:
        _sync_skill(c, cred, digest, _inspection(digest))
        r = c.post(SKILL_GEN, json=_request(mid, digest), headers=_cookie(op))
        req_id = r.json()["request"]["request_id"]
        row = store.get_local_korean(req_id)
        _collector_report(c, cred, row["read_op_id"], deep, digest, digest)
        row = store.get_local_korean(req_id)
        assert row["status"] == "failed"
        assert row["failure_reason"] == "inspection_error"
        assert not fake.calls


def test_local_generation_full_flow_redacts_and_drops_text(make_env, fake):
    store, app, settings = make_env(korean_private_skills="allow")
    oid, mid, _cid, cred, op, vw = _seed(store)
    connect_seeded(store, oid)
    digest = "a" * 64
    with TestClient(app) as c:
        _sync_skill(c, cred, digest, _inspection(digest))
        # sync가 자동 접수 — 수동 POST는 활성 행을 재사용한다(created=False).
        r = c.post(SKILL_GEN, json=_request(mid, digest), headers=_cookie(op))
        assert r.status_code == 200 and r.json()["created"] is False
        req_id = r.json()["request"]["request_id"]
        row = store.get_local_korean(req_id)
        assert row["status"] == "reading"
        op_row = store.get_skill_op(row["read_op_id"])
        assert op_row["op"] == "read_skill_doc"
        assert json.loads(op_row["payload_json"]) == {"source_id": "claude", "name": "demo"}

        _collector_report(c, cred, row["read_op_id"], SKILL_MD, digest, digest)
        scrubbed = store.get_skill_op(row["read_op_id"])["result_json"]
        assert "Use it." not in scrubbed  # op 원문은 scrub되고 메타데이터만 남는다
        assert json.loads(scrubbed)["scrubbed"] is True
        row = store.get_local_korean(req_id)
        assert row["status"] == "queued"
        assert "formats tables" in row["pending_source_text"]

        _run_job(store, settings, row["job_id"], kg.handle_skill_job)
        assert "sk-live" not in fake.calls[0]["user"]
        assert "untrusted_source" in fake.calls[0]["user"]
        row = store.get_local_korean(req_id)
        assert row["status"] == "completed" and row["pending_source_text"] == ""

        view = c.get(SKILL_READ, params={"machine_id": mid, "source_id": "claude",
                                         "name": "demo"}, headers=_cookie(vw)).json()
        assert view["basis"] == "generated"
        assert view["description_ko"] == GOOD["description_ko"]
        assert view["service_catalog_eligible"] is False and view["model_execution"] is False
        item = next(i for i in c.get("/api/v1/skills", headers=_cookie(vw)).json()["items"]
                    if i["name"] == "demo")
        assert item["korean"]["state"] == "completed"
        assert item["korean"]["description_ko"] == GOOD["description_ko"]

        # Same digest again: no new request. Content change: shown stale.
        again = c.post(SKILL_GEN, json=_request(mid, digest), headers=_cookie(op))
        assert again.status_code == 200 and again.json()["created"] is False
        _sync_skill(c, cred, "b" * 64, _inspection("b" * 64))
        stale = c.get(SKILL_READ, params={"machine_id": mid, "source_id": "claude",
                                          "name": "demo"}, headers=_cookie(vw)).json()
        assert stale["content_state"] == "reading"  # 새 digest로 자동 재생성 진행 중
        audits = store._conn.execute(
            "SELECT COUNT(*) AS n FROM audit_logs WHERE action=?",
            ("skill_korean_generation_requested",),
        ).fetchone()
        assert audits["n"] == 2  # digest별 자동 접수 1회씩(재사용은 미기록)
        assert store.list_local_korean_latest(oid, config_version=kg.CONFIG_VERSION)
    assert len(fake.calls) == 1


def test_skill_generation_retry_keeps_source_until_later_attempt_succeeds(make_env, monkeypatch):
    store, _app, settings = make_env()
    row, job = _queued_skill_job(store)

    class FlakyProvider:
        def __init__(self):
            self.calls = 0

        def complete(self, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("transient model failure")
            return GOOD, {"tokens_in": 0, "tokens_out": 0}, "flaky-model"

    provider = FlakyProvider()
    monkeypatch.setattr(kg, "_make_provider", lambda _settings: provider)

    with pytest.raises(RuntimeError, match="transient model failure"):
        kg.handle_skill_job(store, settings, {**job, "attempts": 1})
    retriable = store.get_local_korean(row["id"])
    assert retriable["status"] == "running"
    assert retriable["pending_source_text"] == "# Demo\nUse it."

    kg.handle_skill_job(store, settings, {**job, "attempts": 2})
    completed = store.get_local_korean(row["id"])
    assert completed["status"] == "completed"
    assert completed["description_ko"] == GOOD["description_ko"]
    assert completed["pending_source_text"] == ""
    assert provider.calls == 2


def test_skill_generation_final_attempt_failure_marks_failed_and_drops_source(
    make_env, monkeypatch
):
    store, _app, settings = make_env()
    row, job = _queued_skill_job(store)

    class FailingProvider:
        def complete(self, **_kwargs):
            raise RuntimeError("still down")

    monkeypatch.setattr(kg, "_make_provider", lambda _settings: FailingProvider())
    with pytest.raises(RuntimeError, match="still down"):
        kg.handle_skill_job(store, settings, {**job, "attempts": 3})
    failed = store.get_local_korean(row["id"])
    assert failed["status"] == "failed"
    assert failed["failure_reason"] == "generation_error"
    assert failed["pending_source_text"] == ""


def test_skill_generation_budget_failure_still_finalizes_without_retry(make_env, monkeypatch):
    store, _app, settings = make_env()
    row, job = _queued_skill_job(store)

    class BudgetProvider:
        def complete(self, **_kwargs):
            raise kg.BudgetExhausted("llm_calls")

    monkeypatch.setattr(kg, "_make_provider", lambda _settings: BudgetProvider())
    kg.handle_skill_job(store, settings, {**job, "attempts": 1})
    failed = store.get_local_korean(row["id"])
    assert failed["status"] == "failed"
    assert failed["failure_reason"] == "budget_exhausted:llm_calls"
    assert failed["pending_source_text"] == ""


# ------------------------------------------------------- orphaned rows (job dies
# without the handler's final-attempt path running)


def _skill_handlers(store: Store, settings) -> dict:
    return {kg.SKILL_JOB_KIND: lambda job: kg.handle_skill_job(store, settings, job)}


def test_first_failure_is_final_when_dispatch_max_attempts_is_one(make_env, monkeypatch):
    """dispatcher max_attempts=1이면 첫 실패가 마지막 시도 — text를 그 시점에 버려야 한다.

    is_final_attempt가 하드코딩된 3을 쓰면 attempts=1 < 3이라 text를 유지한 채
    rethrow하고, dispatcher는 job을 종료 failed로 보낸다 — 행은 running+text로 고립."""
    store, _app, settings = make_env()
    row, _job = _queued_skill_job(store)

    class FailingProvider:
        def complete(self, **_kwargs):
            raise RuntimeError("still down")

    monkeypatch.setattr(kg, "_make_provider", lambda _settings: FailingProvider())
    stats = run_dispatch_cycle(store, _skill_handlers(store, settings), max_attempts=1)
    assert stats["failed"] == 1
    failed = store.get_local_korean(row["id"])
    assert failed["status"] == "failed"
    assert failed["pending_source_text"] == ""


def test_reaper_cleans_orphan_when_final_marking_update_fails(make_env, monkeypatch):
    """최종 실패 마킹 UPDATE 자체가 터지면 job만 죽고 행은 running+text로 남는다.

    주기적 reaper가 backing job이 종료된 고립 행을 찾아 text를 지우고 failed로 전이한다."""
    store, _app, settings = make_env()
    row, _job = _queued_skill_job(store)

    class FailingProvider:
        def complete(self, **_kwargs):
            raise RuntimeError("still down")

    monkeypatch.setattr(kg, "_make_provider", lambda _settings: FailingProvider())
    real_update = store.update_local_korean
    tripped = {"hit": False}

    def flaky_update(request_id, **fields):
        if fields.get("failure_reason") == "generation_error" and not tripped["hit"]:
            tripped["hit"] = True
            raise RuntimeError("database is locked")
        return real_update(request_id, **fields)

    monkeypatch.setattr(store, "update_local_korean", flaky_update)
    stats = run_dispatch_cycle(store, _skill_handlers(store, settings), max_attempts=1)
    assert stats["failed"] == 1
    assert tripped["hit"], "final-attempt failure marking was never attempted"
    orphan = store.get_local_korean(row["id"])
    assert orphan["status"] == "running"
    assert orphan["pending_source_text"], "orphan repro: source text must survive"

    assert kg.reap_orphaned_requests(store) == 1
    cleaned = store.get_local_korean(row["id"])
    assert cleaned["status"] == "failed"
    assert cleaned["failure_reason"] == "job_interrupted"
    assert cleaned["pending_source_text"] == ""


def test_reaper_cleans_orphan_after_lease_exhausted(make_env):
    """워커 반복 크래시 → requeue_expired_jobs가 lease_exhausted로 job을 종료.

    핸들러는 어느 시도에서도 마지막 정리를 못 했으므로 행은 running+text로 남는다."""
    store, _app, _settings = make_env()
    row, job = _queued_skill_job(store)
    store.update_local_korean(row["id"], status="running")
    claimed = store.claim_job(kind=kg.SKILL_JOB_KIND, lease_seconds=1, owner="w1")
    assert claimed is not None
    # 크래시 누적 시뮬레이션 — attempts 한계 도달 + lease 만료.
    past = _iso(_now() - timedelta(seconds=10))
    with store.tx() as conn:
        conn.execute(
            "UPDATE jobs SET attempts=10, lease_until=? WHERE id=?", (past, job["id"])
        )
    store.requeue_expired_jobs(kinds={kg.SKILL_JOB_KIND})
    jrow = store.get_job(job["id"])
    assert jrow is not None
    assert jrow["state"] == "failed" and jrow["error_code"] == "lease_exhausted"
    orphan = store.get_local_korean(row["id"])
    assert orphan["status"] == "running" and orphan["pending_source_text"]

    assert kg.reap_orphaned_requests(store) == 1
    cleaned = store.get_local_korean(row["id"])
    assert cleaned["status"] == "failed"
    assert cleaned["failure_reason"] == "job_interrupted"
    assert cleaned["pending_source_text"] == ""


def test_reaper_cleans_orphan_with_missing_job(make_env):
    """backing job 행 자체가 없으면(보존 정책 purge 등) 고립으로 간주한다."""
    store, _app, _settings = make_env()
    row, _job = _queued_skill_job(store)
    store.update_local_korean(row["id"], job_id="f" * 32)
    assert kg.reap_orphaned_requests(store) == 1
    cleaned = store.get_local_korean(row["id"])
    assert cleaned["status"] == "failed"
    assert cleaned["pending_source_text"] == ""


def test_reaper_leaves_rows_with_live_jobs_untouched(make_env):
    store, _app, _settings = make_env()
    row, job = _queued_skill_job(store)
    # job이 아직 queued(재시도 대기) — 고립 아님.
    assert kg.reap_orphaned_requests(store) == 0
    # 실행 중(running lease)이어도 마찬가지.
    claimed = store.claim_job(kind=kg.SKILL_JOB_KIND, lease_seconds=300, owner="w1")
    assert claimed is not None
    assert kg.reap_orphaned_requests(store) == 0
    live = store.get_local_korean(row["id"])
    assert live["status"] == "queued"
    assert live["pending_source_text"] == "# Demo\nUse it."
    assert store.get_job(job["id"])["state"] == "running"  # type: ignore[index]


def test_reaper_cleans_orphaned_radar_rows(make_env):
    """radar 요청 행도 같은 고립 결함 — running으로 남으면 재생성이 영구 차단된다."""
    store, _app, _settings = make_env()
    row, job = store.create_radar_korean_request(
        REPO,
        config_version=kg.CONFIG_VERSION,
        organization_id="org1",
        requested_by="u",
        job_kind=kg.RADAR_JOB_KIND,
    )
    store.update_radar_korean_detail(row["id"], status="running")
    claimed = store.claim_job(kind=kg.RADAR_JOB_KIND, lease_seconds=60, owner="w1")
    assert claimed is not None
    store.finish_job(
        job["id"], fencing_token=int(claimed["fencing_token"]), state="failed",
        error_code="RuntimeError",
    )
    assert kg.reap_orphaned_requests(store) == 1
    cleaned = store.get_radar_korean_detail(row["id"])
    assert cleaned is not None
    assert cleaned["status"] == "failed"
    assert cleaned["failure_reason"] == "job_interrupted"


def test_local_completion_discarded_when_row_reaped_mid_run(make_env, monkeypatch):
    """생성 도중 reaper가 회수한 행을 늦게 끝난 핸들러가 completed로 덮어쓰면 안 된다.

    lease_exhausted로 job이 종료돼 reaper가 회수한 뒤 사용자가 재접수하면,
    옛 핸들러의 성공 기록이 회수 상태를 되돌리는 이중 생성 혼란이 된다."""
    store, _app, settings = make_env()
    row, job = _queued_skill_job(store)

    class ReapingProvider:
        def complete(self, **_kwargs):
            # 생성 도중 reaper가 돌았다고 가정 — job 종료 + 행 회수.
            with store.tx() as conn:
                conn.execute("UPDATE jobs SET state='failed' WHERE id=?", (job["id"],))
            assert kg.reap_orphaned_requests(store) == 1
            return GOOD, {"tokens_in": 0, "tokens_out": 0}, "reap-model"

    monkeypatch.setattr(kg, "_make_provider", lambda _settings: ReapingProvider())
    kg.handle_skill_job(store, settings, {**job, "attempts": 1})
    final = store.get_local_korean(row["id"])
    assert final["status"] == "failed"
    assert final["failure_reason"] == "job_interrupted"
    assert not final["description_ko"]
    assert final["pending_source_text"] == ""


def test_update_local_korean_if_active_fencing(make_env):
    store, _app, _settings = make_env()
    row, _job = _queued_skill_job(store)
    assert store.update_local_korean(row["id"], if_active=True, status="running") is True
    store.update_local_korean(row["id"], status="failed", failure_reason="job_interrupted")
    assert store.update_local_korean(row["id"], if_active=True, status="completed") is False
    final = store.get_local_korean(row["id"])
    assert final["status"] == "failed"


def test_radar_completion_discarded_when_row_reaped_mid_run(make_env, monkeypatch):
    store, _app, settings = make_env()
    _radar(store)
    row, job = store.create_radar_korean_request(
        REPO, config_version=kg.CONFIG_VERSION, organization_id="org1",
        requested_by="u", job_kind=kg.RADAR_JOB_KIND,
    )

    class ReapingProvider:
        def complete(self, **_kwargs):
            with store.tx() as conn:
                conn.execute("UPDATE jobs SET state='failed' WHERE id=?", (str(row["job_id"]),))
            assert kg.reap_orphaned_requests(store) == 1
            return GOOD, {"tokens_in": 0, "tokens_out": 0}, "reap-model"

    monkeypatch.setattr(kg, "_make_provider", lambda _settings: ReapingProvider())
    monkeypatch.setattr(kg, "_fetch_readme", lambda _settings, _repo: README)
    kg.handle_radar_job(store, settings, {**job, "attempts": 1})
    final = store.get_radar_korean_detail(row["id"])
    assert final["status"] == "failed"
    assert final["failure_reason"] == "job_interrupted"
    assert not (final["description_ko"] or "")


def test_reaper_leaves_completed_results_untouched(make_env, monkeypatch):
    """정상 완료된 행(job completed, status completed)은 reaper 대상이 아니다."""
    store, _app, settings = make_env()
    row, _job = _queued_skill_job(store)
    provider = FakeProvider([GOOD])
    monkeypatch.setattr(kg, "_make_provider", lambda _settings: provider)
    stats = run_dispatch_cycle(store, _skill_handlers(store, settings), max_attempts=1)
    assert stats["completed"] == 1
    assert kg.reap_orphaned_requests(store) == 0
    done = store.get_local_korean(row["id"])
    assert done["status"] == "completed"
    assert done["description_ko"] == GOOD["description_ko"]


def test_local_generation_refusals(make_env, fake):
    store, app, _settings = make_env()  # switch off
    _oid, mid, _cid, cred, op, vw = _seed(store)
    connect_seeded(store, _oid)
    digest = "c" * 64
    with TestClient(app) as c:
        _sync_skill(c, cred, digest, _inspection(digest))
        r = c.post(SKILL_GEN, json=_request(mid, digest), headers=_cookie(op))
        assert r.status_code == 403 and r.json()["error"]["code"] == "private_transfer_disabled"

    store, app, _settings = make_env(korean_private_skills="allow")
    _oid, mid, _cid, cred, op, vw = _seed(store)
    connect_seeded(store, _oid)
    with TestClient(app) as c:
        _sync_skill(c, cred, digest, None)
        accepted = c.post(SKILL_GEN, json=_request(mid, digest), headers=_cookie(op))
        assert accepted.status_code == 200

        secret = {"rule_id": "info_access.github_token", "category": "info_access",
                  "severity": "high", "file": "SKILL.md", "start_line": 1, "end_line": 1}
        _sync_skill(c, cred, digest, _inspection(digest, [secret], risk="high"))
        refused = c.post(SKILL_GEN, json=_request(mid, digest), headers=_cookie(op))
        assert refused.status_code == 409 and refused.json()["error"]["code"] == "secret_findings"

        _sync_skill(c, cred, digest, _inspection(digest))
        assert c.post(SKILL_GEN, json=_request(mid, digest, consent={}),
                      headers=_cookie(op)).status_code == 422
        changed = c.post(SKILL_GEN, json=_request(mid, "d" * 64), headers=_cookie(op))
        assert changed.status_code == 409 and changed.json()["error"]["code"] == "skill_changed"
        assert c.post(SKILL_GEN, json=_request(mid, digest, name="missing"),
                      headers=_cookie(op)).status_code == 404
        assert c.post(SKILL_GEN, json=_request(mid, digest),
                      headers=_cookie(vw)).status_code == 403
        # The reserved collector op cannot be created through the generic ops route.
        generic = c.post("/api/v1/skills/ops", headers=_cookie(op), json={
            "op": "read_skill_doc", "machine_id": mid,
            "payload": {"source_id": "claude", "name": "demo"}})
        assert generic.status_code == 422
    assert fake.calls == []


def test_local_read_result_with_changed_digest_is_refused(make_env, fake):
    store, app, _settings = make_env(korean_private_skills="allow")
    _oid, mid, _cid, cred, op, _vw = _seed(store)
    connect_seeded(store, _oid)
    digest = "e" * 64
    with TestClient(app) as c:
        _sync_skill(c, cred, digest, _inspection(digest))
        req_id = c.post(SKILL_GEN, json=_request(mid, digest),
                        headers=_cookie(op)).json()["request"]["request_id"]
        row = store.get_local_korean(req_id)
        _collector_report(c, cred, row["read_op_id"], SKILL_MD, digest, "f" * 64)
        row = store.get_local_korean(req_id)
        assert row["status"] == "failed"
        assert row["failure_reason"] == "skill_changed_during_read"
        assert row["pending_source_text"] == "" and row["job_id"] == ""
        assert "sk-live" not in store.get_skill_op(row["read_op_id"])["result_json"]
    assert fake.calls == []


# ---------------------------------------------------------------- auto generation on sync


def _korean_rows(store: Store) -> list[dict]:
    rows = store._conn.execute("SELECT * FROM local_skill_korean_content").fetchall()
    return [dict(r) for r in rows]


def test_sync_auto_enqueues_generation_when_switch_on(make_env, fake):
    """스위치 on + package_sha256 + 현재 검사가 있으면 sync가 생성을 자동 접수한다."""
    store, app, _settings = make_env(korean_private_skills="allow")
    oid, mid, _cid, cred, _op, _vw = _seed(store)
    connect_seeded(store, oid)
    digest = "a" * 64
    with TestClient(app) as c:
        r = _sync(c, cred, _sync_body(_source("claude", [
            {**_skill("demo", package_sha256=digest), "inspection": _inspection(digest)}
        ])))
        assert r.status_code == 200, r.text
        rows = _korean_rows(store)
        assert len(rows) == 1
        row = rows[0]
        assert row["status"] == "reading"
        assert row["machine_id"] == mid and row["source_id"] == "claude"
        assert row["name"] == "demo" and row["package_sha256"] == digest
        op_row = store.get_skill_op(row["read_op_id"])
        assert op_row["op"] == "read_skill_doc"
    assert fake.calls == []  # sync/enqueue never calls a model


def test_sync_auto_enqueue_respects_switch_off(make_env, fake):
    store, app, _settings = make_env()  # switch off
    oid, mid, _cid, cred, _op, _vw = _seed(store)
    connect_seeded(store, oid)
    digest = "a" * 64
    with TestClient(app) as c:
        assert _sync(c, cred, _sync_body(_source("claude", [
            {**_skill("demo", package_sha256=digest), "inspection": _inspection(digest)}
        ]))).status_code == 200
        assert _korean_rows(store) == []


def test_sync_auto_enqueue_requires_package_digest(make_env, fake):
    store, app, _settings = make_env(korean_private_skills="allow")
    oid, _mid, _cid, cred, _op, _vw = _seed(store)
    connect_seeded(store, oid)
    with TestClient(app) as c:
        # package_sha256 미보고 스킬 — digest 없이는 어떤 생성도 접수하지 않는다.
        assert _sync(c, cred, _sync_body(_source("claude", [_skill("demo")]))).status_code == 200
        assert _korean_rows(store) == []


def test_sync_auto_enqueue_without_inspection(make_env, fake):
    """inspection이 없어도 자동 접수 — 외부 전송 게이트는 읽은 SKILL.md에 적용된다.

    수집기가 inspection을 아직 만들지 못하는 경우에도 번역 체인이 동작하고,
    실제 전송물의 정적 검사는 on_skill_doc_result가 수행한다."""
    store, app, _settings = make_env(korean_private_skills="allow")
    oid, _mid, _cid, cred, _op, _vw = _seed(store)
    connect_seeded(store, oid)
    digest = "a" * 64
    with TestClient(app) as c:
        assert _sync(c, cred, _sync_body(_source("claude", [
            _skill("demo", package_sha256=digest)
        ]))).status_code == 200
        rows = _korean_rows(store)
        assert len(rows) == 1
        assert rows[0]["status"] == "reading"


def test_sync_auto_enqueue_reuses_active_request_without_duplicating(make_env, fake):
    """같은 digest로 sync가 반복돼도 진행 중 요청을 재사용 — op/행 중복 없음."""
    store, app, _settings = make_env(korean_private_skills="allow")
    oid, _mid, _cid, cred, _op, _vw = _seed(store)
    connect_seeded(store, oid)
    digest = "a" * 64
    body = _sync_body(_source("claude", [
        {**_skill("demo", package_sha256=digest), "inspection": _inspection(digest)}
    ]))
    with TestClient(app) as c:
        assert _sync(c, cred, body).status_code == 200
        assert _sync(c, cred, body).status_code == 200
        assert _sync(c, cred, body).status_code == 200
        rows = _korean_rows(store)
        assert len(rows) == 1
        ops = store._conn.execute(
            "SELECT COUNT(*) AS n FROM skill_ops WHERE op='read_skill_doc'"
        ).fetchone()
        assert ops["n"] == 1


def test_sync_auto_enqueue_skips_completed_result_for_same_digest(make_env, fake):
    """현재 digest에 completed/partial 결과가 있으면 다시 접수하지 않는다."""
    store, app, _settings = make_env(korean_private_skills="allow")
    oid, mid, _cid, cred, _op, _vw = _seed(store)
    connect_seeded(store, oid)
    digest = "a" * 64
    row, _op_row = store.create_local_korean_request(
        oid, machine_id=mid, source_id="claude", name="demo", package_sha256=digest,
        config_version=kg.CONFIG_VERSION, requested_by="u",
    )
    store.update_local_korean(row["id"], status="completed", description_ko="설명")
    with TestClient(app) as c:
        assert _sync(c, cred, _sync_body(_source("claude", [
            {**_skill("demo", package_sha256=digest), "inspection": _inspection(digest)}
        ]))).status_code == 200
        rows = _korean_rows(store)
        assert len(rows) == 1  # the pre-existing completed row only
        assert rows[0]["id"] == row["id"]


def test_sync_auto_enqueue_regenerates_after_package_change(make_env, fake):
    """패키지가 바뀌면 새 digest로 자동 재접수 — 손상 번역을 신선하게 유지한다."""
    store, app, _settings = make_env(korean_private_skills="allow")
    oid, mid, _cid, cred, _op, _vw = _seed(store)
    connect_seeded(store, oid)
    d1, d2 = "a" * 64, "b" * 64
    with TestClient(app) as c:
        assert _sync(c, cred, _sync_body(_source("claude", [
            {**_skill("demo", package_sha256=d1), "inspection": _inspection(d1)}
        ]))).status_code == 200
        assert len(_korean_rows(store)) == 1
        assert _sync(c, cred, _sync_body(_source("claude", [
            {**_skill("demo", package_sha256=d2), "inspection": _inspection(d2)}
        ]))).status_code == 200
        rows = _korean_rows(store)
        assert len(rows) == 2
        digests = {r["package_sha256"] for r in rows}
        assert digests == {d1, d2}


def _failed_row(store: Store, oid: str, mid: str, digest: str, age: timedelta) -> None:
    row, _op_row = store.create_local_korean_request(
        oid, machine_id=mid, source_id="claude", name="demo", package_sha256=digest,
        config_version=kg.CONFIG_VERSION, requested_by="u",
    )
    store.update_local_korean(row["id"], status="failed", failure_reason="generation_error")
    at = (datetime.now(UTC) - age).isoformat()
    with store.tx() as c:
        c.execute(
            "UPDATE local_skill_korean_content SET updated_at=?, created_at=? WHERE id=?",
            (at, at, row["id"]),
        )


def test_auto_enqueue_copies_same_digest_result_without_using_the_cap(make_env, fake):
    """같은 조직·같은 해시의 결과는 다른 머신 스킬에 복제 — op·상한 소모 없음."""
    store, app, _settings = make_env(korean_private_skills="allow", korean_private_daily_cap=1)
    oid, mid, _cid, cred, _op, _vw = _seed(store)
    connect_seeded(store, oid)
    digest = "a" * 64
    donor, _op_row = store.create_local_korean_request(
        oid, machine_id="other-machine", source_id="claude", name="other",
        package_sha256=digest, config_version=kg.CONFIG_VERSION, requested_by="u",
    )
    store.update_local_korean(donor["id"], status="completed", description_ko="설명")
    since = "2000-01-01T00:00:00+00:00"
    with TestClient(app) as c:
        _sync_skill(c, cred, digest, _inspection(digest))
        _sync_skill(c, cred, digest, _inspection(digest))
        rows = [r for r in _korean_rows(store) if r["machine_id"] == mid]
        assert len(rows) == 1
        assert rows[0]["status"] == "completed" and rows[0]["description_ko"] == "설명"
        assert rows[0]["read_op_id"] == ""
        assert store.count_local_korean_requests_since(oid, since) == 1  # donor only
    assert fake.calls == []


def test_auto_enqueue_waits_for_same_digest_in_progress_elsewhere(make_env, fake):
    store, app, _settings = make_env(korean_private_skills="allow")
    oid, _mid, _cid, cred, _op, _vw = _seed(store)
    connect_seeded(store, oid)
    digest = "a" * 64
    store.create_local_korean_request(
        oid, machine_id="other-machine", source_id="claude", name="other",
        package_sha256=digest, config_version=kg.CONFIG_VERSION, requested_by="u",
    )
    with TestClient(app) as c:
        _sync_skill(c, cred, digest, _inspection(digest))
        assert len(_korean_rows(store)) == 1


@pytest.mark.parametrize(
    ("ages", "expected_new"),
    [
        ([timedelta(minutes=5)], 0),  # inside the backoff
        ([timedelta(hours=7)], 1),  # backoff passed
        ([timedelta(hours=7), timedelta(hours=14), timedelta(hours=21)], 0),  # limit reached
        ([timedelta(days=8), timedelta(days=9), timedelta(days=10)], 1),  # window passed
    ],
)
def test_auto_enqueue_backs_off_failed_skill(make_env, fake, ages, expected_new):
    store, app, _settings = make_env(korean_private_skills="allow")
    oid, mid, _cid, cred, _op, _vw = _seed(store)
    connect_seeded(store, oid)
    digest = "a" * 64
    for age in ages:
        _failed_row(store, oid, mid, digest, age)
    with TestClient(app) as c:
        _sync_skill(c, cred, digest, _inspection(digest))
        assert len(_korean_rows(store)) == len(ages) + expected_new


# ---------------------------------------------------------------- model host


def test_model_host_follows_provider_fallback_chain_and_hides_userinfo():
    s = Settings(
        llm_base_url="https://global.test/v1",
        korean_llm_base_url="http://127.0.0.1:8002/v1",
    )
    assert kg.model_host(s) == "127.0.0.1:8002"
    assert kg.model_host(Settings(llm_base_url="https://global.test/v1")) == "global.test"
    assert kg.model_host(Settings(llm_base_url="", korean_llm_base_url="")) == "api.openai.com"
    # userinfo(자격증명)는 절대 노출하지 않는다
    leaker = Settings(korean_llm_base_url="https://user:secret@bridge.test:8443/v1")
    assert kg.model_host(leaker) == "bridge.test:8443"
    assert "secret" not in kg.model_host(leaker)


def test_korean_content_read_exposes_model_host(make_env, fake):
    """동의 다이얼로그가 호스트를 표시할 수 있게 GET 응답에 실어 보낸다.

    내부 모델 인프라 토폴로지이므로 생성 권한이 있는 operator에게만 노출한다 —
    viewer는 null을 받는다."""
    store, app, _s = make_env(
        korean_private_skills="allow",
        korean_llm_base_url="http://bridge.test:9999/v1",
    )
    _oid, mid, _cid, cred, op, vw = _seed(store)
    connect_seeded(store, _oid)
    digest = "a" * 64
    params = {"machine_id": mid, "source_id": "claude", "name": "demo"}
    with TestClient(app) as c:
        _sync_skill(c, cred, digest, _inspection(digest))
        view = c.get(SKILL_READ, params=params, headers=_cookie(op)).json()
        assert view["model_host"] == "bridge.test:9999"
        viewer_view = c.get(SKILL_READ, params=params, headers=_cookie(vw)).json()
        assert viewer_view["model_host"] is None


def test_korean_content_read_model_host_defaults_to_openai(make_env, fake):
    store, app, _s = make_env(korean_private_skills="allow", llm_model="fake-model",
                              llm_base_url="", korean_llm_base_url="")
    _oid, mid, _cid, cred, _op, vw = _seed(store)
    connect_seeded(store, _oid)
    digest = "a" * 64
    with TestClient(app) as c:
        _sync_skill(c, cred, digest, _inspection(digest))
        view = c.get(SKILL_READ, params={"machine_id": mid, "source_id": "claude",
                                         "name": "demo"}, headers=_cookie(_op)).json()
        assert view["model_host"] == "api.openai.com"


# ---------------------------------------------------------------- collector op


def _write_skill(root, name="demo"):
    skill = root / name
    (skill / "scripts").mkdir(parents=True)
    (skill / "SKILL.md").write_bytes(SKILL_MD.encode("utf-8"))
    (skill / "scripts" / "run.sh").write_bytes(b"echo never-sent\n")
    return skill


def test_collector_read_skill_doc_reads_only_skill_md_with_stable_digest(tmp_path):
    root = tmp_path / "skills"
    skill = _write_skill(root)
    status, result, error = SkillOpsEngine({"claude": root}).run_op(
        {"id": "op1", "op": "read_skill_doc", "payload": {"source_id": "claude", "name": "demo"}}
    )
    assert status == "done" and error is None
    assert result["text"] == SKILL_MD
    assert result["package_sha256_before"] == result["package_sha256_after"]
    assert result["package_sha256_before"] == si.package_digest(skill)
    assert "never-sent" not in json.dumps(result)


def test_collector_read_skill_doc_refuses_missing(tmp_path):
    root = tmp_path / "skills"
    _write_skill(root)
    engine = SkillOpsEngine({"claude": root})
    status, _r, error = engine.run_op(
        {"id": "op2", "op": "read_skill_doc", "payload": {"source_id": "claude", "name": "nope"}}
    )
    assert status == "failed" and "not found" in error


def test_collector_read_skill_doc_truncates_oversized(tmp_path, monkeypatch):
    """상한 초과 문서는 거부 대신 절단해 보낸다 — frontmatter가 선두라 설명 생성에 충분."""
    root = tmp_path / "skills"
    _write_skill(root)
    engine = SkillOpsEngine({"claude": root})
    monkeypatch.setattr(skill_ops, "SKILL_DOC_MAX_BYTES", 16)
    status, result, error = engine.run_op(
        {"id": "op3", "op": "read_skill_doc", "payload": {"source_id": "claude", "name": "demo"}}
    )
    assert status == "done" and error is None
    assert result["truncated"] is True
    assert result["bytes"] == 16
    assert len(result["text"].encode("utf-8")) <= 16


def test_collector_read_skill_doc_rejects_non_utf8_even_in_tail(tmp_path, monkeypatch):
    """파일 전체가 cap 안에 들어오면 꼬리 근처의 깨진 바이트도 절단 artifact가
    아니라 비UTF-8 거부다 — 절단면 허용은 cap에 도달해 잘린 경우뿐."""
    root = tmp_path / "skills"
    skill = root / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_bytes(b"ab" + bytes([0xFF, 0xFE]))
    engine = SkillOpsEngine({"claude": root})
    monkeypatch.setattr(skill_ops, "SKILL_DOC_MAX_BYTES", 64)
    status, _r, error = engine.run_op(
        {"id": "op4", "op": "read_skill_doc", "payload": {"source_id": "claude", "name": "demo"}}
    )
    assert status == "failed" and "utf-8" in error


def test_collector_read_skill_doc_accepts_exactly_at_cap(tmp_path, monkeypatch):
    """파일 크기가 cap과 정확히 같으면 절단이 아니라 전체 읽기 — truncated=False."""
    root = tmp_path / "skills"
    skill = root / "demo"
    skill.mkdir(parents=True)
    body = "가" * 8  # 24바이트
    (skill / "SKILL.md").write_text(body, encoding="utf-8")
    engine = SkillOpsEngine({"claude": root})
    monkeypatch.setattr(skill_ops, "SKILL_DOC_MAX_BYTES", 24)
    status, result, error = engine.run_op(
        {"id": "op5", "op": "read_skill_doc", "payload": {"source_id": "claude", "name": "demo"}}
    )
    assert status == "done" and error is None
    assert result["truncated"] is False
    assert result["text"] == body


def test_collector_read_skill_doc_tolerates_multibyte_cut_only_at_cap(tmp_path, monkeypatch):
    """cap이 멀티바이트 문자 중간을 자르면 유효 접두까지 디코딩해 수용한다.
    반대로 cap 안에서 깨진 바이트가 문서 중간에 있으면 거부한다 — Rust 포트와 동일 의미."""
    root = tmp_path / "skills"
    skill = root / "demo"
    skill.mkdir(parents=True)
    # cap=5, 파일: b'abcd' + '가'(3바이트 — 5바이트 지점에서 절단) + 이어지는 내용
    (skill / "SKILL.md").write_bytes(b"abcd" + "가나다".encode())
    engine = SkillOpsEngine({"claude": root})
    monkeypatch.setattr(skill_ops, "SKILL_DOC_MAX_BYTES", 5)
    status, result, error = engine.run_op(
        {"id": "op6", "op": "read_skill_doc", "payload": {"source_id": "claude", "name": "demo"}}
    )
    assert status == "done" and error is None
    assert result["truncated"] is True
    assert result["text"] == "abcd"

    # 반대 케이스: cap 도달 파일인데 깨진 바이트가 절단면(끝 4바이트) 밖에 있으면 거부
    (skill / "SKILL.md").write_bytes(bytes([0xFF]) + b"a" * 20)
    status, _r, error = engine.run_op(
        {"id": "op7", "op": "read_skill_doc", "payload": {"source_id": "claude", "name": "demo"}}
    )
    assert status == "failed" and "utf-8" in error


def test_stored_reason_lists_are_read_as_lists() -> None:
    """저장된 검증 사유 목록을 모델 응답용 decode(최상위 객체만)로 읽어 빈 목록까지 모두
    stored_validation_invalid_json이 됐다(2026-12-13 배포). 목록은 목록으로 읽는다."""
    assert kg._loads_list("[]") == []
    assert kg._loads_list(None) == []
    stored = ["source_truncated", "한국어"]
    assert kg._loads_list(json.dumps(stored)) == stored
    # 목록이 아니거나 깨진 값은 계속 표시한다(약화 아님)
    assert kg._loads_list('{"a": 1}') == ["stored_validation_invalid_json"]
    assert kg._loads_list("not json") == ["stored_validation_invalid_json"]
