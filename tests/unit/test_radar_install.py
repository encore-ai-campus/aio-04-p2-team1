"""Radar -> personal install, stage 1 pick (docs/radar-install-v1.json).

GitHub is monkeypatched: no network. Candidates are pinned to a 40-hex commit, come from
SKILL.md blobs in the tree only, are cached by (repo, commit_sha), and GitHub failures are
recorded (never guessed, no automatic retry).
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from radar_gate_helpers import connect_seeded
from test_local_skills import _cookie, _seed

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.services import radar_install as ri
from agentcenter.store.db import Store

URL = "/api/v1/radar/install-candidates"
REPO = "demo/skills-pack"
SHA = "a" * 40
TREE = [
    {"path": "README.md", "type": "blob"},
    {"path": "skills/table", "type": "tree"},
    {"path": "skills/table/SKILL.md", "type": "blob"},
    {"path": "skills/table/run.sh", "type": "blob"},
    {"path": "skills/.hidden/SKILL.md", "type": "blob"},
    {"path": "docs/SKILL.md.bak", "type": "blob"},
    {"path": "other/SKILL.md", "type": "tree"},
    {"path": "lint/SKILL.md", "type": "blob"},
]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    db = tmp_path / "ri.db"
    store = Store(db)
    settings = Settings(mode="debug", db_path=db)
    calls: list[str] = []

    def fake_fetch(_settings, repo):
        calls.append(repo)
        return SHA, TREE, False

    monkeypatch.setattr(ri, "_fetch_tree", fake_fetch)
    yield store, create_app(settings=settings, store=store), settings, calls
    store.close()


def _radar(store: Store, repo: str = REPO) -> None:
    snap = store.save_radar_snapshot("claude", "2026-12-11", {})
    store.add_radar_item(snap, {"repo_full_name": repo, "rank": 1, "description": "demo"})


def _run(store: Store, settings: Settings, request_id: str) -> None:
    row = store.get_radar_install_candidates(request_id)
    job = store.get_job(row["job_id"])
    assert job is not None
    ri.handle_candidates_job(store, settings, job)


def test_skill_candidates_only_skill_md_blobs_with_safe_folder():
    cands, capped = ri.skill_candidates(REPO, TREE)
    assert cands == [
        {"skill_path": "lint", "folder_name": "lint"},
        {"skill_path": "skills/table", "folder_name": "table"},
    ]
    assert capped is False
    root, _ = ri.skill_candidates(REPO, [{"path": "SKILL.md", "type": "blob"}])
    assert root == [{"skill_path": ".", "folder_name": "skills-pack"}]
    many = [{"path": f"s{i:03d}/SKILL.md", "type": "blob"} for i in range(ri.MAX_CANDIDATES + 5)]
    capped_list, capped = ri.skill_candidates(REPO, many)
    assert len(capped_list) == ri.MAX_CANDIDATES and capped is True


def test_unsafe_parent_segments_are_skipped():
    out, _ = ri.skill_candidates(REPO, [{"path": "a/../b/SKILL.md", "type": "blob"}])
    assert out == []


def test_candidates_flow_roles_reuse_and_cache(env):
    store, app, settings, calls = env
    _oid, _mid, _cid, _cred, op, vw = _seed(store)
    connect_seeded(store, _oid)
    _radar(store)
    with TestClient(app) as c:
        assert c.post(URL, json={"repo": REPO}, headers=_cookie(vw)).status_code == 403
        assert c.post(URL, json={"repo": "bad"}, headers=_cookie(op)).status_code == 422
        assert c.post(URL, json={"repo": "no/such"}, headers=_cookie(op)).status_code == 404
        first = c.post(URL, json={"repo": REPO}, headers=_cookie(op))
        assert first.status_code == 202, first.text
        rid = first.json()["request"]["request_id"]
        assert first.json()["request"]["status"] == "queued"
        again = c.post(URL, json={"repo": REPO}, headers=_cookie(op))
        assert again.status_code == 200 and again.json()["request"]["request_id"] == rid
        assert calls == []  # no GitHub read on request or page render

        _run(store, settings, rid)
        data = c.get(URL, params={"repo": REPO}, headers=_cookie(vw)).json()
        assert data["status"] == "completed"
        assert data["commit_sha"] == SHA
        assert [x["folder_name"] for x in data["candidates"]] == ["lint", "table"]
        assert data["truncated"] is False and data["cache_reused"] is False
        # Completed recently: reused, no new job.
        reuse = c.post(URL, json={"repo": REPO}, headers=_cookie(op))
        assert reuse.status_code == 200 and reuse.json()["request"]["request_id"] == rid
        assert len(calls) == 1

        # A later request on the same commit reuses the stored list.
        store.update_radar_install_candidates(rid, status="completed")
        store._conn.execute(
            "UPDATE radar_install_candidates SET updated_at='2000-01-01T00:00:00+00:00'"
        )
        store._conn.commit()
        second = c.post(URL, json={"repo": REPO}, headers=_cookie(op))
        assert second.status_code == 202
        rid2 = second.json()["request"]["request_id"]
        _run(store, settings, rid2)
        cached = c.get(URL, params={"repo": REPO}, headers=_cookie(vw)).json()
        assert cached["request_id"] == rid2 and cached["cache_reused"] is True
        assert cached["candidates"] == data["candidates"]
        assert c.get(URL, params={"repo": "x/y"}, headers=_cookie(vw)).status_code == 404


def test_github_failure_and_no_skill_md_are_recorded_not_guessed(env, monkeypatch):
    store, app, settings, _calls = env
    _oid, _mid, _cid, _cred, op, vw = _seed(store)
    connect_seeded(store, _oid)
    _radar(store)
    monkeypatch.setattr(ri, "_fetch_tree", lambda _s, _r: None)
    with TestClient(app) as c:
        rid = c.post(URL, json={"repo": REPO}, headers=_cookie(op)).json()["request"]["request_id"]
        _run(store, settings, rid)
        data = c.get(URL, params={"repo": REPO}, headers=_cookie(vw)).json()
        assert data["status"] == "failed" and data["failure_reason"] == "github_unavailable"
        assert data["commit_sha"] is None and data["candidates"] == []

        def boom(_s, _r):
            raise RuntimeError("network down")

        monkeypatch.setattr(ri, "_fetch_tree", boom)
        rid = c.post(URL, json={"repo": REPO}, headers=_cookie(op)).json()["request"]["request_id"]
        _run(store, settings, rid)  # recorded, not raised (no automatic job retry)
        assert store.get_radar_install_candidates(rid)["failure_reason"] == "github_unavailable"

        monkeypatch.setattr(
            ri, "_fetch_tree", lambda _s, _r: (SHA, [{"path": "README.md", "type": "blob"}], False)
        )
        rid = c.post(URL, json={"repo": REPO}, headers=_cookie(op)).json()["request"]["request_id"]
        _run(store, settings, rid)
        data = c.get(URL, params={"repo": REPO}, headers=_cookie(vw)).json()
        assert data["status"] == "failed" and data["failure_reason"] == "no_skill_md"
        assert data["commit_sha"] == SHA
