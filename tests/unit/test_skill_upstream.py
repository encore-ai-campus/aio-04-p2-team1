"""skill-integrity-v2 — upstream git evidence ingestion + pinned verification.

Own fixtures only. No Skill execution, no network: the fetch boundary is
always injected. See docs/skill-integrity-v2.json.
"""

from __future__ import annotations

import io
import json
import zipfile
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from agentcenter.config import Settings
from agentcenter.services import skill_upstream as up
from agentcenter.services.extractor import ExtractedFile
from agentcenter.services.fetcher import FetchResult
from agentcenter.services.local_skills import normalize_skill_row
from agentcenter.services.skill_package import package_snapshot
from agentcenter.store.db import Store

COMMIT = "6e83444ffacecd38b93d1be8381967de84a427f6"
SKILL_FILES = {
    "SKILL.md": b"---\nname: demo\n---\nupstream fixture",
    "scripts/run.sh": b"echo never executed",
}


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "upstream.db")
    yield s
    s.close()


@pytest.fixture()
def org(store):
    return store.create_organization("UpstreamOrg")["id"]


def _zip_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _archive_bytes(repo: str, commit: str, files: dict[str, bytes]) -> bytes:
    """GitHub archive shape: every member under the transport root repo-commit/."""
    root = f"{repo.split('/', 1)[-1]}-{commit}"
    return _zip_bytes({f"{root}/{path}": data for path, data in files.items()})


def _fetch_result(data: bytes, url: str) -> FetchResult:
    return FetchResult(data=data, final_url=url, content_type="application/zip", status_code=200)


def _evidence(**over):
    ev = {
        "evidence": "git-metadata-v1",
        "remote_url": "https://github.com/Owner/Demo.git",
        "commit": COMMIT,
        "subpath": "skills/demo",
    }
    ev.update(over)
    return ev


# ---- remote url canonicalization ----------------------------------------


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://github.com/Owner/Demo.git", ("github.com", "owner/demo")),
        ("https://github.com/owner/demo", ("github.com", "owner/demo")),
        ("https://github.com/owner/demo/", ("github.com", "owner/demo")),
        ("git@github.com:owner/demo.git", ("github.com", "owner/demo")),
        ("ssh://git@github.com/owner/demo.git", ("github.com", "owner/demo")),
        ("git://github.com/owner/demo.git", ("github.com", "owner/demo")),
        ("https://gitlab.com/group/proj.git", ("gitlab.com", "group/proj")),
    ],
)
def test_parse_remote_url_accepts_common_clone_forms(url, expected):
    assert up.parse_remote_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "",
        "not a url",
        "/local/path/repo",
        "../relative",
        "file:///home/user/repo.git",
        "https://github.com/owneronly",
        "https://github.com/owner/repo/extra",
        "https://github.com/owner/../repo",
        "C:\\Users\\x\\repo.git",
    ],
)
def test_parse_remote_url_rejects_non_upstream(url):
    assert up.parse_remote_url(url) is None


@pytest.mark.parametrize(
    "url",
    [
        "https://user:secret@github.com/owner/demo.git",
        "https://user@github.com/owner/demo.git",
        "ssh://user:pw@github.com/owner/demo.git",
    ],
)
def test_parse_remote_url_drops_userinfo_urls(url):
    """userinfo-bearing URLs are refused whole — credentials never enter the pipeline."""
    assert up.parse_remote_url(url) is None


# ---- sync row normalization ----------------------------------------------


def test_normalize_skill_row_accepts_well_formed_upstream():
    row = normalize_skill_row({"name": "demo", "upstream": _evidence()})
    assert row is not None
    upstream = row["upstream"]
    assert upstream["host"] == "github.com"
    assert upstream["repo"] == "owner/demo"  # canonical lowercase
    assert upstream["commit"] == COMMIT
    assert upstream["subpath"] == "skills/demo"
    assert upstream["evidence"] == "git-metadata-v1"


def test_normalize_skill_row_without_upstream_has_no_evidence():
    row = normalize_skill_row({"name": "demo"})
    assert row is not None
    assert row["upstream"] is None


