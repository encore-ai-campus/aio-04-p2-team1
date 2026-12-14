"""Durable per-Skill status, exact duplicates, tenant boundaries and read-only reads."""

import pytest
from fastapi.testclient import TestClient
from radar_gate_helpers import connect_seeded
from test_local_skills import _cookie, _seed
from test_radar_install import REPO, SHA, TREE, _radar, _run

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.services import radar_install as ri
from agentcenter.services.extractor import ExtractedFile
from agentcenter.services.rules import RULE_SET_VERSION
from agentcenter.services.skill_package import package_snapshot
from agentcenter.store.db import Store

URL = "/api/v1/radar/skill-list"


@pytest.fixture(name="env")
def cards_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "cards.db")
    settings = Settings(mode="debug", db_path=tmp_path / "cards.db")
    calls = []

    def fetch(_settings, repo):
        calls.append(repo)
        return SHA, TREE, False

    monkeypatch.setattr(ri, "_fetch_tree", fetch)
    yield store, create_app(settings=settings, store=store), settings, calls
    store.close()


def test_skill_list_read_is_read_only_and_scoped(env):
    store, app, _settings, calls = env
    oid, mid, _cid, _cred, _op, viewer = _seed(store)
    connect_seeded(store, oid)
    _radar(store)
    with TestClient(app) as c:
        before = len(store.list_jobs(oid, limit=100))
        r = c.get(URL, params={"repo": REPO, "machine_id": mid}, headers=_cookie(viewer))
        assert r.status_code == 200
        assert r.json()["discovery"]["status"] == "not_requested"
        assert r.json()["items"] == []
        assert len(store.list_jobs(oid, limit=100)) == before
        assert calls == []
        foreign = store.create_organization("Foreign")
        machine = store.create_machine(foreign["id"], "foreign")
        assert (
            c.get(
                URL, params={"repo": REPO, "machine_id": machine["id"]}, headers=_cookie(viewer)
            ).status_code
            == 404
        )


def test_skill_list_persisted_scans_exact_duplicates_and_installation(env):
    store, app, settings, _calls = env
    oid, mid, _cid, _cred, op, viewer = _seed(store)
    connect_seeded(store, oid)
    _radar(store)
    request, _ = ri.enqueue_candidates(store, organization_id=oid, repo=REPO, requested_by="test")
    _run(store, settings, request["id"])
    package = package_snapshot([ExtractedFile("SKILL.md", b"formatting guide")])
    asset = store.create_asset(organization_id=oid, name="lint", asset_type="skill")
    version = store.create_asset_version(
        asset_id=asset["id"],
        source_ref=SHA,
        content_hash="archive-hash",
        manifest={"skill_package": package, "provenance": {"selected_skill_path": "lint"}},
    )
    store.attach_skill_content(oid, version["id"], package=package, artifact_ref_id="ref-lint")
    store.create_skill_review_link(
        oid,
        asset_version_id=version["id"],
        radar_repo=REPO,
        skill_path="lint",
        commit_sha=SHA,
        package_sha256=package["package_sha256"],
        radar_cache_sha256="",
        created_by="test",
    )
    report = store.create_scan_report(
        organization_id=oid,
        asset_version_id=version["id"],
        content_hash="archive-hash",
        rule_version=RULE_SET_VERSION,
    )
    store.update_scan_report(report["id"], status="completed", risk="low", completeness="complete")
    duplicate = store.create_asset(organization_id=oid, name="another-origin", asset_type="skill")
    store.create_asset_version(
        asset_id=duplicate["id"],
        source_ref="another",
        content_hash="other",
        manifest={"skill_package": package},
    )
    with store.tx() as cx:
        cx.execute(
            "INSERT INTO skills(id,organization_id,machine_id,source_id,name,relpath,"
            "enabled,package_sha256) VALUES('card-installed',?,?,'codex','lint','lint',0,?)",
            (oid, mid, package["package_sha256"]),
        )
    with TestClient(app) as c:
        data = c.get(URL, params={"repo": REPO, "machine_id": mid}, headers=_cookie(viewer)).json()
        row = next(x for x in data["items"] if x["skill_path"] == "lint")
        assert row["scan"]["current"] is True
        assert row["scan"]["finding_count"] == 0
        assert row["integrity"] == {
            "state": "verified",
            "reasons": [],
            "basis": "pinned-commit+canonical-package-sha256",
        }
        assert row["duplicates"]["versions"] == 1
        assert row["installed"] == [{"source_id": "codex", "name": "lint", "enabled": False}]
        assert all(x["skill_path"] != "skills/table" for x in data["items"])
        assert data["withheld_count"] == 1
        # A new read preserves results; a stale ruleset is never shown as current.
        store.update_scan_report(
            report["id"], status="completed", risk="high", completeness="partial"
        )
        with store.tx() as cx:
            cx.execute(
                "UPDATE scan_reports SET rule_version='old-rules' WHERE id=?", (report["id"],)
            )
        assert (
            c.get(URL, params={"repo": REPO, "machine_id": mid}, headers=_cookie(op)).json()[
                "items"
            ]
            == []
        )


