"""Radar -> personal local install, stage 1 (pick) — docs/radar-install-v1.json.

An operator asks for the installable Skill folders of a Radar repository. A job pins the
default branch HEAD commit (40 hex) and lists folders that contain a SKILL.md, from the
recursive git tree only (no file bodies are fetched). Results are cached by
(repo, commit_sha). GitHub failures are recorded as ``github_unavailable``; nothing is
guessed and nothing is retried automatically. Nothing here imports, scans or installs.
"""

from __future__ import annotations

import json
import logging
import posixpath
from datetime import UTC, datetime, timedelta
from typing import Any

from ..store.db import Store
from ..workers.jobs import register_handler

logger = logging.getLogger("agentcenter.services.radar_install")

CONTRACT = "radar-install-v1"
CANDIDATES_JOB_KIND = "radar_install_candidates"
MAX_CANDIDATES = 200
REUSE_MINUTES = 10
_ACTIVE = ("queued", "running")
_SKILL_FILE = "SKILL.md"
_UNSAFE_SEGMENTS = frozenset({"", ".", ".."})


class CandidatesError(Exception):
    """Request refused before a job is created; the router maps it to an HTTP error."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def _safe_segment(name: str) -> bool:
    return (
        name not in _UNSAFE_SEGMENTS
        and "/" not in name
        and "\\" not in name
        and ":" not in name
        and not name.startswith(".")
        and len(name) <= 128
        and all(ch.isprintable() for ch in name)
    )


def skill_candidates(repo: str, entries: list[dict[str, Any]]) -> tuple[list[dict[str, str]], bool]:
    """Folders holding a SKILL.md blob, sorted by path. Returns (candidates, capped).

    Root SKILL.md -> skill_path "." and folder_name = repository name. Folders whose name is
    not a single safe path segment are skipped (they could not be installed as one folder).
    """
    found: dict[str, str] = {}
    for e in entries:
        path = e.get("path")
        if e.get("type") != "blob" or not isinstance(path, str):
            continue
        if posixpath.basename(path) != _SKILL_FILE:
            continue
        parent = posixpath.dirname(path)
        if parent and any(seg in _UNSAFE_SEGMENTS for seg in parent.split("/")):
            continue
        folder = posixpath.basename(parent) if parent else repo.split("/", 1)[-1]
        if not _safe_segment(folder):
            continue
        found[parent or "."] = folder
    ordered = sorted(found.items())
    capped = len(ordered) > MAX_CANDIDATES
    return [
        {"skill_path": p, "folder_name": n} for p, n in ordered[:MAX_CANDIDATES]
    ], capped


def _fetch_tree(settings: Any, repo: str) -> tuple[str, list[dict[str, Any]], bool] | None:
    """(commit_sha, tree entries, github_truncated) via the Radar GitHub client; tests patch it."""
    from ..radar.github import GitHubAPI

    github = GitHubAPI(token=str(getattr(settings, "github_token", "") or ""), max_retries=1)
    try:
        sha = github.get_head_commit(repo)
        if sha is None:
            return None
        tree = github.get_tree(repo, sha)
        if tree is None:
            return None
        return sha, tree[0], tree[1]
    finally:
        github.close()


def _recent(iso: Any, minutes: int) -> bool:
    try:
        ts = datetime.fromisoformat(str(iso))
    except ValueError:
        return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return datetime.now(UTC) - ts < timedelta(minutes=minutes)


def enqueue_candidates(
    store: Store, *, organization_id: str, repo: str, requested_by: str
) -> tuple[dict[str, Any], bool]:
    """Return (request row, created). An active request or one completed in the last
    REUSE_MINUTES is returned instead of starting a new GitHub read."""
    if store.radar_repo_latest(repo) is None:
        raise CandidatesError(404, "not_found", "repo not found in Radar")
    active = store.latest_radar_install_candidates(repo, statuses=_ACTIVE)
    if active is not None:
        return active, False
    done = store.latest_radar_install_candidates(repo, statuses=("completed",))
    if done is not None and _recent(done.get("updated_at"), REUSE_MINUTES):
        return done, False
    row, _job = store.create_radar_install_candidates_request(
        repo,
        organization_id=organization_id,
        requested_by=requested_by,
        job_kind=CANDIDATES_JOB_KIND,
    )
    return row, True


def handle_candidates_job(store: Store, settings: Any, job: dict[str, Any]) -> None:
    rid = str(job.get("resource_id") or "")
    row = store.get_radar_install_candidates(rid)
    if row is None:
        raise ValueError(f"radar install candidates request not found: {rid}")
    if row.get("status") not in _ACTIVE:
        return
    store.update_radar_install_candidates(rid, status="running", failure_reason="")
    repo = str(row["repo_full_name"])
    try:
        fetched = _fetch_tree(settings, repo)
    except Exception as e:  # network/parse error: record, never guess, no auto retry
        logger.warning("install candidates fetch failed repo=%s: %s", repo, str(e)[:120])
        fetched = None
    if fetched is None:
        store.update_radar_install_candidates(
            rid, status="failed", failure_reason="github_unavailable"
        )
        return
    sha, entries, github_truncated = fetched
    cached = store.find_radar_install_candidates_by_commit(repo, sha, exclude_id=rid)
    if cached is not None:
        store.update_radar_install_candidates(
            rid,
            status="completed",
            commit_sha=sha,
            candidates_json=cached["candidates_json"],
            truncated=int(cached["truncated"]),
            cache_reused=1,
        )
        return
    candidates, capped = skill_candidates(repo, entries)
    if not candidates:
        store.update_radar_install_candidates(
            rid,
            status="failed",
            commit_sha=sha,
            truncated=int(github_truncated),
            failure_reason="no_skill_md",
        )
        return
    store.update_radar_install_candidates(
        rid,
        status="completed",
        commit_sha=sha,
        candidates_json=json.dumps(candidates, ensure_ascii=False),
        truncated=int(capped or github_truncated),
    )


def candidates_json(row: dict[str, Any]) -> dict[str, Any]:
    """Public view of a request row (no internal ids beyond request/job)."""
    try:
        cands = json.loads(row.get("candidates_json") or "[]")
    except ValueError:
        cands = []
    return {
        "contract": CONTRACT,
        "request_id": row.get("id"),
        "repo": row.get("repo_full_name"),
        "status": row.get("status"),
        "commit_sha": row.get("commit_sha") or None,
        "candidates": cands if isinstance(cands, list) else [],
        "truncated": bool(row.get("truncated")),
        "failure_reason": row.get("failure_reason") or None,
        "cache_reused": bool(row.get("cache_reused")),
        "job_id": row.get("job_id") or None,
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


register_handler(CANDIDATES_JOB_KIND, handle_candidates_job)
