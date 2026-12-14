"""Local Skill static inspection — server side of docs/skill-inspection-v1.json (r2).

- ``normalize_inspection``: validates the collector-reported inspection of one sync row.
  Anything malformed is stored fail closed as unavailable/invalid_report, never dropped
  silently and never shown as "no findings".
- ``inspection_view`` / ``attach_inspection``: derived API fields (inspection, duplicate,
  review) for GET /api/v1/skills and the review queue.
- Duplicates are exact package digests on the same machine only.

Pure data handling: no Skill execution, no file access, no model calls. Inspection results
never change service_catalog_eligible or any approval state.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any

from .rules import (
    CATEGORIES,
    RULE_SET_VERSION,
    SCAN_COMPATIBLE_VERSIONS,
    SEVERITIES,
    UNINSPECTED_REASONS,
)

MAX_FINDINGS = 50
DUPLICATE_MEMBERS_MAX = 20
DUPLICATE_BASIS = "package-sha256-exact"
COLLECTOR_UNAVAILABLE_REASONS = frozenset(
    {"digest_unavailable", "timeout", "read_failed", "size_limit", "internal_error"}
)
INVALID_REPORT = "invalid_report"
DECISIONS = frozenset({"keep", "dismiss"})
REVIEW_RISKS = frozenset({"medium", "high", "critical"})
REVIEW_REASON_ORDER = ("risk", "duplicate", "unavailable", "stale")

_SEVERITY_RANK = {s: i for i, s in enumerate(SEVERITIES)}
_RULE_SET_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
_RULE_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,100}")
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")
_FILE_MAX = 512
_LINE_MAX = 10_000_000


def _int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= _LINE_MAX else None


def _safe_file(value: Any) -> str | None:
    """Relative POSIX path inside the Skill folder (no absolute, '..', backslash, control)."""
    if not isinstance(value, str) or not value or len(value) > _FILE_MAX:
        return None
    if value.startswith("/") or "\\" in value or ":" in value.split("/", 1)[0]:
        return None
    parts = value.split("/")
    if any(p in ("", ".", "..") or any(ord(ch) < 32 for ch in p) for p in parts):
        return None
    return value


def _finding(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    rule_id, category, severity = raw.get("rule_id"), raw.get("category"), raw.get("severity")
    file = _safe_file(raw.get("file"))
    start, end = _int(raw.get("start_line")), _int(raw.get("end_line"))
    if (
        not isinstance(rule_id, str)
        or not _RULE_ID_RE.fullmatch(rule_id)
        or category not in CATEGORIES
        or severity not in _SEVERITY_RANK
        or file is None
        or start is None
        or end is None
        or end < start
    ):
        return None
    return {
        "rule_id": rule_id,
        "category": category,
        "severity": severity,
        "file": file,
        "start_line": start,
        "end_line": end,
    }


def normalize_inspection(raw: Any, package_sha256: str) -> dict[str, Any] | None:
    """Validate one row's ``inspection`` against the row digest.

    Returns None when the collector sent no inspection (not reported). Otherwise returns
    the normalized dict; any inconsistency yields security.status=unavailable with the
    server-only reason invalid_report."""
    if raw is None:
        return None
    rule = raw.get("rule_set_version") if isinstance(raw, dict) else None
    rule = rule if isinstance(rule, str) and _RULE_SET_RE.fullmatch(rule) else ""

    def invalid() -> dict[str, Any]:
        return {
            "rule_set_version": rule,
            "package_sha256": package_sha256,
            "security": {"status": "unavailable", "unavailable_reason": INVALID_REPORT},
        }

    if not isinstance(raw, dict) or not rule:
        return invalid()
    if raw.get("package_sha256") != package_sha256:
        return invalid()
    sec = raw.get("security")
    if not isinstance(sec, dict):
        return invalid()
    status = sec.get("status")
    if status == "unavailable":
        reason = sec.get("unavailable_reason")
        if reason not in COLLECTOR_UNAVAILABLE_REASONS:
            return invalid()
        # digest_unavailable <=> the row has no digest.
        if (reason == "digest_unavailable") != (package_sha256 == ""):
            return invalid()
        return {
            "rule_set_version": rule,
            "package_sha256": package_sha256,
            "security": {"status": "unavailable", "unavailable_reason": reason},
        }
    if status != "inspected" or not _DIGEST_RE.fullmatch(package_sha256):
        return invalid()
    risk, completeness = sec.get("risk"), sec.get("completeness")
    count, truncated = _int(sec.get("finding_count")), sec.get("findings_truncated")
    raw_findings, reasons = sec.get("findings"), sec.get("uninspected_reasons")
    if (
        risk not in _SEVERITY_RANK
        or completeness not in ("complete", "partial")
        or count is None
        or not isinstance(truncated, bool)
        or not isinstance(raw_findings, list)
        or len(raw_findings) > MAX_FINDINGS
        or not isinstance(reasons, list)
    ):
        return invalid()
    findings = [_finding(f) for f in raw_findings]
    if any(f is None for f in findings):
        return invalid()
    clean = [f for f in findings if f is not None]
    if count < len(clean) or (count > len(clean) and not truncated):
        return invalid()
    # risk covers every finding (also trimmed ones), so it can never be below a shown one;
    # with no findings at all risk_from_findings yields "low".
    top = max((_SEVERITY_RANK[f["severity"]] for f in clean), default=0)
    if _SEVERITY_RANK[risk] < top or (count == 0 and risk != "low"):
        return invalid()
    if not all(isinstance(r, str) and r in UNINSPECTED_REASONS for r in reasons):
        return invalid()
    reason_list = sorted(set(reasons))
    if completeness != ("partial" if reason_list else "complete"):
        return invalid()
    return {
        "rule_set_version": rule,
        "package_sha256": package_sha256,
        "security": {
            "status": "inspected",
            "risk": risk,
            "completeness": completeness,
            "finding_count": count,
            "findings": clean,
            "findings_truncated": truncated,
            "uninspected_reasons": reason_list,
        },
    }


def _load(raw_json: Any) -> dict[str, Any] | None:
    if not isinstance(raw_json, str) or not raw_json:
        return None
    try:
        data = json.loads(raw_json)
    except ValueError:
        return None
    return data if isinstance(data, dict) and isinstance(data.get("security"), dict) else None


def inspection_view(raw_json: Any, inspected_at: Any) -> dict[str, Any]:
    """Stored inspection -> API ``inspection`` object (fail closed)."""
    view: dict[str, Any] = {
        "state": "uninspected",
        "uninspected_reason": "not_reported",
        "unavailable_reason": None,
        "rule_set_version": None,
        "current_rule_set_version": RULE_SET_VERSION,
        "package_sha256": None,
        "inspected_at": None,
        "risk": None,
        "completeness": None,
        "finding_count": None,
        "findings": [],
        "findings_truncated": False,
        "uninspected_reasons": [],
    }
    stored = _load(raw_json)
    if stored is None:
        return view
    sec = stored["security"]
    view["rule_set_version"] = stored.get("rule_set_version") or None
    view["package_sha256"] = stored.get("package_sha256") or None
    view["inspected_at"] = inspected_at if isinstance(inspected_at, str) else None
    if sec.get("status") != "inspected":
        view["uninspected_reason"] = "unavailable"
        view["unavailable_reason"] = sec.get("unavailable_reason") or INVALID_REPORT
        return view
    view.update(
        risk=sec.get("risk"),
        completeness=sec.get("completeness"),
        finding_count=sec.get("finding_count"),
        findings=list(sec.get("findings") or []),
        findings_truncated=bool(sec.get("findings_truncated")),
        uninspected_reasons=list(sec.get("uninspected_reasons") or []),
    )
    stale = (
        view["rule_set_version"] != RULE_SET_VERSION
        and view["rule_set_version"] not in SCAN_COMPATIBLE_VERSIONS
    )
    if stale:
        # Results from other rules stay visible as detail but never count as current.
        # SCAN_COMPATIBLE_VERSIONS 스캔은 현행 룰의 상위 집합(오탐 제거만)이라 현행 간주.
        view["uninspected_reason"] = "stale"
        return view
    view["uninspected_reason"] = None
    if (view["finding_count"] or 0) > 0:
        view["state"] = "risk"
    elif view["completeness"] == "partial":
        view["state"] = "partial"
    else:
        view["state"] = "no_findings"
    return view


def duplicate_groups(rows: Iterable[dict[str, Any]]) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """(machine_id, package_sha256) -> members, only groups with >= 2 members."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in rows:
        digest = str(r.get("package_sha256") or "")
        if not digest:
            continue
        groups.setdefault((str(r.get("machine_id") or ""), digest), []).append(
            {
                "machine_id": str(r.get("machine_id") or ""),
                "source_id": str(r.get("source_id") or ""),
                "name": str(r.get("name") or ""),
                "enabled": bool(r.get("enabled")),
            }
        )
    return {k: v for k, v in groups.items() if len(v) >= 2}