@pytest.mark.parametrize(
    "mutate",
    [
        lambda e: e.update(evidence="name-guess-v1"),
        lambda e: e.update(commit="ABCDEF" + "0" * 34),  # uppercase hex
        lambda e: e.update(commit="xyz"),
        lambda e: e.update(commit=""),
        lambda e: e.update(subpath="../escape"),
        lambda e: e.update(subpath="/absolute"),
        lambda e: e.update(subpath=""),
        lambda e: e.update(remote_url="https://user:pw@github.com/owner/demo.git"),
        lambda e: e.update(remote_url="file:///tmp/repo"),
        lambda e: e.update(remote_url=""),
    ],
)
def test_normalize_skill_row_drops_bad_upstream_but_keeps_row(mutate):
    ev = _evidence()
    mutate(ev)
    row = normalize_skill_row({"name": "demo", "upstream": ev})
    assert row is not None
    assert row["upstream"] is None


def test_normalize_skill_row_upstream_root_subpath_and_ssh():
    row = normalize_skill_row(
        {"name": "demo", "upstream": _evidence(subpath=".", remote_url="git@github.com:o/r.git")}
    )
    assert row is not None
    assert row["upstream"]["subpath"] == "."
    assert row["upstream"]["repo"] == "o/r"


# ---- evidence recording + pending cache ----------------------------------


def test_record_evidence_creates_pending_rows_once(store, org):
    rows = [
        {"name": "a", "upstream": up.normalize_upstream_evidence(_evidence())},
        {
            "name": "b",
            "upstream": up.normalize_upstream_evidence(_evidence(subpath="skills/other")),
        },
    ]
    up.record_upstream_evidence(store, org, rows)
    keys = [("owner/demo", COMMIT, "skills/demo"), ("owner/demo", COMMIT, "skills/other")]
    found = store.list_upstream_digests(org, keys)
    assert len(found) == 2
    assert all(row["state"] == "pending" for row in found.values())
    # second recording is a no-op (dedup), verified rows are never reset
    up.record_upstream_evidence(store, org, rows)
    assert len(store.list_upstream_digests(org, keys)) == 2


def test_record_evidence_ignores_non_github_hosts(store, org):
    rows = [
        {
            "name": "a",
            "upstream": up.normalize_upstream_evidence(
                _evidence(remote_url="https://gitlab.com/group/proj.git")
            ),
        }
    ]
    assert rows[0]["upstream"]["host"] == "gitlab.com"
    up.record_upstream_evidence(store, org, rows)
    assert store.list_upstream_digests(org, [("group/proj", COMMIT, "skills/demo")]) == {}


def test_record_evidence_requires_valid_fields(store, org):
    up.record_upstream_evidence(store, org, [{"name": "x", "upstream": None}])
    up.record_upstream_evidence(store, org, [{"name": "y"}])
    assert store.list_pending_upstream_entries(org, "owner/demo", COMMIT) == []


# ---- verification handler -------------------------------------------------


def _seed_pending(store, org, subpaths=("skills/demo",), repo="owner/demo", commit=COMMIT):
    rows = [
        {"name": f"s{i}", "upstream": up.normalize_upstream_evidence(_evidence(
            remote_url=f"https://github.com/{repo}.git", commit=commit, subpath=sp
        ))}
        for i, sp in enumerate(subpaths)
    ]
    up.record_upstream_evidence(store, org, rows)
    return rows


def _run_handler(store, settings, org, repo="owner/demo", commit=COMMIT, fetch=None):
    job = {"resource_id": json.dumps({"org": org, "repo": repo, "commit": commit}, sort_keys=True),
           "attempts": 1}
    up.handle_upstream_verify_job(store, settings, job, fetch_fn=fetch)


