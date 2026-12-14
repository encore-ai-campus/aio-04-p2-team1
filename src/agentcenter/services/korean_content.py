"""Read stored Korean content without invoking providers, translators or artifacts."""

from __future__ import annotations

import hashlib
import re
from typing import Any

from ..radar.pipeline import _SUMMARY_PROMPT, content_hash, normalize_summary
from .conflict_rules import manifest_of
from .korean_contract import MAX_RESPONSE_BYTES, Violation, decode, decode_list, require, text
from .readme_analysis import (
    _BULK_RE,
    _HANGUL_RE,
    ANALYSIS_CONFIG_VERSION,
    _token_present,
    extract_protected_tokens,
    is_korean_text,
    normalize_readme,
    preserve_violations,
)

CONTRACT = "korean-content-v1"
MAX_SOURCE_BYTES = 64 * 1024

# readme_analysis._summary_payload가 저장하는 구조화 필드 —
# 목적(purpose)은 기존 description_ko가 담당하므로 여기서는 제외한다.
DETAIL_TEXT_FIELDS = ("install_scope", "code_notes", "license")
DETAIL_LIST_FIELDS = (
    "features",
    "prerequisites",
    "config_items",
    "permissions",
    "constraints",
)
DETAIL_TEXT_BYTES = 8 * 1024
DETAIL_ITEM_BYTES = 2 * 1024
DETAIL_MAX_ITEMS = 24


class ContentError(ValueError):
    def __init__(self, message: str, status: int = 404):
        self.status = status
        super().__init__(message)


def _source(value: Any) -> tuple[str | None, list[str]]:
    if not isinstance(value, str) or not value:
        return None, ["inline_source_unavailable"]
    try:
        data = value.encode("utf-8")
    except UnicodeError:
        return None, ["invalid_source_encoding"]
    if len(data) > MAX_SOURCE_BYTES:
        return None, ["source_exceeds_validation_budget"]
    return normalize_readme(data), []


def _bounded(value: Any) -> bool:
    try:
        return isinstance(value, str) and len(value.encode("utf-8")) <= MAX_RESPONSE_BYTES
    except UnicodeError:
        return False


def _is_korean_value(text: str) -> bool:
    """값 필드의 한국어 판별 — is_korean_text의 10자 하한 없이
    Hangul 비율만 본다(짧은 한국어 값도 korean_present로 인정)."""
    if not text:
        return False
    letters = _BULK_RE.findall(text)
    if not letters:
        return False
    return len(_HANGUL_RE.findall(text)) / len(letters) > 0.3


def _field(value: Any, source: str | None) -> str:
    if not isinstance(value, str) or not value.strip():
        return "missing"
    if source is not None and normalize_readme(value.encode("utf-8")).strip() == source.strip():
        return "original_korean" if is_korean_text(source) else "original_fallback"
    return "korean_present" if _is_korean_value(value) else "language_unverified"


def _bounded_text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return value if len(value.encode("utf-8")) <= limit else None
    except UnicodeError:
        return None


def _detail_fields(fields: dict, source: str | None) -> tuple[dict, dict, list[str]]:
    """저장된 구조화 필드를 크기 한도 안에서 노출한다. 초과·비정상은
    값을 버리고 사유만 남긴다 — 자르기·합성은 하지 않는다."""
    out: dict[str, Any] = {}
    states: dict[str, str] = {}
    issues: list[str] = []
    for key in DETAIL_TEXT_FIELDS:
        raw = fields.get(key)
        if raw in (None, ""):
            out[key] = raw
            states[key] = "missing"
            continue
        value = _bounded_text(raw, DETAIL_TEXT_BYTES)
        if value is None:
            issues.append(key + "_invalid_text")
        out[key] = value
        states[key] = _field(value or "", source)
    for key in DETAIL_LIST_FIELDS:
        raw = fields.get(key)
        if raw in (None, []):
            out[key] = []
            states[key] = "missing"
            continue
        if (
            not isinstance(raw, list)
            or len(raw) > DETAIL_MAX_ITEMS
            or any(_bounded_text(item, DETAIL_ITEM_BYTES) is None for item in raw)
        ):
            issues.append(key + "_invalid_text")
            out[key] = None
            states[key] = "missing"
            continue
        items = [item for item in raw if isinstance(item, str)]
        out[key] = items
        states[key] = _field("\n".join(items), source)
    return out, states, issues