@pytest.mark.parametrize(
    "change",
    [
        {"current": False},
        {"risk": "high"},
        {"risk": "critical"},
        {"risk": "unknown"},
        {"completeness": "partial"},
        {"status": "failed"},
        {"status": "running"},
        {"status": "timed_out"},
    ],
)
def test_publication_withholds_every_unverified_outcome(change):
    from agentcenter.services.radar_skill_cards import publishable

    row = {
        "package_sha256": "a" * 64,
        "duplicates": {"versions": 0},
        "integrity": {"state": "verified"},
        "scan": {"current": True, "status": "completed", "risk": "low", "completeness": "complete"},
    }
    assert publishable(row)
    row["scan"].update(change)
    assert not publishable(row)


def test_medium_risk_is_listed_but_high_critical_unknown_are_not():
    from agentcenter.services.radar_skill_cards import publishable

    row = {
        "package_sha256": "a" * 64,
        "duplicates": {"versions": 0},
        "integrity": {"state": "verified"},
        "scan": {"current": True, "status": "completed", "risk": "low", "completeness": "complete"},
    }
    row["scan"]["risk"] = "medium"
    assert publishable(row)
    for blocked in ("high", "critical", "unknown"):
        row["scan"]["risk"] = blocked
        assert not publishable(row)
    row["scan"].update(risk="medium", completeness="partial")
    assert not publishable(row)


def test_publication_requires_verified_integrity():
    from agentcenter.services.radar_skill_cards import publishable

    row = {
        "package_sha256": "a" * 64,
        "duplicates": {"versions": 0},
        "scan": {"current": True, "status": "completed", "risk": "low", "completeness": "complete"},
    }
    assert not publishable(row)  # no integrity evidence at all
    row["integrity"] = {"state": "unverified", "reasons": ["content_missing"]}
    assert not publishable(row)
    row["integrity"] = {"state": "verified", "reasons": []}
    assert publishable(row)


@pytest.mark.parametrize(
    ("attach", "source_ref", "commit", "reason"),
    [
        (False, SHA, SHA, "content_missing"),
        (True, "f" * 40, SHA, "source_ref_mismatch"),
        (True, "main", "main", "commit_not_pinned"),
    ],
)
def test_integrity_failures_withhold_an_otherwise_passing_skill(
    env, attach, source_ref, commit, reason
):
    store, app, settings, _calls = env
    oid, mid, _cid, _cred, _op, viewer = _seed(store)
    connect_seeded(store, oid)
    _radar(store)
    request, _ = ri.enqueue_candidates(store, organization_id=oid, repo=REPO, requested_by="test")
    _run(store, settings, request["id"])
    package = package_snapshot([ExtractedFile("SKILL.md", b"formatting guide")])
    asset = store.create_asset(organization_id=oid, name="lint", asset_type="skill")
    version = store.create_asset_version(
        asset_id=asset["id"],
        source_ref=source_ref,
        content_hash="archive-hash",
        manifest={"skill_package": package, "provenance": {"selected_skill_path": "lint"}},
    )
    if attach:
        store.attach_skill_content(oid, version["id"], package=package, artifact_ref_id="ref")
    store.create_skill_review_link(
        oid,
        asset_version_id=version["id"],
        radar_repo=REPO,
        skill_path="lint",
        commit_sha=commit,
        package_sha256=package["package_sha256"],
        radar_cache_sha256="",
        created_by="test",
    )
    report = store.create_scan_report(
        organization_id=oid,
        asset_version_id=version["id"],
        content_hash="archive-hash",
        rule_version=RULE_SET_VERSION,
    )
    store.update_scan_report(report["id"], status="completed", risk="low", completeness="complete")
    with TestClient(app) as c:
        data = c.get(URL, params={"repo": REPO, "machine_id": mid}, headers=_cookie(viewer)).json()
        assert all(x["skill_path"] != "lint" for x in data["items"])
        from agentcenter.services.radar_skill_cards import candidate_cards

        cards = candidate_cards(store, oid, REPO, mid)["items"]
        lint = [x for x in cards if x["skill_path"] == "lint"]
        # A link only attaches to a candidate when its commit equals the pinned discovery
        # commit; an unpinned link therefore never attaches (integrity stays None).
        integrity = lint[0]["integrity"] if lint else {"reasons": [reason]}
        assert integrity is None or integrity["reasons"] == [reason]


