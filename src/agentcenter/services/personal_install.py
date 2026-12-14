"""Radar -> personal local install, stage 4 (personal consent) — docs/radar-install-v1.json.

A member of the organization consents to install one imported Skill version into one Skill
source of one machine in that organization. Since skill-ops-authz-v2 (2026-12-14) membership
— not machine ownership — gates mutation: any member may consent for any machine in the
org. The consent replaces administrator approval for this path only; it is not
an approval ledger entry, writes no skill_evidence and never makes a version
service_catalog_eligible. Checks (fail closed):

- server switch AGENTCENTER_PERSONAL_SKILL_INSTALL (default off)
- requester is a user session in the machine's organization (P1)
- source is a reachable source of that machine and in the allowed set (R3)
- latest scan report of the version is completed and matches content_hash + RULE_SET_VERSION;
  failed/timed_out/pending/stale -> blocked; risk high/critical/unknown -> blocked (P2)
- unknown license needs explicit acknowledgment (P3)
- request values (scan_report_id, risk, license_state) equal current server values (CAS)

A consent is valid for 24 hours and single use (bound to one operation in stage 5).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from ..store.db import Store
from .conflict_rules import manifest_of
from .operations.common import OperationError
from .rules import RULE_SET_VERSION
from .scanner import scan_report_matches

CONTRACT = "radar-install-v1"
ALLOWED_SOURCES = frozenset({"codex", "claude", "agents"})
BLOCKED_RISKS = frozenset({"high", "critical", "unknown"})
FAILED_SCAN = frozenset({"failed", "timed_out"})
CONSENT_TTL = timedelta(hours=24)
UNKNOWN_LICENSES = frozenset({"", "unverified", "unknown", "noassertion", "none", "other"})


class ConsentError(Exception):
    def __init__(
        self, status: int, code: str, message: str, details: dict[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.status, self.code, self.details = status, code, details or {}


def enabled(settings: Any) -> bool:
    return bool(getattr(settings, "personal_skill_install", False))


def license_state(store: Store, version: dict[str, Any]) -> str:
    """Declared license (manifest first, then asset row) or 'unknown'. Never an approval."""
    value = str(manifest_of(version).get("license") or "").strip()
    if value.lower() in UNKNOWN_LICENSES:
        asset = store.get_asset(str(version.get("asset_id") or "")) or {}
        value = str(asset.get("license") or "").strip()
    return "unknown" if value.lower() in UNKNOWN_LICENSES else value


def package_sha256(version: dict[str, Any]) -> str:
    package = manifest_of(version).get("skill_package")
    value = package.get("package_sha256") if isinstance(package, dict) else None
    return value if isinstance(value, str) else ""


def planned_folder_name(store: Store, version: dict[str, Any]) -> str:
    """Install folder: basename of the selected Skill path (same rule as package delivery)."""
    from .skill_registration import _INSTALL_NAME_RE

    provenance = manifest_of(version).get("provenance")
    selected = ""
    if isinstance(provenance, dict):
        selected = str(provenance.get("selected_skill_path") or "").rstrip("/").rsplit("/", 1)[-1]
    if not selected:
        asset = store.get_asset(str(version.get("asset_id") or "")) or {}
        selected = str(asset.get("name") or "")
    if not _INSTALL_NAME_RE.fullmatch(selected) or selected.endswith("."):
        return ""
    return selected


def _now() -> datetime:
    return datetime.now(UTC)


def review_state(store: Store, organization_id: str, version_id: str) -> dict[str, Any]:
    """Current server values the consent must match (also shown on the consent screen)."""
    version = store.get_asset_version(version_id)
    asset = store.get_asset(str((version or {}).get("asset_id") or "")) if version else None
    if (
        not version
        or not asset
        or str(asset.get("organization_id") or "") != organization_id
    ):
        raise ConsentError(404, "not_found", "asset version not found")
    if str(asset.get("asset_type") or "").lower() != "skill":
        raise ConsentError(409, "not_a_skill", "asset version is not a Skill")
    digest = package_sha256(version)
    if not digest:
        raise ConsentError(409, "package_unavailable", "version has no Skill package digest")
    reports = store.list_scan_reports(organization_id, asset_version_id=version_id, limit=1)
    report = reports[0] if reports else None
    folder = planned_folder_name(store, version)
    if not folder:
        raise ConsentError(409, "invalid_skill_name", "no safe Skill folder name")
    return {
        "version": version,
        "planned_folder_name": folder,
        "package_sha256": digest,
        "report": report,
        "license_state": license_state(store, version),
    }


def _check_scan(state: dict[str, Any]) -> dict[str, Any]:
    report = state["report"]
    if report is None:
        raise ConsentError(409, "scan_required", "no static scan for this version")
    status = str(report.get("status") or "")
    if status in FAILED_SCAN:
        raise ConsentError(409, "scan_failed", "static scan failed; install is blocked",
                           {"scan_report_id": report.get("id"), "scan_status": status})
    if status != "completed":
        raise ConsentError(409, "scan_pending", "static scan has not completed",
                           {"scan_report_id": report.get("id"), "scan_status": status})
    if not scan_report_matches(
        report,
        content_hash=str(state["version"].get("content_hash") or ""),
        rule_version=RULE_SET_VERSION,
    ):
        raise ConsentError(409, "scan_stale", "scan does not match current content or rules",
                           {"scan_report_id": report.get("id")})
    risk = str(report.get("risk") or "unknown")
    if risk in BLOCKED_RISKS:
        raise ConsentError(409, "risk_blocked", "scan risk blocks personal install",
                           {"scan_report_id": report.get("id"), "risk": risk})
    return report


def create_consent(
    store: Store,
    settings: Any,
    *,
    organization_id: str,
    user_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    if not enabled(settings):
        raise ConsentError(403, "personal_install_disabled", "personal install is not enabled")
    if not user_id:
        raise ConsentError(403, "user_session_required", "a signed-in user must consent")
    version_id = payload.get("asset_version_id")
    machine_id = payload.get("machine_id")
    source_id = payload.get("skill_source_id")
    consent = payload.get("consent")
    for field, value in (("asset_version_id", version_id), ("machine_id", machine_id),
                         ("skill_source_id", source_id)):
        if not isinstance(value, str) or not value or len(value) > 200:
            raise ConsentError(422, "validation_failed", f"{field} is required", {"field": field})
    if not isinstance(consent, dict) or consent.get("acknowledged") is not True:
        raise ConsentError(422, "consent_required", "explicit acknowledgment is required",
                           {"field": "consent.acknowledged"})

    machine = store.get_machine(str(machine_id))
    if not machine or str(machine.get("organization_id") or "") != organization_id:
        raise ConsentError(404, "not_found", "machine not found")
    if source_id not in ALLOWED_SOURCES:
        raise ConsentError(422, "source_not_allowed", "source is not an allowed install target",
                           {"allowed": sorted(ALLOWED_SOURCES)})
    sources = store.list_skill_sources(organization_id, machine_id=str(machine_id))
    if not any(s.get("source_id") == source_id and int(s.get("reachable") or 0)
               for s in sources):
        raise ConsentError(409, "source_unavailable", "source is not reachable on this machine")

    state = review_state(store, organization_id, str(version_id))
    report = _check_scan(state)
    current = {
        "scan_report_id": str(report.get("id") or ""),
        "risk": str(report.get("risk") or ""),
        "license_state": state["license_state"],
    }
    if any(consent.get(k) != v for k, v in current.items()):
        raise ConsentError(409, "consent_stale", "consent does not match current review state",
                           {"current": current})
    if state["license_state"] == "unknown" and consent.get("license_acknowledged") is not True:
        raise ConsentError(422, "license_ack_required",
                           "unknown license needs explicit acknowledgment",
                           {"field": "consent.license_acknowledged"})

    now = _now()
    return store.create_personal_install_consent(
        organization_id=organization_id,
        user_id=user_id,
        machine_id=machine_id,
        skill_source_id=source_id,
        planned_folder_name=state["planned_folder_name"],
        asset_version_id=version_id,
        package_sha256=state["package_sha256"],
        scan_report_id=current["scan_report_id"],
        risk=current["risk"],
        completeness=str(report.get("completeness") or "unknown"),
        license_state=current["license_state"],
        acknowledged_at=now.isoformat(),
        expires_at=(now + CONSENT_TTL).isoformat(),
    )


def consent_state(row: dict[str, Any]) -> str:
    if row.get("operation_id"):
        return "used"
    try:
        expires = datetime.fromisoformat(str(row.get("expires_at")))
    except ValueError:
        return "expired"
    return "valid" if _now() < expires else "expired"


def consent_json(row: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "id", "machine_id", "skill_source_id", "planned_folder_name", "asset_version_id",
        "package_sha256",
        "scan_report_id", "risk", "completeness", "license_state", "acknowledged_at",
        "expires_at", "created_at",
    )
    out: dict[str, Any] = {k: row.get(k) for k in keys}
    out["contract"] = CONTRACT
    out["operation_id"] = row.get("operation_id") or None
    out["state"] = consent_state(row)
    out["basis"] = "personal_install"
    out["service_catalog_eligible"] = False
    return out


# ------------------------------------------------------------ stage 5: install plan


def _parse_ts(value: Any) -> datetime | None:
    try:
        ts = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def _latest_snapshot(store: Store, organization_id: str, machine_id: str) -> dict[str, Any]:
    rows = store.list_inventory_snapshots(organization_id, machine_id=machine_id, limit=1)
    if not rows:
        raise ConsentError(409, "inventory_snapshot_missing",
                           "machine has no inventory snapshot yet")
    return rows[0]


def _recheck(store: Store, organization_id: str, consent: dict[str, Any]) -> None:
    """Re-derive org boundary, source, scan and digest against the consent (fail closed)."""
    machine = store.get_machine(str(consent.get("machine_id") or "")) or {}
    if str(machine.get("organization_id") or "") != organization_id:
        raise ConsentError(403, "machine_out_of_scope", "machine is outside the organization")
    state = review_state(store, organization_id, str(consent.get("asset_version_id") or ""))
    report = _check_scan(state)
    current = {
        "scan_report_id": str(report.get("id") or ""),
        "risk": str(report.get("risk") or ""),
        "license_state": state["license_state"],
        "package_sha256": state["package_sha256"],
        "planned_folder_name": state["planned_folder_name"],
    }
    if any(str(consent.get(k) or "") != v for k, v in current.items()):
        raise ConsentError(409, "consent_stale", "review state changed since consent",
                           {"current": current})


def start_install(
    store: Store,
    settings: Any,
    *,
    organization_id: str,
    user_id: str,
    consent_id: str,
) -> dict[str, Any]:
    """Consent -> install operation (awaiting_approval) + approval row recorded from consent.

    The approval row is the ordinary apply approval bound to this operation's plan_hash and
    version; scope_snapshot carries basis=personal_install and consent_id. Apply stays an
    explicit user call on POST /operations/{id}/apply.
    """
    from .approvals import build_scope_snapshot
    from .operations.plan import create_operation
    from .operations.scan_policy import _capability_verified

    if not enabled(settings):
        raise ConsentError(403, "personal_install_disabled", "personal install is not enabled")
    consent = store.get_personal_install_consent(consent_id)
    if consent is None or consent.get("organization_id") != organization_id:
        raise ConsentError(404, "not_found", "consent not found")
    if not user_id or consent.get("user_id") != user_id:
        raise ConsentError(403, "not_consenting_user", "only the consenting user can install")
    state = consent_state(consent)
    if state != "valid":
        raise ConsentError(409, f"consent_{state}", f"consent is {state}")
    _recheck(store, organization_id, consent)

    machine_id = str(consent["machine_id"])
    source_id = str(consent["skill_source_id"])
    if not any(s.get("source_id") == source_id and int(s.get("reachable") or 0)
               for s in store.list_skill_sources(organization_id, machine_id=machine_id)):
        raise ConsentError(409, "source_unavailable", "source is not reachable on this machine")
    folder = str(consent["planned_folder_name"])
    if store.find_inventory_skills(organization_id, machine_id, source_id, folder):
        raise ConsentError(409, "target_exists", "a Skill with this name is already installed",
                           {"planned_folder_name": folder, "skill_source_id": source_id})
    if not _capability_verified(store, organization_id, "install"):
        raise ConsentError(409, "unsupported_capability", "install capability is not verified")
    snapshot = _latest_snapshot(store, organization_id, machine_id)

    actor = f"user:{user_id}"
    with store.tx():
        try:
            created = create_operation(
                store,
                organization_id=organization_id,
                action="install",
                asset_version_id=str(consent["asset_version_id"]),
                expected_snapshot_id=str(snapshot["id"]),
                targets=[{
                    "machine_id": machine_id,
                    "client_id": str(snapshot.get("client_id") or ""),
                    "scope": "user",
                }],
                created_by=actor,
            )
        except OperationError as error:
            # e.g. the snapshot's client was removed or belongs to another machine.
            raise ConsentError(409, "operation_plan_failed", str(error) or error.reason) from error
        op = created["operation"]
        if not store.consume_personal_install_consent(consent_id, str(op["id"])):
            raise ConsentError(409, "consent_used", "consent was already used")
        for status in ("scanning", "awaiting_approval"):
            updated = store.update_change_operation_status(
                str(op["id"]), expected_version=int(op.get("version") or 0), status=status
            )
            if updated is None:
                raise ConsentError(409, "version_conflict", "operation changed concurrently")
            op = updated
        scope = build_scope_snapshot(store, op, created["targets"])
        scope.update(basis="personal_install", consent_id=consent_id,
                     skill_source_id=source_id, planned_folder_name=folder)
        approval = store.create_approval(
            organization_id=organization_id,
            operation_id=str(op["id"]),
            purpose="apply",
            plan_hash=str(op.get("plan_hash") or ""),
            expected_version=int(op.get("version") or 0),
            requested_by=actor,
            expires_at=str(consent["expires_at"]),
            scope_snapshot=scope,
        )
        approval = store.update_approval_decision(
            str(approval["id"]), decision="approved", decided_by=actor,
            expected_decision="pending",
        )
        if approval is None:
            raise ConsentError(409, "approval_conflict", "approval changed concurrently")
    return {"operation": op, "approval": approval, "targets": created["targets"]}


def consent_for_operation(
    store: Store, organization_id: str, op: dict[str, Any]
) -> dict[str, Any] | None:
    """Valid personal consent authorizing this install operation, else None (fail closed).

    Bound to (user, machine, version digest) and re-derived on every call: org scope, scan and
    digest must still match; the operation must target exactly the consent's machine."""
    try:
        return _consent_for_operation(store, organization_id, op)
    except Exception:  # noqa: BLE001 — authorization cannot be verified -> fail closed
        return None


