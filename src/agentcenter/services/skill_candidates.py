"""Read-only candidate retrieval and review-only representative recommendations."""

from __future__ import annotations

import hashlib
import math
import re
from typing import Any

from .conflict_rules import is_exact_duplicate, manifest_of
from .rules import RULE_SET_VERSION
from .scanner import is_auto_apply_safe, scan_report_matches
from .similarity import SIMILARITY_THRESHOLD, score_profiles, similarity_profile
from .skill_package import PACKAGE_POLICY, valid_package_metadata
from .skill_registration import evaluate_version
from .skill_search_math import BM25F, CONFIG, cosine, normalize, rankings, tokens

CONTRACT = "skill-candidates-v1"
MAX_ASSETS = 100
MAX_QUERY = 2000
MAX_GROUP = 50
MAX_RESULTS = 20


class CandidateError(ValueError):
    def __init__(self, code: str, message: str, *, status: int = 422):
        self.code, self.status = code, status
        super().__init__(message)


def _owned(store: Any, organization_id: str, version_id: str) -> tuple[dict, dict]:
    if not isinstance(version_id, str) or not 0 < len(version_id) <= 128:
        raise CandidateError("validation_failed", "invalid source version")
    version = store.get_asset_version(version_id)
    asset = store.get_asset(str((version or {}).get("asset_id") or ""))
    if (
        not asset
        or asset.get("organization_id") != organization_id
        or asset.get("asset_type") != "skill"
    ):
        raise CandidateError("not_found", "Skill version not found", status=404)
    return asset, {**version, "manifest": manifest_of(version)}


def _document(asset: dict, version: dict) -> dict:
    manifest = manifest_of(version)
    readme = manifest.get("readme")
    body = readme.get("text", "") if isinstance(readme, dict) else ""
    return {
        "id": version["id"],
        "name": str(asset.get("name") or "")[:200],
        "description": str(manifest.get("description") or "")[:1000],
        "body": str(body)[:2896],
    }


def _package(version: dict) -> dict | None:
    package = manifest_of(version).get("skill_package")
    if valid_package_metadata(package):
        return package
    return None


def exact_content(left: dict, right: dict) -> bool | None:
    a, b = _package(left), _package(right)
    if a is None or b is None:
        return None
    return a["package_sha256"] == b["package_sha256"] and a["files"] == b["files"]


def _profile(asset: dict, version: dict) -> dict:
    # Existing rule weights/threshold are retained; persisted embeddings are not authorized here.
    manifest = manifest_of(version)
    return similarity_profile(
        {
            "manifest": {
                k: str(manifest.get(k) or "")[:1000] for k in ("description", "summary", "purpose")
            }
        },
        {
            key: str(asset.get(key) or "")[:500]
            for key in (
                "name",
                "asset_type",
                "provider",
                "license",
                "upstream_id",
            )
        },
    )