def test_verify_computes_upstream_digest_for_each_subpath(store, org, tmp_path):
    from agentcenter.config import Settings

    _seed_pending(store, org, ("skills/demo", "skills/second"))
    archive = _archive_bytes(
        "owner/demo",
        COMMIT,
        {
            **{f"skills/demo/{p}": d for p, d in SKILL_FILES.items()},
            "skills/second/SKILL.md": b"second skill",
            "README.md": b"repo root not part of any skill",
        },
    )
    settings = Settings(artifact_root=tmp_path / "artifacts")
    seen_urls = []

    def fetch(url, **kw):
        seen_urls.append(url)
        return _fetch_result(archive, url)

    _run_handler(store, settings, org, fetch=fetch)
    assert seen_urls == [f"https://github.com/owner/demo/archive/{COMMIT}.zip"]
    rows = store.list_upstream_digests(
        org, [("owner/demo", COMMIT, "skills/demo"), ("owner/demo", COMMIT, "skills/second")]
    )
    expected = package_snapshot([ExtractedFile(p, d) for p, d in SKILL_FILES.items()])
    assert rows[("owner/demo", COMMIT, "skills/demo")]["state"] == "verified"
    assert (
        rows[("owner/demo", COMMIT, "skills/demo")]["package_sha256"]
        == expected["package_sha256"]
    )
    second = package_snapshot([ExtractedFile("SKILL.md", b"second skill")])
    second_row = rows[("owner/demo", COMMIT, "skills/second")]
    assert second_row["package_sha256"] == second["package_sha256"]
    assert rows[("owner/demo", COMMIT, "skills/demo")]["verified_at"]


def test_verify_marks_no_skill_when_subpath_absent(store, org, tmp_path):
    from agentcenter.config import Settings

    _seed_pending(store, org)
    archive = _archive_bytes("owner/demo", COMMIT, {"README.md": b"no skills here"})
    settings = Settings(artifact_root=tmp_path / "artifacts")
    _run_handler(store, settings, org, fetch=lambda url, **kw: _fetch_result(archive, url))
    rows = store.list_upstream_digests(org, [("owner/demo", COMMIT, "skills/demo")])
    assert rows[("owner/demo", COMMIT, "skills/demo")]["state"] == "no_skill"


def test_verify_marks_failed_on_fetch_error_and_does_not_raise(store, org, tmp_path):
    from agentcenter.config import Settings
    from agentcenter.services.fetcher import FetchError

    _seed_pending(store, org)
    settings = Settings(artifact_root=tmp_path / "artifacts")

    def fetch(url, **kw):
        raise FetchError("host_not_allowed", "blocked")

    _run_handler(store, settings, org, fetch=fetch)  # must not raise
    rows = store.list_upstream_digests(org, [("owner/demo", COMMIT, "skills/demo")])
    row = rows[("owner/demo", COMMIT, "skills/demo")]
    assert row["state"] == "failed"
    assert row["failure"] == "host_not_allowed"


def test_verify_without_pending_entries_never_fetches(store, org, tmp_path):
    from agentcenter.config import Settings

    settings = Settings(artifact_root=tmp_path / "artifacts")
    calls = []

    def fetch(url, **kw):
        calls.append(url)
        return _fetch_result(b"", url)

    _run_handler(store, settings, org, fetch=fetch)
    assert calls == []


def test_verify_creates_no_assets_or_artifacts(store, org, tmp_path):
    from agentcenter.config import Settings

    _seed_pending(store, org)
    archive = _archive_bytes(
        "owner/demo", COMMIT, {f"skills/demo/{p}": d for p, d in SKILL_FILES.items()}
    )
    settings = Settings(artifact_root=tmp_path / "artifacts")
    _run_handler(store, settings, org, fetch=lambda url, **kw: _fetch_result(archive, url))
    assert store.list_assets(org) == []
    assert store.list_skill_canonical_version_rows(org, ["demo"]) == []


# ---- enqueue + budget ------------------------------------------------------


def test_enqueue_creates_one_job_per_repo_commit(store, org):
    _seed_pending(store, org, ("skills/demo", "skills/second"))
    created = up.enqueue_pending_verifications(store, org)
    assert len(created) == 1
    payload = json.loads(created[0]["resource_id"])
    assert payload == {"commit": COMMIT, "org": org, "repo": "owner/demo"}
    # active job exists — re-enqueue is a no-op
    assert up.enqueue_pending_verifications(store, org) == []


def test_enqueue_respects_daily_budget(store, org, monkeypatch):
    monkeypatch.setattr(up, "VERIFY_JOBS_DAILY_MAX", 2)
    for i in range(3):
        _seed_pending(store, org, repo=f"owner/repo{i}", commit=COMMIT)
    created = up.enqueue_pending_verifications(store, org)
    assert len(created) == 2