def preservation_issues(
    source: str | None, usage: Any, translation: Any = None
) -> tuple[list[str], int]:
    """Lexical preservation checks of usage/translation against the source.

    Returns (issues, protected_tokens_missing_count). Shared by the read path and the
    korean-content-v2 generator so both report the same reasons; nothing is corrected."""
    issues: list[str] = []
    if source is None:
        return ["preservation_unverified_without_source"], 0
    if isinstance(usage, str) and usage.strip():
        missing = len(preserve_violations(source, usage))
    else:
        missing = len(extract_protected_tokens(source))
    if missing:
        issues.append("usage_protected_tokens_missing")
    options = set(re.findall(r"(?<![\w-])--[A-Za-z][A-Za-z0-9-]*", source))
    if any(not _token_present(option, usage or "") for option in options):
        issues.append("usage_option_missing")
    if re.search(r"\b(?:do not|must not|never)\b|禁止|不得|금지|하지 마", source, re.I):
        if not any(marker in (usage or "") for marker in ("금지", "않", "안 됩니다", "하지 마")):
            issues.append("negative_marker_missing")
    if isinstance(translation, str) and translation.strip() and preserve_violations(
        source, translation
    ):
        issues.append("translation_protected_tokens_missing")
    return issues, missing


def evaluate_content(
    *,
    source: str | None,
    summary: Any,
    usage: Any = None,
    translation: Any = None,
    description: Any = None,
    generation_status: str = "unknown",
    binding: str = "unverified",
    reasons: list[str] | None = None,
) -> dict:
    """Static checks only. No lexical result is a semantic or service approval."""
    issues = list(reasons or [])
    if not isinstance(summary, list) or not all(_bounded(line) for line in summary):
        summary = []
        issues.append("summary_invalid_text")
    values = {"usage": usage, "translation": translation, "description": description}
    for key, value in values.items():
        if value is not None and not _bounded(value):
            values[key] = None
            issues.append(key + "_invalid_text")
    usage, translation, description = (values[k] for k in ("usage", "translation", "description"))
    summary_text = (
        "\n".join(summary)
        if isinstance(summary, list) and all(isinstance(line, str) for line in summary)
        else ""
    )
    try:
        require(type(summary) is list and len(summary) == 3, "summary_three_items")
        require(
            all(
                text(line, 120) and not any(ord(c) < 32 or c in "\u2028\u2029" for c in line)
                for line in summary
            ),
            "summary_line_or_length",
        )
    except Violation as e:
        issues.append(str(e))
    states = {
        "summary": _field(summary_text, source),
        "usage": _field(usage, source),
        "translation": _field(translation, source),
        "description": _field(description, source),
    }
    for key in ("summary", "usage"):
        if states[key] not in {"korean_present", "original_korean"}:
            issues.append(f"{key}_{states[key]}")
    for key in ("translation", "description"):
        if states[key] == "language_unverified":
            issues.append(key + "_language_unverified")
    preservation, missing = preservation_issues(source, usage, translation)
    issues.extend(preservation)
    if binding != "matched":
        issues.append("source_binding_" + binding)
    if generation_status in {"queued", "running", "failed", "missing"}:
        state = generation_status
    elif binding == "mismatch":
        state = "stale"
    elif "original_fallback" in states.values():
        state = "original_fallback"
    elif generation_status != "completed" or issues:
        state = "partial"
    else:
        state = "available_needs_review"
    return {
        "contract_version": CONTRACT,
        "content_state": state,
        "generation_status": generation_status,
        "validation_status": "issues" if issues else "passed_static",
        "review_status": "needs_review",
        "semantic_fidelity": "unverified",
        "field_states": states,
        "validation_reasons": sorted(set(issues)),
        "protected_tokens_missing_count": missing,
        "source_binding": binding,
        "source_text_sha256": hashlib.sha256(source.encode()).hexdigest()
        if source is not None
        else None,
        "summary_ko": summary if isinstance(summary, list) else [],
        "usage_ko": usage,
        "translation_ko": translation,
        "description_ko": description,
        "service_catalog_eligible": False,
        "model_execution": False,
        "external_api_called": False,
        "automatic_execution_allowed": False,
    }