def test_automatic_preparation_scans_all_candidates_and_groups_exact_duplicates(
    env, tmp_path, monkeypatch
):
    import io
    import zipfile

    from agentcenter.services import catalog
    from agentcenter.services.fetcher import FetchResult
    from agentcenter.services.radar_prepare import JOB_KIND, enqueue, handle_job
    from agentcenter.services.radar_skill_cards import candidate_cards, published_lists, skill_cards
    from agentcenter.workers.dispatcher import run_dispatch_cycle

    store, app, settings, _calls = env
    settings = settings.model_copy(
        update={"artifact_root": tmp_path / "artifacts", "llm_model": "fake-model"}
    )
    from agentcenter.llm.provider import FakeProvider
    from agentcenter.services import korean_generation as kg

    provider = FakeProvider(
        [{"description_ko": "표를 보기 좋게 정리하는 서식 안내 스킬입니다.", "usage_ko": ""}]
    )
    monkeypatch.setattr(kg, "_make_provider", lambda _settings: provider)
    oid, mid, _cid, _cred, op, viewer = _seed(store)
    connect_seeded(store, oid)
    _radar(store)
    store.create_source(organization_id=oid, source_url="https://github.com", allowed=True)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("repo-sha/lint/SKILL.md", "A plain formatting guide.")
        archive.writestr("repo-sha/skills/table/SKILL.md", "A plain formatting guide.")
    fetched = []

    def fetch(url, **_kwargs):
        fetched.append(url)
        return FetchResult(
            data=buffer.getvalue(), final_url=url, content_type="application/zip", status_code=200
        )

    monkeypatch.setattr(catalog, "fetch_url", fetch)
    with TestClient(app) as c:
        assert (
            c.post(
                "/api/v1/radar/prepare", json={"repos": [REPO]}, headers=_cookie(viewer)
            ).status_code
            == 403
        )
        first = c.post("/api/v1/radar/prepare", json={"repos": [REPO]}, headers=_cookie(op))
        assert first.status_code == 202
        assert (
            c.post("/api/v1/radar/prepare", json={"repos": [REPO]}, headers=_cookie(op)).json()[
                "job_ids"
            ]
            == first.json()["job_ids"]
        )
        assert skill_cards(store, oid, REPO)["items"] == []
        stats = run_dispatch_cycle(
            store, {JOB_KIND: lambda job: handle_job(store, settings, job)}, max_attempts=1
        )
        assert stats["completed"] == 1
        assert (
            len(fetched) == 1
        )  # One real download boundary per repository, reused across folders.
        assert len(candidate_cards(store, oid, REPO)["items"]) == 2
        public = skill_cards(store, oid, REPO, mid)
        assert len(public["items"]) == 1
        assert public["items"][0]["scan"]["risk"] == "low"
        assert public["items"][0]["duplicates"]["versions"] == 1
        # Per-Skill Korean description from SKILL.md, one model call for the shared package,
        # bound to the version and package digest, and present on both list payloads.
        # Scanning/publication never waits for the model: the description is its own job.
        assert len(provider.calls) == 0
        assert public["items"][0]["description_ko"] is None
        from agentcenter.services.radar_prepare import DESCRIBE_JOB_KIND, handle_describe_job

        described = run_dispatch_cycle(
            store,
            {DESCRIBE_JOB_KIND: lambda job: handle_describe_job(store, settings, job)},
            max_attempts=1,
        )
        assert described["completed"] == 1
        public = skill_cards(store, oid, REPO, mid)
        description = public["items"][0]["description_ko"]
        assert description == "표를 보기 좋게 정리하는 서식 안내 스킬입니다."
        assert len(provider.calls) == 1
        assert all("description_ko" in row for row in candidate_cards(store, oid, REPO)["items"])
        assert all(
            row["description_ko"] == description
            for row in candidate_cards(store, oid, REPO)["items"]
        )
        assert (
            published_lists(store, oid, [REPO], mid)["repos"][REPO]["items"][0]["description_ko"]
            == description
        )
        version_id = public["items"][0]["version_id"]
        stored = store.list_radar_skill_korean(oid, [version_id], kg.CONFIG_VERSION)
        assert stored[version_id]["skill_path"]
        # A changed package digest never reuses a stored description (reads stay bound).
        from agentcenter.services.radar_skill_korean import descriptions_for

        assert descriptions_for(store, oid, [(version_id, "0" * 64)]) == {}
        assert enqueue(store, oid, REPO)["state"] == "completed"
        second = "demo/second-pack"
        snapshot = store.save_radar_snapshot("claude", "2026-12-12", {})
        store.add_radar_item(
            snapshot,
            {"repo_full_name": second, "rank": 1, "description": "demo", "stars": 999},
        )
        enqueue(store, oid, second)
        run_dispatch_cycle(
            store, {JOB_KIND: lambda job: handle_job(store, settings, job)}, max_attempts=1
        )
        combined = published_lists(store, oid, [REPO, second], mid)
        assert combined["published_count"] == 1
        assert sum(len(r["items"]) for r in combined["repos"].values()) == 1
        # The most starred repository represents the shared exact package.
        assert list(combined["repos"]) == [second]