def search_candidates(
    store: Any,
    organization_id: str,
    *,
    query: str = "",
    source_version_id: str = "",
    method: str = "keyword",
    limit: int = 6,
) -> dict:
    if not organization_id:
        raise CandidateError("validation_failed", "organization context required")
    if method not in {"keyword", "semantic", "hybrid"}:
        raise CandidateError("validation_failed", "invalid search method")
    if type(limit) is not int or not 1 <= limit <= MAX_RESULTS:
        raise CandidateError("validation_failed", "limit must be 1..20")
    if not isinstance(query, str) or len(query) > MAX_QUERY:
        raise CandidateError("validation_failed", "query exceeds 2000 characters")
    query = query.strip()
    if bool(query) == bool(source_version_id):
        raise CandidateError("validation_failed", "provide query or source_version_id, exclusively")
    if source_version_id:
        source_asset, source_version = _owned(store, organization_id, source_version_id)
        query_doc = _document(source_asset, source_version)
    else:
        if not tokens(query):
            raise CandidateError("validation_failed", "query must contain searchable terms")
        source_asset, source_version = {"name": query, "asset_type": "skill"}, {"id": "query"}
        query_doc = {"id": "query", "name": query, "description": "", "body": ""}
    base = {
        "contract_version": CONTRACT,
        "method": method,
        "service_catalog_eligible": False,
        "review_required": True,
        "evidence_scope": "stored_asset_metadata",
        "model_execution": False,
        "source_version_id": source_version_id or None,
    }
    if method != "keyword":
        return {
            **base,
            "status": "unavailable",
            "items": [],
            "unavailable_reason": "semantic_adapter_not_connected",
            "fallback_used": False,
            "channels": {
                "keyword": {
                    "status": "available",
                    "algorithm": "BM25F",
                    "tokenizer": CONFIG["tokenizer"],
                },
                "semantic": {"status": "unavailable", "model": None},
            },
        }
    assets = store.list_assets(organization_id, asset_type="skill", limit=MAX_ASSETS + 1)
    truncated = len(assets) > MAX_ASSETS
    assets = assets[:MAX_ASSETS]
    versions = store.latest_asset_versions([a["id"] for a in assets])
    pairs = [
        (a, {**versions[a["id"]], "manifest": manifest_of(versions[a["id"]])})
        for a in assets
        if a["id"] in versions and versions[a["id"]]["id"] != source_version_id
    ]
    docs = [_document(a, v) for a, v in pairs]
    scores = BM25F(docs).scores(query_doc)
    source_profile = _profile(source_asset, source_version)
    items = []
    ordered = sorted(pairs, key=lambda pair: (-scores[pair[1]["id"]], pair[1]["id"]))
    keyword_ranks = {
        v["id"]: i
        for i, (_a, v) in enumerate((pair for pair in ordered if scores[pair[1]["id"]] > 0), 1)
    }
    for asset, version in ordered:
        duplicate = exact_content(source_version, version) if source_version_id else None
        score = scores[version["id"]]
        if score <= 0 and duplicate is not True:
            continue
        rule_score, reasons = score_profiles(source_profile, _profile(asset, version))
        items.append(
            {
                "asset_id": asset["id"],
                "version_id": version["id"],
                "name": str(asset.get("name") or "")[:200],
                "source_ref": str(version.get("source_ref") or "")[:200],
                "channels": {
                    "keyword": {
                        "raw_score": score,
                        "rank": keyword_ranks.get(version["id"]),
                        "algorithm": "BM25F",
                        "model": None,
                    }
                },
                "rule_evidence": {
                    "score": rule_score,
                    "reasons": reasons,
                    "threshold": SIMILARITY_THRESHOLD,
                    "advisory": rule_score >= SIMILARITY_THRESHOLD,
                    "algorithm": "existing-rule-profile-no-embedding-v1",
                },
                "exact_duplicate": duplicate,
                "duplicate_basis": PACKAGE_POLICY if duplicate is not None else "unavailable",
                "legacy_identity_match": is_exact_duplicate(source_version, version)
                if source_version_id
                else None,
                "functional_duplicate": "unverified",
                "service_catalog_eligible": False,
            }
        )
    items.sort(
        key=lambda row: (
            row["exact_duplicate"] is not True,
            -row["channels"]["keyword"]["raw_score"],
            row["version_id"],
        )
    )
    for i, item in enumerate(items[:limit], 1):
        item["rank"] = i
    returned = items[:limit]
    exact_ids = [item["version_id"] for item in returned if item["exact_duplicate"] is True]
    return {
        **base,
        "status": "completed",
        "items": items[:limit],
        "exact_duplicate_group": {
            "version_ids": sorted([source_version_id, *exact_ids]),
            "scope": "returned_candidates_only",
            "group_kind": "exact",
        }
        if source_version_id and exact_ids
        else None,
        "candidate_count": len(items),
        "corpus_assets_examined": len(assets),
        "corpus_truncated": truncated,
        "result_truncated": len(items) > limit,
        "ranking_policy": "exact-content-first-then-bm25f-stable-id-v1",
        "algorithm": {
            "name": "BM25F",
            "version": "track-a-b1-port-v1",
            "config": {k: CONFIG[k] for k in ("tokenizer", "weights", "k1", "b")},
        },
        "limitations": [
            "candidate_retrieval_not_duplicate_decision",
            "latest_versions_only",
            "bounded_inspection_inventory",
            "no_model_or_scanner_execution",
            "stored_hashes_not_rescanned",
        ],
    }