def duplicate_view(
    groups: dict[tuple[str, str], list[dict[str, Any]]], machine_id: str, digest: str
) -> dict[str, Any] | None:
    members = groups.get((machine_id, digest)) if digest else None
    if not members:
        return None
    return {
        "basis": DUPLICATE_BASIS,
        "group_id": digest,
        "size": len(members),
        "members": members[:DUPLICATE_MEMBERS_MAX],
        "members_truncated": len(members) > DUPLICATE_MEMBERS_MAX,
    }


def review_reasons(view: dict[str, Any], duplicate: dict[str, Any] | None) -> list[str]:
    reasons: set[str] = set()
    if view.get("risk") in REVIEW_RISKS:
        reasons.add("risk")
    if duplicate is not None:
        reasons.add("duplicate")
    if view.get("uninspected_reason") == "unavailable":
        reasons.add("unavailable")
    if view.get("uninspected_reason") == "stale":
        reasons.add("stale")
    return [r for r in REVIEW_REASON_ORDER if r in reasons]


def decision_key(
    machine_id: str, source_id: str, name: str, package_sha256: str, rule_set_version: str
) -> tuple[str, str, str, str, str]:
    return (machine_id, source_id, name, package_sha256, rule_set_version)


def _decision_json(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "decision": row.get("decision"),
        "decided_by": row.get("decided_by") or "",
        "decided_at": row.get("decided_at"),
    }