def get_asset_content(
    store: Any, organization_id: str, asset_id: str, version_id: str = ""
) -> dict:
    asset = store.get_asset(asset_id)
    if (
        not asset
        or asset.get("organization_id") != organization_id
        or asset.get("asset_type") != "skill"
    ):
        raise ContentError("Skill not found")
    version = (
        store.get_asset_version(version_id)
        if version_id
        else store.latest_asset_versions([asset_id]).get(asset_id)
    )
    if not version or version.get("asset_id") != asset_id:
        raise ContentError("Skill version not found")
    manifest = manifest_of(version)
    spec = manifest.get("readme")
    raw_source = spec.get("text") if isinstance(spec, dict) else spec
    source, reasons = _source(raw_source)
    rows = store.list_readme_analyses(organization_id, asset_version_id=version["id"], limit=1)
    row = rows[0] if rows else {}
    payload = {}
    if row:
        try:
            payload = decode(row.get("summary") or "{}")
        except (Violation, UnicodeError):
            reasons.append("stored_summary_invalid_json")
    fields = payload.get("fields")
    fields = fields if isinstance(fields, dict) else {}
    details, detail_states, detail_issues = _detail_fields(fields, source)
    reasons.extend(detail_issues)
    summary = payload.get("summary_ko")
    if summary is None:
        raw_text = payload.get("text")
        summary = raw_text.splitlines() if isinstance(raw_text, str) else []
    binding = "unverified"
    if row.get("source_hash") and version.get("content_hash"):
        binding = "matched" if row["source_hash"] == version["content_hash"] else "mismatch"
    # Legacy rows bind the archive hash, not the exact normalized model input.
    reasons.extend(["generation_text_hash_binding_unverified", "constraint_evidence_unavailable"])
    if payload.get("unverified"):
        reasons.append("generation_contains_unverified_fields")
    model = str(row.get("model_version") or "")
    if not model.endswith(f"+analysis={ANALYSIS_CONFIG_VERSION}"):
        reasons.append("generation_config_unverified")
    translation = row.get("translation") or None
    if isinstance(translation, str) and len(translation.encode()) > MAX_RESPONSE_BYTES:
        translation = None
        reasons.append("translation_exceeds_validation_budget")
    result = evaluate_content(
        source=source,
        summary=summary,
        usage=payload.get("usage_ko"),
        translation=translation,
        description=fields.get("purpose"),
        generation_status=row.get("status") or "missing",
        binding=binding,
        reasons=reasons,
    )
    return {
        **result,
        "asset_id": asset_id,
        "asset_version_id": version["id"],
        "analysis_fields": details,
        "detail_field_states": detail_states,
        "analysis_id": row.get("id"),
        "model_version": model or None,
        "archive_sha256": version.get("content_hash"),
        "source_scope": "inline_readme",
        "generation_prompt_sha256": None,
        "source_ref": version.get("source_ref"),
        "text_hash_binding": "unverified_legacy",
        "cache_reused": bool(row),
        "result_origin": "stored_legacy" if row else None,
        "generation_mode": None,
    }


def _details_json(detail: dict) -> dict:
    """Public generation record of korean-content-v2 (no source text)."""
    return {
        "request_id": detail.get("id"),
        "status": detail.get("status"),
        "config_version": detail.get("config_version"),
        "model_version": detail.get("model_version") or None,
        "source_sha256": detail.get("source_sha256") or None,
        "source_truncated": bool(detail.get("source_truncated")),
        "cache_reused": bool(detail.get("cache_reused")),
        "failure_reason": detail.get("failure_reason") or None,
        "requested_at": detail.get("created_at"),
        "updated_at": detail.get("updated_at"),
    }