def _consent_for_operation(
    store: Store, organization_id: str, op: dict[str, Any]
) -> dict[str, Any] | None:
    consent = store.personal_install_consent_for_operation(
        organization_id, str(op.get("id") or "")
    )
    if consent is None or str(op.get("action") or "") != "install":
        return None
    if str(op.get("created_by") or "") != f"user:{consent.get('user_id')}":
        return None
    if str(op.get("asset_version_id") or "") != str(consent.get("asset_version_id") or ""):
        return None
    expires = _parse_ts(consent.get("expires_at"))
    if expires is None or _now() >= expires:
        return None
    targets = store.list_operation_targets(
        organization_id, operation_id=str(op.get("id") or ""), limit=5
    )
    if len(targets) != 1 or str(targets[0].get("machine_id") or "") != consent.get("machine_id"):
        return None
    try:
        _recheck(store, organization_id, consent)
    except ConsentError:
        return None
    return consent


# ------------------------------------------------------------ stage 7: confirm


def install_status(store: Store, consent: dict[str, Any]) -> dict[str, Any]:
    """not_started | operation status | awaiting_inventory | verified_installed |
    inventory_mismatch. Read-only; nothing retries automatically."""
    op_id = str(consent.get("operation_id") or "")
    if not op_id:
        return {"state": "not_started", "operation_id": None, "operation_status": None}
    op = store.get_change_operation(op_id) or {}
    op_status = str(op.get("status") or "")
    out: dict[str, Any] = {"operation_id": op_id, "operation_status": op_status or None}
    if op_status not in ("verifying", "completed"):
        out["state"] = op_status or "unknown"
        return out
    rows = store.find_inventory_skills(
        str(consent.get("organization_id") or ""),
        str(consent.get("machine_id") or ""),
        str(consent.get("skill_source_id") or ""),
        str(consent.get("planned_folder_name") or ""),
    )
    if not rows:
        out["state"] = "awaiting_inventory"
    elif any(
        str(r.get("package_sha256") or "") == consent.get("package_sha256")
        and int(r.get("enabled") or 0)
        for r in rows
    ):
        out["state"] = "verified_installed"
    else:
        out["state"] = "inventory_mismatch"
    return out
