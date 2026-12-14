"""Approver-attested evidence intake; no live verification or publication."""

import json
import math
from datetime import UTC, datetime, timedelta

from .conflict_rules import manifest_of
from .skill_evidence import KINDS, POLICY, evidence_states, latest_records
from .skill_package import valid_package_metadata
from .skill_review import ReviewError, subject


def record_evidence(
    store, organization_id: str, asset_id: str, payload: dict, *, actor: str
) -> dict:
    allowed = {
        "version_id",
        "kind",
        "decision",
        "expected_package_sha256",
        "expected_archive_sha256",
        "policy_version",
        "note",
        "expires_at",
        "scan_report_id",
        "link_id",
        "metadata",
    }
    required = {
        "version_id",
        "kind",
        "decision",
        "expected_package_sha256",
        "expected_archive_sha256",
        "policy_version",
        "note",
    }
    if not isinstance(payload, dict) or set(payload) - allowed or required - set(payload):
        raise ReviewError("validation_failed", "invalid evidence fields")
    if not isinstance(payload["version_id"], str) or not payload["version_id"]:
        raise ReviewError("validation_failed", "explicit version_id required")
    _asset, version = subject(store, organization_id, asset_id, payload["version_id"])
    kind, decision = payload["kind"], payload["decision"]
    if kind not in KINDS or decision not in ("approved", "rejected", "needs_review"):
        raise ReviewError("validation_failed", "invalid evidence kind/decision")
    package = manifest_of(version).get("skill_package")
    if (
        not valid_package_metadata(package)
        or payload["expected_package_sha256"] != package["package_sha256"]
        or payload["expected_archive_sha256"] != version.get("content_hash")
        or payload["policy_version"] != POLICY
    ):
        raise ReviewError(
            "version_evidence_mismatch", "evidence hash or policy does not match", 409
        )
    note, metadata = payload["note"], payload.get("metadata", {})
    try:
        valid_text = (
            isinstance(note, str)
            and 1 <= len(note.strip()) <= 1000
            and len(note.encode("utf-8")) <= 4000
            and isinstance(metadata, dict)
            and len(json.dumps(metadata, ensure_ascii=False, allow_nan=False).encode("utf-8"))
            <= 4096
        )
    except (UnicodeError, TypeError, ValueError):
        valid_text = False
    if not valid_text:
        raise ReviewError("validation_failed", "invalid review note/metadata")
    expires_at = ""
    if decision == "approved":
        try:
            expiry = datetime.fromisoformat(payload.get("expires_at", ""))
            if expiry.tzinfo is None or expiry <= datetime.now(UTC):
                raise ValueError("expiry must be future timezone-aware time")
            expires_at = expiry.astimezone(UTC).isoformat()
        except (ValueError, TypeError) as e:
            raise ReviewError("validation_failed", "explicit future expires_at is required") from e
    report_id, link_id = payload.get("scan_report_id", ""), payload.get("link_id", "")
    if (
        not isinstance(report_id, str)
        or not isinstance(link_id, str)
        or max(len(report_id), len(link_id)) > 128
    ):
        raise ReviewError("validation_failed", "invalid evidence reference")
    if report_id:
        referenced = store.get_scan_report(report_id)
        if (
            not referenced
            or referenced.get("organization_id") != organization_id
            or referenced.get("asset_version_id") != version["id"]
        ):
            raise ReviewError("not_found", "inspection reference not found", 404)
    if link_id and not any(
        r["id"] == link_id
        for r in store.list_skill_review_links(organization_id, asset_version_id=version["id"])
    ):
        raise ReviewError("not_found", "source link reference not found", 404)
    if kind == "security" and decision == "approved":
        from .rules import RULE_SET_VERSION
        from .scanner import is_auto_apply_safe, scan_report_matches

        reports = store.list_scan_reports(organization_id, asset_version_id=version["id"], limit=1)
        report = reports[0] if reports else None
        if (
            not report
            or report.get("id") != report_id
            or not is_auto_apply_safe(report)
            or not scan_report_matches(
                report, content_hash=version["content_hash"], rule_version=RULE_SET_VERSION
            )
        ):
            raise ReviewError(
                "inspection_required", "current complete matching low-risk report required", 409
            )
    if kind in ("source", "official", "maintenance", "radar") and decision == "approved":
        links = store.list_skill_review_links(organization_id, asset_version_id=version["id"])
        link = next((r for r in links if r["id"] == link_id), None)
        if not link or link["package_sha256"] != package["package_sha256"]:
            raise ReviewError("source_evidence_required", "bound Radar link required", 409)
        if kind == "official":
            if metadata != {"official": True}:
                raise ReviewError(
                    "validation_failed", "official evidence requires explicit attestation"
                )
        elif kind == "maintenance":
            if set(metadata) != {"maintained"} or type(metadata["maintained"]) is not bool:
                raise ReviewError("validation_failed", "maintenance attestation required")
        elif kind == "radar":
            radar = store.radar_repo_latest(link["radar_repo"])
            score = radar.get("rank_score") if radar else None
            if type(score) not in (int, float) or not math.isfinite(score):
                raise ReviewError("source_evidence_required", "stored Radar rank unavailable", 409)
            metadata = {
                "repo": link["radar_repo"],
                "cache_sha256": radar.get("content_hash"),
                "rank_score": score,
                "collected_date": radar.get("collected_date"),
                "radar_item_id": radar.get("id"),
            }
    if kind == "approval" and decision == "approved":
        from .skill_registration import APPROVAL_MAX_DAYS, APPROVAL_METADATA, evaluate_version

        if metadata != APPROVAL_METADATA:
            raise ReviewError(
                "validation_failed",
                f"approval metadata must be exactly {json.dumps(APPROVAL_METADATA)}",
            )
        if datetime.fromisoformat(expires_at) > datetime.now(UTC) + timedelta(
            days=APPROVAL_MAX_DAYS
        ):
            raise ReviewError(
                "validation_failed", f"approval expires_at must be within {APPROVAL_MAX_DAYS} days"
            )
        if evaluate_version(store, organization_id, version)["registration_state"] not in (
            "review_ready",
            "approved",
        ):
            raise ReviewError(
                "approval_prerequisites_missing",
                "current source, security and license approvals are required first",
                409,
            )
    if kind == "license" and decision == "approved":
        if set(metadata) != {"license", "scope"} or not all(
            isinstance(metadata[k], str) and metadata[k].strip() for k in ("license", "scope")
        ):
            raise ReviewError("validation_failed", "license identifier and reviewed scope required")
    return store.append_skill_evidence(
        organization_id,
        asset_version_id=version["id"],
        kind=kind,
        decision=decision,
        package_sha256=package["package_sha256"],
        archive_sha256=version["content_hash"],
        source_ref=version["source_ref"],
        policy_version=POLICY,
        note=note.strip(),
        created_by=actor,
        scan_report_id=report_id,
        link_id=link_id,
        metadata=metadata,
        expires_at=expires_at,
    )


