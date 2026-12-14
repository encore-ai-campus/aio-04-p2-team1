"""Version-bound review records; workflow readiness never grants publication."""

import json
from datetime import UTC, datetime

from .conflict_rules import manifest_of

POLICY = "skill-review-policy-v1"
KINDS = ("source", "security", "license", "approval", "official", "maintenance", "radar")


def _meta_of(row: dict, key: str) -> str:
    try:
        metadata = json.loads(row.get("metadata_json") or "{}")
    except (TypeError, ValueError):
        return ""
    return str(metadata.get(key) or "") if isinstance(metadata, dict) else ""


def evidence_states(version: dict, records: list[dict]) -> dict:
    package = manifest_of(version).get("skill_package") or {}
    package = package if isinstance(package, dict) else {}
    output = {}
    for row in records:
        kind = row.get("kind")
        if kind not in KINDS or kind in output:
            continue
        state = row.get("decision", "unknown")
        if (
            row.get("asset_version_id") != version.get("id")
            or row.get("package_sha256") != package.get("package_sha256")
            or row.get("archive_sha256") != version.get("content_hash")
            or row.get("source_ref") != version.get("source_ref")
            or row.get("policy_version") != POLICY
        ):
            state = "stale_binding"
        elif state == "approved":
            try:
                expires = datetime.fromisoformat(row.get("expires_at") or "")
                if expires.tzinfo is None or expires <= datetime.now(UTC):
                    state = "expired"
            except (ValueError, TypeError):
                state = "invalid_expiry"
        output[kind] = {
            "state": state,
            "record_id": row.get("id"),
            "scan_report_id": row.get("scan_report_id"),
            "link_id": row.get("link_id"),
            "created_by": row.get("created_by"),
            "expires_at": row.get("expires_at"),
            "scope": _meta_of(row, "scope"),
            "contract": _meta_of(row, "contract"),
        }
    return output


def latest_records(store, organization_id: str, version_id: str) -> list[dict]:
    return [
        rows[0]
        for kind in KINDS
        if (rows := store.list_skill_evidence(organization_id, version_id, kind=kind, limit=1))
    ]