# ---- integrity precedence ---------------------------------------------------


def _item(name="demo", digest="a" * 64, upstream=None):
    return {"name": name, "package_sha256": digest, "upstream_evidence": upstream}


def test_integrity_matches_upstream_when_digests_equal(store, org):
    digest = "b" * 64
    ev = up.normalize_upstream_evidence(_evidence())
    store.upsert_upstream_digest_pending(org, "owner/demo", COMMIT, "skills/demo")
    store.complete_upstream_digest(
        org, "owner/demo", COMMIT, "skills/demo",
        state="verified", package_sha256=digest,
    )
    items = [_item(digest=digest, upstream=ev)]
    up.attach_upstream_integrity(store, org, items)
    assert items[0]["integrity"]["state"] == "matches_upstream"
    assert items[0]["integrity"]["basis"] == "upstream-git-pin-v1"
    assert items[0]["integrity"]["contract"] == up.CONTRACT
    assert items[0]["upstream"]["state"] == "matches"
    assert items[0]["upstream"]["repo"] == "owner/demo"
    assert items[0]["upstream"]["commit"] == COMMIT


def test_integrity_diverged_upstream_when_digests_differ(store, org):
    ev = up.normalize_upstream_evidence(_evidence())
    store.upsert_upstream_digest_pending(org, "owner/demo", COMMIT, "skills/demo")
    store.complete_upstream_digest(
        org, "owner/demo", COMMIT, "skills/demo", state="verified", package_sha256="c" * 64
    )
    items = [_item(digest="a" * 64, upstream=ev)]
    up.attach_upstream_integrity(store, org, items)
    assert items[0]["integrity"]["state"] == "diverged_upstream"
    assert items[0]["upstream"]["state"] == "diverged"


def test_integrity_matches_catalog_beats_upstream_diverged(store, org):
    ev = up.normalize_upstream_evidence(_evidence())
    store.upsert_upstream_digest_pending(org, "owner/demo", COMMIT, "skills/demo")
    store.complete_upstream_digest(
        org, "owner/demo", COMMIT, "skills/demo", state="verified", package_sha256="c" * 64
    )
    items = [_item(digest="a" * 64, upstream=ev)]
    for item in items:
        item["integrity"] = {"state": "matches_catalog", "basis": "skill-package-content-v1-exact"}
    up.attach_upstream_integrity(store, org, items)
    assert items[0]["integrity"]["state"] == "matches_catalog"
    assert items[0]["upstream"]["state"] == "diverged"


def test_integrity_matches_upstream_beats_catalog_modified(store, org):
    digest = "b" * 64
    ev = up.normalize_upstream_evidence(_evidence())
    store.upsert_upstream_digest_pending(org, "owner/demo", COMMIT, "skills/demo")
    store.complete_upstream_digest(
        org, "owner/demo", COMMIT, "skills/demo", state="verified", package_sha256=digest
    )
    items = [_item(digest=digest, upstream=ev)]
    items[0]["integrity"] = {"state": "modified", "basis": "catalog-install-name-v1"}
    up.attach_upstream_integrity(store, org, items)
    assert items[0]["integrity"]["state"] == "matches_upstream"


def test_integrity_pending_and_no_evidence_fallback(store, org):
    ev = up.normalize_upstream_evidence(_evidence())
    store.upsert_upstream_digest_pending(org, "owner/demo", COMMIT, "skills/demo")
    items = [
        _item(digest="a" * 64, upstream=ev),  # pending
        _item(digest="a" * 64),  # no evidence
    ]
    for item in items:
        item["integrity"] = {"state": "no_reference", "basis": "none"}
    up.attach_upstream_integrity(store, org, items)
    assert items[0]["integrity"]["state"] == "no_reference"
    assert items[0]["upstream"]["state"] == "pending"
    assert items[1]["integrity"]["state"] == "no_reference"
    assert items[1]["upstream"]["state"] == "no_evidence"
    assert items[1]["integrity"]["contract"] == up.CONTRACT


