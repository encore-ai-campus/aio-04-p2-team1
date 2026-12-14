"""Version-bound inspection workflow. No collection, inference or publication."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

from . import korean_content, skill_candidates
from .conflict_rules import manifest_of
from .extractor import ExtractionError, _check_relpath
from .skill_package import valid_package_metadata
from .skill_registration import registration_status


class ReviewError(ValueError):
    def __init__(self, code: str, message: str, status: int = 422):
        self.code, self.status = code, status
        super().__init__(message)


def subject(
    store: Any, organization_id: str, asset_id: str, version_id: str = ""
) -> tuple[dict, dict]:
    if not organization_id or not isinstance(asset_id, str) or not 0 < len(asset_id) <= 128:
        raise ReviewError("validation_failed", "invalid Skill identifier")
    if not isinstance(version_id, str) or len(version_id) > 128:
        raise ReviewError("validation_failed", "invalid version identifier")
    asset = store.get_asset(asset_id)
    if (
        not asset
        or asset.get("organization_id") != organization_id
        or asset.get("asset_type") != "skill"
    ):
        raise ReviewError("not_found", "Skill not found", 404)
    version = (
        store.get_asset_version(version_id)
        if version_id
        else store.latest_asset_versions([asset_id]).get(asset_id)
    )
    if not version or version.get("asset_id") != asset_id:
        raise ReviewError("not_found", "Skill version not found", 404)
    return asset, version


def _pinned_origin(url: Any, repo: str, commit: str) -> bool:
    if not isinstance(url, str) or len(url) > 4096:
        return False
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.username
            or parsed.password
            or parsed.port
            or "%" in parsed.path
            or "\\" in parsed.path
        ):
            return False
        parts = parsed.path.strip("/").split("/")
        if parsed.hostname == "api.github.com" and parts[:1] == ["repos"]:
            parts = parts[1:]
        elif parsed.hostname not in {"github.com", "codeload.github.com"}:
            return False
        if "/".join(parts[:2]).casefold() != repo.casefold():
            return False
        tail = parts[2:]
        prefix = {
            "github.com": {"archive"},
            "codeload.github.com": {"zip", "tar.gz"},
            "api.github.com": {"zipball", "tarball"},
        }[parsed.hostname]
        return (
            len(tail) == 2
            and tail[0] in prefix
            and tail[1].removesuffix(".tar.gz").removesuffix(".zip").lower() == commit
        )
    except ValueError:
        return False


def link_radar_version(
    store: Any, organization_id: str, asset_id: str, payload: Any, *, created_by: str
) -> dict:
    expected = {"version_id", "repo", "skill_path", "commit_sha", "package_sha256"}
    if not isinstance(payload, dict) or set(payload) != expected:
        raise ReviewError("validation_failed", "invalid link request fields")
    if not isinstance(payload["version_id"], str) or not payload["version_id"]:
        raise ReviewError("validation_failed", "explicit version_id is required")
    _asset, version = subject(store, organization_id, asset_id, payload["version_id"])
    repo, path, commit, digest = (
        payload[k] for k in ("repo", "skill_path", "commit_sha", "package_sha256")
    )
    if (
        not isinstance(repo, str)
        or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", repo
        )
        or not isinstance(commit, str)
        or not re.fullmatch(r"[0-9a-f]{40}", commit)
        or not isinstance(digest, str)
        or not re.fullmatch(r"[0-9a-f]{64}", digest)
        or not isinstance(path, str)
        or not 0 < len(path) <= 512
    ):
        raise ReviewError("validation_failed", "invalid repo/path/commit/hash")
    try:
        if path != "." and _check_relpath(path, max_depth=32) != path:
            raise ValueError("noncanonical path")
        if path != ".":
            for part in path.split("/"):
                _check_relpath(part, max_depth=1)
                if ":" in part or part.endswith((".", " ")) or any(ord(c) < 32 for c in part):
                    raise ValueError("unsafe path")
    except (ValueError, ExtractionError) as e:
        raise ReviewError("validation_failed", "unsafe Skill path") from e
    radar = store.radar_repo_latest(repo)
    if radar is None:
        raise ReviewError("not_found", "repo not found in Radar", 404)
    manifest = manifest_of(version)
    package, provenance = manifest.get("skill_package"), manifest.get("provenance")
    if (
        not valid_package_metadata(package)
        or package["package_sha256"] != digest
        or str(version.get("source_ref") or "").lower() != commit
    ):
        raise ReviewError(
            "version_evidence_mismatch", "stored package/ref does not match link request", 409
        )
    if (
        not isinstance(provenance, dict)
        or provenance.get("archive_sha256") != version.get("content_hash")
        or str(provenance.get("source_ref") or "").lower() != commit
        or not any(
            _pinned_origin(provenance.get(k), repo, commit) for k in ("source_url", "final_url")
        )
    ):
        raise ReviewError(
            "source_evidence_required", "pinned GitHub URL provenance is required", 409
        )
    if provenance.get("selected_skill_path") not in (None, path):
        raise ReviewError("version_evidence_mismatch", "selected import path differs", 409)
    link = store.create_skill_review_link(
        organization_id,
        asset_version_id=version["id"],
        radar_repo=repo,
        skill_path=path,
        commit_sha=commit,
        package_sha256=digest,
        radar_cache_sha256=str(radar.get("content_hash") or ""),
        created_by=created_by,
    )
    return {"link": public_link(link, version), **registration_status(version, source_link=link)}


def public_link(row: dict, version: dict | None = None) -> dict:
    provenance = manifest_of(version or {}).get("provenance") or {}
    selected = (
        isinstance(provenance, dict)
        and provenance.get("selection_policy") == "explicit-subpath-v1"
        and provenance.get("selected_skill_path") == row.get("skill_path")
    )
    return {
        **row,
        "association_status": "operator_linked_not_live_verified",
        "skill_path_status": "selected_from_import" if selected else "operator_asserted",
        "service_catalog_eligible": False,
    }


def version_review(
    store: Any,
    organization_id: str,
    asset_id: str,
    *,
    version_id: str = "",
    method: str = "keyword",
    limit: int = 6,
) -> dict:
    asset, version = subject(store, organization_id, asset_id, version_id)
    links = store.list_skill_review_links(organization_id, asset_version_id=version["id"], limit=21)
    reports = store.list_scan_reports(organization_id, asset_version_id=version["id"], limit=20)
    candidates = skill_candidates.search_candidates(
        store,
        organization_id,
        source_version_id=version["id"],
        method=method,
        limit=limit,
    )
    group = candidates.get("exact_duplicate_group")
    representative = (
        skill_candidates.recommend_representative(
            store,
            organization_id,
            group["version_ids"],
            group_kind="exact",
        )
        if group
        else {
            "status": "explicit_review_group_required",
            "recommended_version_id": None,
            "service_representative_version_id": None,
            "service_catalog_eligible": False,
        }
    )
    from .skill_evidence import latest_records

    records = latest_records(store, organization_id, version["id"])
    content = store.skill_content_for_version(organization_id, version["id"])
    return {
        "contract_version": "skill-review-v1",
        "asset_id": asset["id"],
        "asset_version_id": version["id"],
        "source_ref": version.get("source_ref"),
        "archive_sha256": version.get("content_hash"),
        "package": manifest_of(version).get("skill_package"),
        "radar_links": [public_link(r, version) for r in links[:20]],
        "canonical_content": {
            k: content[k] for k in ("id", "package_sha256", "policy", "artifact_ref_id")
        }
        if content
        else None,
        "evidence_history": store.list_skill_evidence(organization_id, version["id"], limit=50),
        "links_truncated": len(links) > 20,
        "scan_history": [
            {
                k: r.get(k)
                for k in (
                    "id",
                    "asset_version_id",
                    "content_hash",
                    "rule_version",
                    "status",
                    "risk",
                    "completeness",
                )
            }
            for r in reports
        ],
        "candidates": candidates,
        "representative": representative,
        "korean_content": korean_content.get_asset_content(
            store, organization_id, asset_id, version["id"]
        ),
        **registration_status(
            version,
            scan_report=reports[0] if reports else None,
            source_link=links[0] if links else None,
            evidence_records=records,
        ),
    }