def recommendation_evidence(store, organization_id: str, version: dict) -> dict:
    records = latest_records(store, organization_id, version["id"])
    states = evidence_states(version, records)
    by_kind = {r["kind"]: r for r in records}
    output = {
        "reviewed_official_source": False,
        "reviewed_maintenance": False,
        "maintenance_evidence_available": False,
        "maintenance_state": "unreviewed",
        "bound_radar_rank_available": False,
        "bound_radar_rank": 0.0,
        "recommendation_evidence": states,
        "fact_verification": "human_attested_not_live_verified",
    }
    for kind in ("official", "maintenance", "radar"):
        if states.get(kind, {}).get("state") != "approved":
            continue
        row = by_kind[kind]
        links = store.list_skill_review_links(organization_id, asset_version_id=version["id"])
        if not any(link["id"] == row["link_id"] for link in links):
            continue
        try:
            metadata = json.loads(row["metadata_json"])
            if not isinstance(metadata, dict):
                continue
        except (TypeError, ValueError):
            continue
        if kind == "official":
            output["reviewed_official_source"] = metadata.get("official") is True
        elif kind == "maintenance":
            output["maintenance_evidence_available"] = True
            output["reviewed_maintenance"] = metadata.get("maintained") is True
            output["maintenance_state"] = (
                "maintained" if metadata.get("maintained") else "not_maintained"
            )
        else:
            radar = store.radar_repo_latest(metadata.get("repo", ""))
            if (
                radar
                and radar.get("content_hash") == metadata.get("cache_sha256")
                and radar.get("id") == metadata.get("radar_item_id")
                and radar.get("rank_score") == metadata.get("rank_score")
            ):
                output["bound_radar_rank_available"] = True
                output["bound_radar_rank"] = metadata["rank_score"]
    return output