def test_integrity_no_upstream_skill_is_diverged(store, org):
    ev = up.normalize_upstream_evidence(_evidence())
    store.upsert_upstream_digest_pending(org, "owner/demo", COMMIT, "skills/demo")
    store.complete_upstream_digest(
        org, "owner/demo", COMMIT, "skills/demo", state="no_skill"
    )
    items = [_item(digest="a" * 64, upstream=ev)]
    up.attach_upstream_integrity(store, org, items)
    assert items[0]["integrity"]["state"] == "diverged_upstream"
    assert items[0]["upstream"]["state"] == "no_upstream_skill"


def test_integrity_failed_and_unsupported_states(store, org):
    ev = up.normalize_upstream_evidence(_evidence())
    store.upsert_upstream_digest_pending(org, "owner/demo", COMMIT, "skills/demo")
    store.complete_upstream_digest(
        org, "owner/demo", COMMIT, "skills/demo", state="failed", failure="fetch_failed"
    )
    gitlab = up.normalize_upstream_evidence(
        _evidence(remote_url="https://gitlab.com/group/proj.git")
    )
    items = [
        _item(digest="a" * 64, upstream=ev),
        _item(name="other", digest="b" * 64, upstream=gitlab),
    ]
    up.attach_upstream_integrity(store, org, items)
    assert items[0]["upstream"]["state"] == "failed"
    assert items[0]["upstream"]["failure"] == "fetch_failed"
    assert items[0]["integrity"]["state"] == "no_reference"
    assert items[1]["upstream"]["state"] == "unsupported_host"
    assert items[1]["integrity"]["state"] == "no_reference"


def test_integrity_no_local_digest_is_explicit(store, org):
    ev = up.normalize_upstream_evidence(_evidence())
    items = [_item(digest="", upstream=ev)]
    up.attach_upstream_integrity(store, org, items)
    assert items[0]["upstream"]["state"] == "no_local_digest"
    assert items[0]["integrity"]["state"] == "no_reference"


# ---- .git exclusion (digest scheme amendment) ------------------------------


def test_server_package_snapshot_excludes_dotgit_paths():
    with_git = dict(SKILL_FILES)
    with_git[".git/HEAD"] = b"ref: refs/heads/main"
    with_git[".git/objects/ab/cdef"] = b"binary-object"
    plain = package_snapshot([ExtractedFile(p, d) for p, d in SKILL_FILES.items()])
    polluted = package_snapshot([ExtractedFile(p, d) for p, d in with_git.items()])
    assert polluted["package_sha256"] == plain["package_sha256"]
    assert all(".git" not in item["path"].split("/") for item in polluted["files"])


# ---- failed retry TTL -------------------------------------------------------


def test_failed_entries_become_pending_again_after_ttl(store, org):
    store.upsert_upstream_digest_pending(org, "owner/demo", COMMIT, "skills/demo")
    store.complete_upstream_digest(
        org, "owner/demo", COMMIT, "skills/demo", state="failed", failure="fetch_failed"
    )
    rows = [{"name": "a", "upstream": up.normalize_upstream_evidence(_evidence())}]
    # fresh failure: no requeue
    up.record_upstream_evidence(store, org, rows)
    row = store.list_upstream_digests(org, [("owner/demo", COMMIT, "skills/demo")])[
        ("owner/demo", COMMIT, "skills/demo")
    ]
    assert row["state"] == "failed"
    # age the failure beyond the negative-cache TTL
    old = (datetime.now(UTC) - timedelta(hours=up.NEGATIVE_CACHE_TTL_HOURS + 1)).isoformat()
    with store.tx() as c:
        c.execute(
            "UPDATE skill_upstream_digests SET updated_at=? WHERE organization_id=?",
            (old, org),
        )
    up.record_upstream_evidence(store, org, rows)
    row = store.list_upstream_digests(org, [("owner/demo", COMMIT, "skills/demo")])[
        ("owner/demo", COMMIT, "skills/demo")
    ]
    assert row["state"] == "pending"