def decision_json(row: dict[str, Any]) -> dict[str, Any]:
    """Full decision record for the POST response."""
    return {
        **_decision_json(row),
        "machine_id": row.get("machine_id"),
        "source_id": row.get("source_id"),
        "name": row.get("name"),
        "package_sha256": row.get("package_sha256"),
        "rule_set_version": row.get("rule_set_version"),
    }


def attach_inspection(store: Any, org_id: str, items: list[dict[str, Any]]) -> None:
    """Add inspection/duplicate/review fields to GET /skills items (in place).

    Removes the raw storage columns. Duplicates are computed from the unfiltered inventory
    of the machines present in ``items`` so list filters never hide group members."""
    machines = sorted({str(i.get("machine_id") or "") for i in items})
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    decisions: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
    for machine_id in machines:
        groups.update(duplicate_groups(store.list_skill_digests(org_id, machine_id=machine_id)))
        for d in store.list_skill_inspection_decisions(org_id, machine_id=machine_id):
            decisions[
                decision_key(
                    str(d.get("machine_id") or ""),
                    str(d.get("source_id") or ""),
                    str(d.get("name") or ""),
                    str(d.get("package_sha256") or ""),
                    str(d.get("rule_set_version") or ""),
                )
            ] = d
    for item in items:
        view = inspection_view(item.pop("inspection_json", ""), item.pop("inspected_at", None))
        machine_id = str(item.get("machine_id") or "")
        digest = str(item.get("package_sha256") or "")
        duplicate = duplicate_view(groups, machine_id, digest)
        reasons = review_reasons(view, duplicate)
        decision = None
        if digest and view["rule_set_version"]:
            found = decisions.get(
                decision_key(
                    machine_id,
                    str(item.get("source_id") or ""),
                    str(item.get("name") or ""),
                    digest,
                    str(view["rule_set_version"]),
                )
            )
            decision = _decision_json(found) if found else None
        item["inspection"] = view
        item["duplicate"] = duplicate
        item["review"] = {"required": bool(reasons), "reasons": reasons, "decision": decision}


def queue_sort_key(item: dict[str, Any]) -> tuple[Any, ...]:
    """critical/high/medium risk first, then duplicate, unavailable, stale; then identity."""
    review = item.get("review") or {}
    reasons = review.get("reasons") or []
    risk = (item.get("inspection") or {}).get("risk")
    risk_rank = -_SEVERITY_RANK[risk] if "risk" in reasons and risk in _SEVERITY_RANK else 0
    first = next(
        (REVIEW_REASON_ORDER.index(r) for r in REVIEW_REASON_ORDER if r in reasons),
        len(REVIEW_REASON_ORDER),
    )
    return (
        first,
        risk_rank,
        str(item.get("machine_id") or ""),
        str(item.get("source_id") or ""),
        str(item.get("name") or ""),
    )
