"""Read-only per-Skill Radar view: persisted scans, exact duplicates and inventory."""

import json
import re

from .conflict_rules import manifest_of
from .personal_install import license_state
from .radar_install import candidates_json
from .radar_skill_korean import descriptions_for
from .rules import RULE_SET_VERSION
from .scanner import scan_report_matches


def machine_state(store, organization_id, machine_id):
    """Inventory and sources of one machine; load once and share across repositories."""
    if not machine_id:
        return [], []
    return (
        store.list_skills(organization_id, machine_id=machine_id, limit=2000),
        store.list_skill_sources(organization_id, machine_id=machine_id),
    )


_PINNED_COMMIT = re.compile(r"[0-9a-f]{40}")


def integrity_view(store, organization_id, link, version, content_cache):
    """Integrity evidence for one exact Skill version (no network, no execution).

    Verified only when: the Radar link commit is a pinned 40-hex sha, the imported version's
    source_ref is that same commit, and the canonical package content stored under the same
    package_sha256 is attributed to this exact version. Name, summary hash and declared license
    are never evidence. The stored artifact bytes are not re-hashed here."""
    reasons = []
    if not _PINNED_COMMIT.fullmatch(str(link.get("commit_sha") or "")):
        reasons.append("commit_not_pinned")
    if str(version.get("source_ref") or "") != str(link.get("commit_sha") or ""):
        reasons.append("source_ref_mismatch")
    digest = link["package_sha256"]
    if digest not in content_cache:
        content = store.get_skill_content(organization_id, digest)
        origins = (
            store.list_skill_content_origins(organization_id, content["id"]) if content else None
        )
        content_cache[digest] = None if origins is None else {str(o.get("id")) for o in origins}
    origins = content_cache[digest]
    if origins is None:
        reasons.append("content_missing")
    elif str(version["id"]) not in origins:
        reasons.append("content_not_linked")
    return {
        "state": "verified" if not reasons else "unverified",
        "reasons": reasons,
        "basis": "pinned-commit+canonical-package-sha256",
    }


def candidate_cards(store, organization_id, repo, machine_id="", state=None):
    request = store.latest_radar_install_candidates(repo, statuses=("completed",))
    if request is None:
        request = store.latest_radar_install_candidates(repo)
    discovery = candidates_json(request) if request else {"status": "not_requested"}
    commit = discovery.get("commit_sha")
    links = {}
    for link in store.list_skill_review_links(organization_id, radar_repo=repo, limit=2000):
        links.setdefault((link["skill_path"], link["commit_sha"]), []).append(link)
    inventory, sources = state or machine_state(store, organization_id, machine_id)
    by_digest = {}
    by_name = {}
    for row in inventory:
        by_digest.setdefault(row.get("package_sha256"), []).append(row)
        by_name.setdefault(row["name"], []).append(row)
    items = []
    duplicate_cache = {}
    content_cache = {}
    for candidate in discovery.get("candidates", []):
        path = candidate["skill_path"]
        item = {
            **candidate,
            "commit_sha": commit,
            "version_id": None,
            "scan": None,
            "integrity": None,
            "package_sha256": None,
            "duplicates": None,
            "installed": [],
            "conflicts": [],
        }
        for link in links.get((path, commit), ()):
            version = store.get_asset_version(link["asset_version_id"])
            if not version:
                continue
            manifest = manifest_of(version)
            provenance = manifest.get("provenance") or {}
            if provenance.get("selected_skill_path") != path:
                continue
            package = manifest.get("skill_package") or {}
            digest = package.get("package_sha256")
            if not digest or digest != link["package_sha256"]:
                continue
            item.update(
                version_id=version["id"],
                asset_id=version["asset_id"],
                package_sha256=digest,
                license_state=license_state(store, version),
                integrity=integrity_view(store, organization_id, link, version, content_cache),
            )
            reports = store.list_scan_reports(
                organization_id, asset_version_id=version["id"], limit=1
            )
            if reports:
                report = reports[0]
                fresh = scan_report_matches(
                    report, content_hash=version["content_hash"], rule_version=RULE_SET_VERSION
                )
                findings = json.loads(report.get("findings") or "[]")
                # finding_count는 cap 이전 전체 개수(컬럼) — 구버전 행(0)은
                # 잘린 목록 길이로 폴백한다. findings는 여기서 안 쓰지만
                # 구 행 폴백 계산에 필요하다.
                total = int(report.get("finding_count") or 0) or len(findings)
                item["scan"] = {
                    "id": report["id"],
                    "status": report["status"],
                    "risk": report["risk"],
                    "completeness": report["completeness"],
                    "finding_count": total,
                    "findings_truncated": bool(report.get("findings_truncated") or 0),
                    "current": fresh,
                    "created_at": report["created_at"],
                }
            if digest not in duplicate_cache:
                duplicate_cache[digest] = store.find_same_skill_package(organization_id, package)
            others = [r for r in duplicate_cache[digest] if r["id"] != version["id"]]
            item["duplicates"] = {"basis": "exact-package-sha256", "versions": len(others)}
            item["installed"] = [
                {"source_id": r["source_id"], "name": r["name"], "enabled": bool(r["enabled"])}
                for r in by_digest.get(digest, ())
            ]
            item["conflicts"] = [
                r["source_id"]
                for r in by_name.get(candidate["folder_name"], ())
                if r.get("package_sha256") != digest
            ]
            break
        items.append(item)
    described = descriptions_for(
        store,
        organization_id,
        [(i["version_id"], i["package_sha256"]) for i in items if i["version_id"]],
    )
    for item in items:
        item["description_ko"] = described.get(item["version_id"])
    return {
        "repo": repo,
        "discovery": discovery,
        "items": sorted(
            items,
            key=lambda row: (
                not bool(row["installed"]),
                not bool(row["scan"] and row["scan"]["current"]),
                row["folder_name"],
                row["skill_path"],
            ),
        ),
        "inventory_available": bool(
            machine_id and any(r.get("reachable") and r.get("synced_at") for r in sources)
        ),
        "sources": [
            {"id": r["source_id"], "path": r["path"], "reachable": bool(r["reachable"])}
            for r in sources
            if r["source_id"] in {"codex", "claude", "agents"}
        ],
    }