def test_verified_entries_are_immutable(store, org):
    store.upsert_upstream_digest_pending(org, "owner/demo", COMMIT, "skills/demo")
    store.complete_upstream_digest(
        org, "owner/demo", COMMIT, "skills/demo", state="verified", package_sha256="d" * 64
    )
    rows = [{"name": "a", "upstream": up.normalize_upstream_evidence(_evidence())}]
    up.record_upstream_evidence(store, org, rows)
    row = store.list_upstream_digests(org, [("owner/demo", COMMIT, "skills/demo")])[
        ("owner/demo", COMMIT, "skills/demo")
    ]
    assert row["state"] == "verified"
    assert row["package_sha256"] == "d" * 64


# ---- end-to-end: sync → verify → GET /skills -------------------------------


@pytest.fixture()
def api_env(tmp_path, monkeypatch):
    import secrets

    from agentcenter.api.app import create_app
    from agentcenter.config import Settings
    from agentcenter.security import hash_token

    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "api.db")
    org = store.create_organization("UpstreamE2E")
    oid = str(org["id"])
    user = store.upsert_oidc_user("https://idp.test", "up-op", display_name="op")
    store.ensure_membership(oid, str(user["id"]), role="operator")
    token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(user["id"], hash_token(token), org_id=oid)
    machine = store.create_machine(oid, "studio-mac", os="macos")
    cred = "conn-" + secrets.token_urlsafe(16)
    store.create_connector(oid, str(machine["id"]), hash_token(cred))
    app = create_app(settings=Settings(mode="debug", db_path=tmp_path / "api.db"), store=store)
    yield store, app, oid, cred, token
    store.close()


def _bearer(cred):
    return {"Authorization": f"Bearer {cred}"}


def test_sync_records_evidence_and_enqueues_verification(api_env):
    store, app, oid, cred, _token = api_env
    digest = "ab" * 32
    row = {
        "name": "claude-api",
        "relpath": "claude-api",
        "enabled": True,
        "has_skill_md": True,
        "package_sha256": digest,
        "upstream": _evidence(),
    }
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/connectors/self/skills/sync",
            json={"sources": [{"id": "claude", "path": "/home/u/.claude/skills",
                               "reachable": True, "skills": [row]}]},
            headers=_bearer(cred),
        )
        assert resp.status_code == 200, resp.text
        rows = store.list_upstream_digests(oid, [("owner/demo", COMMIT, "skills/demo")])
        assert rows[("owner/demo", COMMIT, "skills/demo")]["state"] == "pending"
        jobs = store.list_jobs(oid, limit=10)
        assert [j for j in jobs if j["kind"] == up.JOB_KIND]


def test_sync_without_upstream_stays_v1_and_errors_never_break_sync(api_env):
    _store, app, oid, cred, token = api_env
    row = {"name": "plain", "relpath": "plain", "enabled": True, "has_skill_md": True}
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/connectors/self/skills/sync",
            json={"sources": [{"id": "claude", "path": "/x", "reachable": True, "skills": [row]}]},
            headers=_bearer(cred),
        )
        assert resp.status_code == 200
        listed = client.get(
            "/api/v1/skills",
            headers={"Cookie": f"agentcenter_session={token}"},
        )
        assert listed.status_code == 200, listed.text
        items = listed.json()["items"]
        assert items[0]["integrity"]["state"] == "no_reference"
        assert items[0]["integrity"]["contract"] == up.CONTRACT
        assert items[0]["upstream"]["state"] == "no_evidence"


def test_get_skills_reports_matches_upstream_after_verification(api_env, tmp_path):
    store, app, oid, cred, token = api_env
    from agentcenter.config import Settings
    from agentcenter.services.skill_package import package_snapshot as snap

    package = snap([ExtractedFile(p, d) for p, d in SKILL_FILES.items()])
    digest = package["package_sha256"]
    row = {
        "name": "demo",
        "relpath": "demo",
        "enabled": True,
        "has_skill_md": True,
        "package_sha256": digest,
        "upstream": _evidence(),
    }
    archive = _archive_bytes(
        "owner/demo", COMMIT, {f"skills/demo/{p}": d for p, d in SKILL_FILES.items()}
    )
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/connectors/self/skills/sync",
            json={"sources": [{"id": "claude", "path": "/x", "reachable": True, "skills": [row]}]},
            headers=_bearer(cred),
        )
        assert resp.status_code == 200, resp.text
        jobs = [j for j in store.list_jobs(oid, limit=10) if j["kind"] == up.JOB_KIND]
        assert len(jobs) == 1
        up.handle_upstream_verify_job(
            store,
            Settings(artifact_root=tmp_path / "artifacts"),
            jobs[0],
            fetch_fn=lambda url, **kw: _fetch_result(archive, url),
        )
        listed = client.get("/api/v1/skills", headers={"Cookie": f"agentcenter_session={token}"})
        assert listed.status_code == 200
        item = [i for i in listed.json()["items"] if i["name"] == "demo"][0]
        assert item["integrity"]["state"] == "matches_upstream"
        assert item["integrity"]["basis"] == "upstream-git-pin-v1"
        assert item["upstream"]["state"] == "matches"
        assert item["upstream"]["repo"] == "owner/demo"
        assert item["upstream"]["subpath"] == "skills/demo"
        assert item["upstream"]["verified_at"]