def recommend_representative(
    store: Any,
    organization_id: str,
    version_ids: list[str],
    *,
    group_kind: str = "review",
) -> dict:
    if (
        not organization_id
        or not isinstance(version_ids, list)
        or not 1 <= len(version_ids) <= MAX_GROUP
        or not isinstance(group_kind, str)
        or group_kind not in {"review", "exact"}
    ):
        raise CandidateError("validation_failed", "invalid review group")
    if any(not isinstance(i, str) or not 0 < len(i) <= 128 for i in version_ids):
        raise CandidateError("validation_failed", "invalid version ID")
    if len(set(version_ids)) != len(version_ids):
        raise CandidateError("validation_failed", "duplicate version IDs")
    pairs = [_owned(store, organization_id, i) for i in sorted(version_ids)]
    all_exact = len(pairs) > 1 and all(exact_content(pairs[0][1], v) is True for _a, v in pairs[1:])
    if group_kind == "exact" and not all_exact:
        raise CandidateError(
            "validation_failed", "exact group requires matching package inventories"
        )
    rows = []
    from .skill_governance import recommendation_evidence

    for asset, version in pairs:
        source = store.get_source(str(asset.get("source_id") or ""))
        allowed = bool(
            source and source.get("organization_id") == organization_id and source.get("allowed")
        )
        reports = store.list_scan_reports(organization_id, asset_version_id=version["id"], limit=1)
        report = reports[0] if reports else None
        matching = bool(
            report
            and scan_report_matches(
                report,
                content_hash=str(version.get("content_hash") or ""),
                rule_version=RULE_SET_VERSION,
            )
            and version.get("content_hash")
        )
        low = bool(matching and is_auto_apply_safe(report))
        rows.append(
            {
                "version_id": version["id"],
                "asset_id": asset["id"],
                "source_allowlisted": allowed,
                "matching_complete_low_risk_scan": low,
                "package_identity_available": _package(version) is not None,
                "scan_report_id": report.get("id") if report else None,
                "license_status": "declared" if asset.get("license") else "unknown",
                **recommendation_evidence(store, organization_id, version),
                # v2: derived from current version-bound evidence (2026-12-10 decision).
                **evaluate_version(store, organization_id, version),
            }
        )
    policy = [
        "reviewed_official_source",
        "reviewed_maintenance",
        "bound_radar_rank_available",
        "matching_complete_low_risk_scan",
        "source_allowlisted",
        "package_identity_available",
    ]
    rows.sort(
        key=lambda r: (
            -int(r["reviewed_official_source"]),
            -int(r["reviewed_maintenance"]),
            -int(r["bound_radar_rank_available"]),
            -r["bound_radar_rank"],
            *(-int(r[k]) for k in policy[3:]),
            r["version_id"],
        )
    )
    return {
        "contract_version": CONTRACT,
        "status": "completed",
        "group_kind": group_kind,
        "group_fingerprint": hashlib.sha256("\n".join(sorted(version_ids)).encode()).hexdigest(),
        "exact_content_group": all_exact,
        "functional_duplicate": "unverified",
        "recommended_version_id": rows[0]["version_id"],
        "members": rows,
        "selection_policy": "inspection-representative-v2",
        "selection_priority": policy[:3]
        + ["bound_radar_rank"]
        + policy[3:]
        + ["stable_version_id"],
        "unavailable_criteria": [
            *(
                []
                if any(r["reviewed_official_source"] for r in rows)
                else ["verified_official_source"]
            ),
            *(
                []
                if any(r["maintenance_evidence_available"] for r in rows)
                else ["verified_maintenance"]
            ),
            *([] if any(r["bound_radar_rank_available"] for r in rows) else ["bound_radar_rank"]),
        ],
        "selection_reasons": [key for key in policy if rows[0][key]]
        + ["stable_version_id_tiebreak"],
        "review_required": True,
        "service_catalog_eligible": False,
        "service_representative_version_id": None,
        "automatic_actions": [],
        "limitations": [
            "allowlist_is_not_official_source_or_license_approval",
            "existing_scan_metadata_is_not_service_approval",
        ],
    }


def vector_scores(query: dict, candidates: dict[str, dict]) -> dict[str, float]:
    """Pure future-adapter math, fixture-tested; not wired to DB/model endpoints."""

    def validated(item: dict) -> list[float]:
        dimension = item.get("dimension")
        vector = item.get("vector")
        if (
            not isinstance(item.get("model"), str)
            or not item["model"]
            or type(dimension) is not int
            or not 1 <= dimension <= 4096
            or not re.fullmatch(r"[0-9a-f]{64}", str(item.get("input_hash") or ""))
            or not isinstance(vector, list)
            or len(vector) != dimension
        ):
            raise CandidateError("invalid_embedding", "invalid model/dimension/input hash")
        try:
            return normalize(vector)
        except (TypeError, ValueError, OverflowError) as e:
            raise CandidateError("invalid_embedding", "invalid vector") from e

    if len(candidates) > MAX_ASSETS:
        raise CandidateError("validation_failed", "too many vectors")
    left = validated(query)
    output = {}
    for key, candidate in candidates.items():
        right = validated(candidate)
        if candidate["model"] != query["model"] or candidate["dimension"] != query["dimension"]:
            raise CandidateError("embedding_mismatch", "embedding model or dimension mismatch")
        output[key] = cosine(left, right)
    return output


def fuse_scores(lexical: dict, semantic: dict, allowed: set[str]) -> dict:
    """Preserve original channel scores and ranks; never add incomparable raw scores."""
    if any(
        type(v) not in (int, float) or not math.isfinite(v)
        for scores in (lexical, semantic)
        for v in scores.values()
    ):
        raise CandidateError("invalid_score", "non-finite search score")
    return rankings(lexical, semantic, allowed)