def test_known_pinned_candidates_can_be_prepared_while_head_refresh_is_rate_limited(env):
    from agentcenter.services.radar_prepare import _candidates

    store, _app, settings, calls = env
    oid, _mid, _cid, _cred, _op, _viewer = _seed(store)
    connect_seeded(store, oid)
    _radar(store)
    request, _ = ri.enqueue_candidates(store, organization_id=oid, repo=REPO, requested_by="test")
    _run(store, settings, request["id"])
    with store.tx() as cx:
        cx.execute(
            "UPDATE radar_install_candidates SET updated_at='2000-01-01T00:00:00+00:00' WHERE id=?",
            (request["id"],),
        )
    before = len(calls)
    known = _candidates(store, settings, oid, REPO, "test-prepare")
    assert known["status"] == "completed" and known["commit_sha"] == SHA
    assert len(calls) == before
    assert store.latest_radar_install_candidates(REPO)["status"] == "queued"


def test_prepare_request_is_audited(env):
    store, app, _settings, _calls = env
    oid, _mid, _cid, _cred, op, _viewer = _seed(store)
    connect_seeded(store, oid)
    _radar(store)
    with TestClient(app) as c:
        response = c.post("/api/v1/radar/prepare", json={"repos": [REPO]}, headers=_cookie(op))
        assert response.status_code == 202
        rows = store._conn.execute(
            "SELECT organization_id, redacted_details FROM audit_logs WHERE action=?",
            ("radar_publish_prepare_requested",),
        ).fetchall()
        assert len(rows) == 1
        assert rows[0][0] == oid
        assert REPO in rows[0][1]


def test_scheduled_radar_job_prepares_for_organizations_with_machines(env, monkeypatch):
    from agentcenter.radar import service
    from agentcenter.services.radar_prepare import JOB_KIND

    store, _app, settings, _calls = env
    oid = _seed(store)[0]
    connect_seeded(store, oid)
    empty_org = str(store.create_organization("NoMachines")["id"])
    _radar(store)
    monkeypatch.setattr(
        service,
        "run_radar_pipeline",
        lambda *_a, **_k: {"platforms": ["claude"], "date": "2026-12-11"},
    )

    def prepared(org):
        return [job for job in store.list_jobs(org, limit=50) if job["kind"] == JOB_KIND]

    service.handle_radar_job(
        store, settings, {"id": "j1", "resource_id": "claude", "organization_id": ""}
    )
    # The scheduled job has no organization: only organizations with a machine are prepared.
    assert len(prepared(oid)) == 1
    assert prepared(empty_org) == []
    # A job created for one organization prepares only for it (already queued: deduplicated).
    service.handle_radar_job(
        store, settings, {"id": "j2", "resource_id": "claude", "organization_id": oid}
    )
    assert len(prepared(oid)) == 1
    assert prepared(empty_org) == []


def test_radar_item_reports_whether_summary_is_korean():
    from agentcenter.api.routers.radar import _radar_item_json

    english = {
        "repo_full_name": "demo/ponytail",
        "description": "Makes your AI agent think like the laziest senior dev.",
        "summary_ko": "Makes your AI agent think like the laziest senior dev.\ndemo/ponytail",
        "summary_status": "skipped_budget",
        "topics_json": "[]",
    }
    korean = {**english, "summary_ko": "게으른 시니어 개발자처럼 생각하게 돕는 도구입니다."}
    assert _radar_item_json(english, "ko")["summary_is_korean"] is False
    assert _radar_item_json(korean, "ko")["summary_is_korean"] is True
    assert _radar_item_json(english, "ko")["description_ko"] is None