# ---- repo-root subpath "." + 호스트/경로 정규화 ------------------------------


def test_parse_remote_url_lowercases_owner_repo():
    # GitHub owner/repo는 case-insensitive — 같은 저장소의 두 표기가
    # 하나의 캐시 키로 모여야 한다(계약: repo는 owner/repo lowercase).
    assert up.parse_remote_url("https://github.com/Owner/Demo.git") == (
        "github.com",
        "owner/demo",
    )


def test_normalize_accepts_dot_subpath_for_repo_root_skill():
    ev = up.normalize_upstream_evidence(_evidence(subpath="."))
    assert ev is not None and ev["subpath"] == "."


def test_normalize_rejects_empty_subpath():
    # canonical root 형태는 "."다 — 빈 문자열은 계약 위반으로 버린다.
    assert up.normalize_upstream_evidence(_evidence(subpath="")) is None


def test_verify_computes_digest_for_root_subpath(tmp_path, store):
    oid = store.create_organization("OrgR")["id"]
    store.upsert_upstream_digest_pending(oid, "owner/demo", COMMIT, ".")
    job = {"resource_id": json.dumps({"org": oid, "repo": "owner/demo", "commit": COMMIT})}
    # repo 루트에 SKILL.md가 있는 저장소 — select_files의 "." root 선택.
    archive = _archive_bytes("owner/demo", COMMIT, dict(SKILL_FILES))
    up.handle_upstream_verify_job(
        store,
        Settings(artifact_root=tmp_path / "artifacts"),
        job,
        fetch_fn=lambda url, **kw: _fetch_result(archive, url),
    )
    rows = store.list_upstream_digests(oid, [("owner/demo", COMMIT, ".")])
    row = rows[("owner/demo", COMMIT, ".")]
    assert row["state"] == "verified"
    expected = package_snapshot([ExtractedFile(p, d) for p, d in SKILL_FILES.items()])
    assert row["package_sha256"] == expected["package_sha256"]


def test_upstream_state_no_local_digest_is_distinct(store):
    oid = store.create_organization("OrgN")["id"]
    ev = up.normalize_upstream_evidence(_evidence())
    items = [{"name": "demo", "package_sha256": "", "upstream_evidence": ev}]
    up.attach_upstream_integrity(store, oid, items)
    # 로컬 digest가 없으면 비교 불가 — pending이 아니라 no_local_digest다.
    assert items[0]["upstream"]["state"] == "no_local_digest"
    assert items[0]["integrity"]["state"] == "no_reference"


def test_fetch_url_signature_supports_verification_call_shape():
    """review H2 — mock에 가려진 호출 형태가 실제 fetch_url 시그니처와 맞는지 핀.

    handler는 fetch(url, allowlist_hosts=…, max_bytes=…, timeout=…)로 부른다.
    fetch_url 시그니처가 바뀌면 여기서 즉시 깨진다(조용한 failed 수렴 방지)."""
    import inspect

    from agentcenter.services.fetcher import fetch_url

    params = inspect.signature(fetch_url).parameters
    for name in ("allowlist_hosts", "max_bytes", "timeout"):
        assert name in params, f"fetch_url lost parameter {name}"
    assert hasattr(FetchResult, "data") or "data" in FetchResult.__dataclass_fields__