def get_radar_content(row: dict, detail: dict | None = None) -> dict:
    """Radar Korean content. ``detail`` is the latest korean-content-v2 generation row
    for the repo (radar_korean_details) or None; reads never generate anything."""
    if detail is not None and detail.get("status") in ("completed", "partial"):
        return _radar_content_with_details(row, detail)
    result = _radar_legacy_content(row)
    if detail is not None:
        # queued/running/failed generation is reported as such, never as empty content.
        result["details_generation"] = _details_json(detail)
        if detail.get("status") in ("queued", "running", "failed"):
            result["content_state"] = detail["status"]
            result["generation_status"] = detail["status"]
    else:
        result["details_generation"] = None
    return result


def _radar_content_with_details(row: dict, detail: dict) -> dict:
    legacy = _radar_legacy_content(row)
    source, reasons = _source(detail.get("source_text"))
    if detail.get("source_truncated"):
        reasons.append("source_truncated")
    excerpt = str(row.get("readme_excerpt") or "")
    full = str(detail.get("source_text") or "")
    # The snapshot excerpt was cut at 3000 chars (possibly mid-line); compare whole lines.
    head = excerpt.rsplit("\n", 1)[0] if "\n" in excerpt else excerpt
    snapshot_binding = (
        "source_matches_snapshot"
        if head and full.startswith(head)
        else "source_differs_from_snapshot"
    )
    if snapshot_binding != "source_matches_snapshot":
        reasons.append(snapshot_binding)
    try:
        stored = decode_list(str(detail.get("validation_reasons_json") or "[]"))
    except (Violation, UnicodeError):
        stored = ["stored_validation_invalid_json"]
    reasons.extend(r for r in (stored if isinstance(stored, list) else []) if isinstance(r, str))
    result = evaluate_content(
        source=source,
        summary=legacy["summary_ko"],
        usage=detail.get("usage_ko") or None,
        description=detail.get("description_ko") or None,
        generation_status=str(detail.get("status") or "unknown"),
        binding="matched" if source is not None else "unverified",
        reasons=reasons,
    )
    return {
        **result,
        "repo_full_name": row.get("repo_full_name"),
        "stored_summary_status": legacy["stored_summary_status"],
        "result_origin": "generated_details",
        "generation_mode": "on_demand",
        "source_scope": "full_readme",
        "snapshot_binding": snapshot_binding,
        "summary_cache_sha256": row.get("content_hash"),
        "current_prompt_sha256": legacy["current_prompt_sha256"],
        "generation_prompt_sha256": None,
        "cache_reused": bool(detail.get("cache_reused")),
        "details_generation": _details_json(detail),
    }


def _radar_legacy_content(row: dict) -> dict:
    source, reasons = _source(row.get("readme_excerpt"))
    data = {
        "summary_" + lang: str(row.get("summary_" + lang) or "").splitlines()
        for lang in ("en", "zh", "ko")
    }
    if all(
        len(lines) == 3 and all(isinstance(s, str) and s.strip() for s in lines)
        for lines in data.values()
    ):
        normalized = normalize_summary(data)
        if normalized is not None:
            data["summary_ko"] = normalized.summary_ko
    else:
        reasons.append("radar_multilingual_shape_incomplete")
    binding = "unverified"
    if source is not None and row.get("content_hash"):
        binding = (
            "matched"
            if content_hash(row.get("description"), row["readme_excerpt"]) == row["content_hash"]
            else "mismatch"
        )
    status = str(row.get("summary_status") or "unknown")
    generation = "completed" if status == "ok" else "failed" if status == "failed" else "unknown"
    reasons.extend(["full_source_unavailable", "generation_prompt_binding_unverified"])
    result = evaluate_content(
        source=source,
        summary=data["summary_ko"],
        generation_status=generation,
        binding=binding,
        reasons=reasons,
    )
    return {
        **result,
        "repo_full_name": row.get("repo_full_name"),
        "stored_summary_status": status,
        "result_origin": "stored_legacy",
        "generation_mode": None,
        "source_scope": "sanitized_readme_excerpt",
        "summary_cache_sha256": row.get("content_hash"),
        "current_prompt_sha256": hashlib.sha256(_SUMMARY_PROMPT.encode()).hexdigest(),
        "generation_prompt_sha256": None,
        "cache_reused": True,
    }
