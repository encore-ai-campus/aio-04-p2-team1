"""Local Skill static inspection for the inventory sync (docs/skill-inspection-v1.json).

Reads the files of one Skill folder as untrusted data and runs the vendored static rules
(connector/rules = byte-identical copy of agentcenter.services.rules, enforced by a test;
the connector must not import server code). Skill files are never executed, imported or
parsed as code. Only metadata leaves the machine: rule ids, categories, severities,
relative POSIX paths and line numbers — no evidence snippets, no file bodies.

Fail closed: anything that prevents a complete read (digest unavailable, links, content
changed while reading, timeout, unexpected error) is reported as ``unavailable`` and never
as "no findings".
"""

from __future__ import annotations

import copy
import logging
import os
import stat
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from connector.rules import (
    RULE_SET_VERSION,
    Finding,
    ScannedText,
    UninspectedItem,
    completeness_from_uninspected,
    risk_from_findings,
    run_static_rules,
)

logger = logging.getLogger("agentcenter.skill_inspection")

INSPECTION_ENV = "AGENTCENTER_SKILL_INSPECTION"
MAX_FINDINGS = 50
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_TEXT_BYTES = 4 * 1024 * 1024
MAX_SECONDS = 20.0
RETRY_SECONDS = 3600.0
_SEVERITY_RANK = {"critical": 3, "high": 2, "medium": 1, "low": 0}
# Failures that may be transient are retried after RETRY_SECONDS; the rest wait for a new key.
_RETRY_REASONS = frozenset({"timeout", "read_failed", "internal_error"})
_CACHE_MAX = 5000
# (folder, package_sha256, rule_set_version) -> (monotonic time, result)
_CACHE: dict[tuple[str, str, str], tuple[float, dict[str, Any]]] = {}


class _ReadFailed(Exception):
    """The folder could not be read completely and safely."""


class _TimedOut(Exception):
    """The per-Skill time budget ran out."""


def inspection_enabled() -> bool:
    """Kill switch: AGENTCENTER_SKILL_INSPECTION=off omits the inspection field."""
    return os.environ.get(INSPECTION_ENV, "").strip().lower() not in {"off", "0", "false", "no"}


def _unavailable(reason: str, package_sha256: str) -> dict[str, Any]:
    return {
        "rule_set_version": RULE_SET_VERSION,
        "package_sha256": package_sha256,
        "security": {"status": "unavailable", "unavailable_reason": reason},
    }


def _is_link_dir(path: Path) -> bool:
    isjunction = getattr(os.path, "isjunction", None)
    return path.is_symlink() or bool(isjunction and isjunction(path))


def _decode(data: bytes) -> str | None:
    """Same policy as the server scanner: NUL in the first 8 KiB => binary (None)."""
    if b"\x00" in data[:8192]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace")


def _read_inputs(
    skill_dir: Path, deadline: float
) -> tuple[list[ScannedText], list[UninspectedItem]]:
    inputs: list[ScannedText] = []
    uninspected: list[UninspectedItem] = []
    text_bytes = 0
    gap_marked = False
    for dirpath, dirnames, filenames in os.walk(skill_dir, followlinks=False):
        if time.monotonic() >= deadline:
            raise _TimedOut
        base = Path(dirpath)
        dirnames.sort()
        for d in dirnames:
            if _is_link_dir(base / d):
                raise _ReadFailed("linked directory")
        for fn in sorted(filenames):
            path = base / fn
            st = path.lstat()
            if not stat.S_ISREG(st.st_mode):
                raise _ReadFailed("not a regular file")
            rel = path.relative_to(skill_dir).as_posix()
            if st.st_size > MAX_FILE_BYTES:
                uninspected.append(UninspectedItem(reason="oversized_file", path=rel))
                continue
            with path.open("rb") as fh:
                data = fh.read(MAX_FILE_BYTES + 1)
            if len(data) > MAX_FILE_BYTES:
                uninspected.append(UninspectedItem(reason="oversized_file", path=rel))
                continue
            text = _decode(data)
            if text is None:
                uninspected.append(UninspectedItem(reason="unreadable_file", path=rel))
                continue
            if not text.strip():
                continue
            size = len(text.encode("utf-8", errors="replace"))
            if text_bytes + size > MAX_TEXT_BYTES:
                if not gap_marked:
                    uninspected.append(UninspectedItem(reason="analysis_gap"))
                    gap_marked = True
                continue
            text_bytes += size
            inputs.append(ScannedText(path=rel, text=text))
    return inputs, uninspected


def _finding_meta(f: Finding) -> dict[str, Any]:
    # Evidence and review notes stay local: only identifiers and positions are sent.
    return {
        "rule_id": f.rule_id,
        "category": f.category,
        "severity": f.severity,
        "file": f.path,
        "start_line": int(f.start_line),
        "end_line": int(f.end_line),
    }


def _inspect(
    skill_dir: Path,
    package_sha256: str,
    digest_fn: Callable[[Path], str | None],
    max_seconds: float,
) -> dict[str, Any]:
    deadline = time.monotonic() + max_seconds
    try:
        inputs, uninspected = _read_inputs(skill_dir, deadline)
        findings: list[Finding] = []
        for scanned in inputs:
            outcome = run_static_rules([scanned], deadline=deadline)
            if outcome.timed_out:
                raise _TimedOut
            findings.extend(outcome.findings)
            uninspected.extend(outcome.uninspected)
    except _TimedOut:
        return _unavailable("timeout", package_sha256)
    except (_ReadFailed, OSError, ValueError):
        return _unavailable("read_failed", package_sha256)
    except Exception as e:  # never break the inventory sync
        logger.warning("skill inspection failed: %s", type(e).__name__)
        return _unavailable("internal_error", package_sha256)
    # The result must describe exactly the digest it is reported with.
    if digest_fn(skill_dir) != package_sha256:
        return _unavailable("read_failed", package_sha256)
    ordered = sorted(
        findings,
        key=lambda f: (-_SEVERITY_RANK.get(f.severity, -1), f.path, f.start_line, f.rule_id),
    )
    return {
        "rule_set_version": RULE_SET_VERSION,
        "package_sha256": package_sha256,
        "security": {
            "status": "inspected",
            "risk": risk_from_findings(findings),
            "completeness": completeness_from_uninspected(uninspected),
            "finding_count": len(findings),
            "findings": [_finding_meta(f) for f in ordered[:MAX_FINDINGS]],
            "findings_truncated": len(ordered) > MAX_FINDINGS,
            "uninspected_reasons": sorted({u.reason for u in uninspected}),
        },
    }


def inspect_skill_dir(
    skill_dir: Path,
    package_sha256: str,
    *,
    digest_fn: Callable[[Path], str | None],
    max_seconds: float = MAX_SECONDS,
) -> dict[str, Any]:
    """Inspection payload for one Skill folder, cached per (folder, digest, rule set).

    ``digest_fn`` recomputes the package digest after reading (passed in to avoid an
    import cycle with skill_inventory); a different value means the folder changed while
    it was read, which is reported as unavailable/read_failed."""
    if not package_sha256:
        return _unavailable("digest_unavailable", "")
    key = (str(skill_dir), package_sha256, RULE_SET_VERSION)
    hit = _CACHE.get(key)
    now = time.monotonic()
    if hit is not None:
        reason = hit[1]["security"].get("unavailable_reason")
        if reason not in _RETRY_REASONS or now - hit[0] < RETRY_SECONDS:
            return copy.deepcopy(hit[1])
    result = _inspect(skill_dir, package_sha256, digest_fn, max_seconds)
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.clear()
    _CACHE[key] = (now, result)
    return copy.deepcopy(result)