# Medium risk is listed (flagged "caution"); high, critical and unknown stay hidden.
# Installing still needs the personal consent of radar-install-v1 (P2).
PUBLISHABLE_RISKS = ("low", "medium")


def publishable(row):
    scan = row.get("scan") or {}
    return bool(
        row.get("package_sha256")
        and (row.get("integrity") or {}).get("state") == "verified"
        and row.get("duplicates") is not None
        and scan.get("current")
        and scan.get("status") == "completed"
        and scan.get("risk") in PUBLISHABLE_RISKS
        and scan.get("completeness") == "complete"
    )


def skill_cards(store, organization_id, repo, machine_id="", state=None):
    data = candidate_cards(store, organization_id, repo, machine_id, state)
    ready = []
    seen = set()
    for row in data["items"]:
        if not publishable(row) or row["package_sha256"] in seen:
            continue
        seen.add(row["package_sha256"])
        ready.append(row)
    data["candidate_count"] = len(data["items"])
    data["withheld_count"] = data["candidate_count"] - len(ready)
    data["items"] = ready
    return data


def published_lists(store, organization_id, repos, machine_id=""):
    result = {}
    seen = set()
    state = machine_state(store, organization_id, machine_id)  # Load once for all repositories.

    def stars(repo):
        return int((store.radar_repo_latest(repo) or {}).get("stars") or 0)

    # The most starred repository represents an exact package that several repositories share.
    for repo in sorted(set(repos), key=lambda name: (-stars(name), name)):
        data = skill_cards(store, organization_id, repo, machine_id, state)
        rows = []
        for row in data["items"]:
            if row["package_sha256"] not in seen:
                seen.add(row["package_sha256"])
                rows.append(row)
        if rows:
            data["items"] = rows
            result[repo] = data
    states = {}
    for job in store.list_jobs(organization_id, limit=1000):
        if job["kind"] != "radar_publish_prepare":
            continue
        try:
            resource = json.loads(job["resource_id"])
        except (TypeError, ValueError):
            continue
        repo = resource.get("repo")
        if repo in repos and repo not in states:
            states[repo] = job["state"]
    unavailable = 0
    for repo in set(repos):
        discovery = store.latest_radar_install_candidates(repo)
        if (
            discovery
            and discovery["status"] == "failed"
            and not store.latest_radar_install_candidates(repo, statuses=("completed",))
        ):
            unavailable += 1
    return {
        "repos": result,
        "published_count": len(seen),
        "progress": {
            "queued": sum(state == "queued" for state in states.values()),
            "running": sum(state == "running" for state in states.values()),
            "completed": sum(state == "completed" for state in states.values()),
            "unavailable": unavailable,
        },
    }
