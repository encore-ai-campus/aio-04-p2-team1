"""Common result fields shared by API, CLI and manually observed web runs."""
from copy import deepcopy

from common import execution_environment


SCHEMA_VERSION = "1.0"
TOKEN_FIELDS = ("input", "uncached_input", "output", "thinking", "cached_input", "cache_write", "total")


def _strip_nulls(value):
    """Remove nulls recursively; false and 0 are real values and are kept."""
    if isinstance(value, dict):
        return {key: stripped for key, item in value.items()
                if (stripped := _strip_nulls(item)) is not None}
    if isinstance(value, list):
        return [stripped for item in value
                if (stripped := _strip_nulls(item)) is not None]
    return value


def normalize_result(record):
    """Keep original fields and add a consistent, JSON-compatible result structure."""
    result = deepcopy(record)
    for field in ("run_id", "timestamp", "provider", "requested_model", "status"):
        if not isinstance(result.get(field), str) or not result[field]:
            raise ValueError(f"{field} must be a non-empty string.")
    result["schema_version"] = SCHEMA_VERSION
    for field in ("model", "state", "reply_ok", "source", "http_status", "finish_reason",
                  "response_id", "request_trace_id", "request_trace_source", "detail",
                  "quota", "quota_before", "quota_after", "raw_response_file"):
        result.setdefault(field, None)

    environment = execution_environment(result)
    environment.update(result.get("execution_environment") or {})
    for field in ("surface", "client", "mode", "browser", "client_version",
                  "collector_machine", "collector_os"):
        environment.setdefault(field, None)
    result["execution_environment"] = environment

    tokens = result.get("tokens") or {}
    if not isinstance(tokens, dict):
        raise ValueError("tokens must be an object or null.")
    for field in TOKEN_FIELDS:
        tokens.setdefault(field, None)
        value = tokens[field]
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError(f"tokens.{field} must be a non-negative integer or null.")
    result["tokens"] = tokens

    model_info = result.get("model_info") or {}
    model_info.setdefault("requested", result["requested_model"])
    model_info.setdefault("observed", result["model"])
    model_info.setdefault("display_name", result.get("model_label_observed"))
    model_info.setdefault("reasoning_level", result.get("reasoning_label_observed"))
    model_info.setdefault("observation_source", result.get("model_observation_source"))
    result["model_info"] = model_info

    usage_info = result.get("usage_info") or {}
    scope = "unknown"
    if result["source"] in ("Anthropic Messages API", "Gemini generateContent"):
        scope = "request"
    usage_info.setdefault("scope", scope)
    usage_info.setdefault("source", result["source"])
    usage_info.setdefault("input_includes_cache", None)
    usage_info.setdefault("output_includes_thinking", None)
    usage_info.setdefault("note", result.get("tokens_note") or result.get("measurement_note"))
    result["usage_info"] = usage_info

    quota_info = result.get("quota_info") or {}
    quota_info.setdefault("scope", None)
    quota_info.setdefault("note", result.get("quota_note"))
    result["quota_info"] = quota_info

    error_info = result.get("error_info") or {}
    error_info.setdefault("message", result.get("error_message"))
    error_info.setdefault("provider_status", result.get("provider_error_status"))
    error_info.setdefault("http_status", result["http_status"])
    error_info.setdefault("retryable", None)
    result["error_info"] = error_info

    cost_info = result.get("cost_info") or {}
    estimate = result.get("actual_usage_cost_estimate_usd")
    if estimate is None:
        estimate = result.get("estimated_cost_usd")
    cost_info.setdefault("estimated_usd", estimate)
    cost_info.setdefault("billed_usd", None)
    cost_info.setdefault("pricing_basis", result.get("pricing_basis")
                         or result.get("pricing_usd_per_million_tokens"))
    result["cost_info"] = cost_info

    identifiers = result.get("identifiers") or {}
    identifiers.setdefault("run_id", result["run_id"])
    identifiers.setdefault("batch_id", result.get("batch_id") or result.get("comparison_id"))
    identifiers.setdefault("conversation_id", result.get("conversation_id"))
    identifiers.setdefault("response_id", result["response_id"])
    identifiers.setdefault("request_id", result.get("response_request_id") or result.get("request_id"))
    identifiers.setdefault("request_trace_id", result["request_trace_id"])
    result["identifiers"] = identifiers

    timing = result.get("timing") or {}
    timing.setdefault("recorded_at", result["timestamp"])
    timing.setdefault("started_at", result.get("started_at"))
    timing.setdefault("completed_at", result.get("completed_at"))
    timing.setdefault("duration_seconds", result.get("duration_seconds"))
    result["timing"] = timing

    reply_info = {key: value for key, value in (result.get("reply_info") or {}).items()
                  if value is not None}
    reply_info.setdefault("matches_expected", result["reply_ok"])
    reply_info.setdefault("text", result.get("reply_text") or result.get("response") or result.get("reply"))
    finish_reason = result["finish_reason"] or result.get("stop_reason")
    if not finish_reason and isinstance(result.get("finish_details"), dict):
        finish_reason = result["finish_details"].get("type")
    reply_info.setdefault("finish_reason", finish_reason)
    result["reply_info"] = reply_info

    evidence = result.get("evidence") or {}
    evidence.setdefault("url", result.get("evidence_url"))
    evidence.setdefault("raw_response_file", result["raw_response_file"])
    evidence.setdefault("scope", result.get("verification_scope") or result.get("measurement_scope"))
    result["evidence"] = evidence

    has_tokens = any(tokens[field] is not None for field in TOKEN_FIELDS)
    has_quota = any(bool(result[field]) for field in ("quota", "quota_before", "quota_after"))
    checks = result.get("checks") or {}
    checks.update(state_completed=result["state"] == "completed", reply_ok=result["reply_ok"] is True,
                  model_observed=bool(result["model"]), tokens_collected=has_tokens,
                  quota_collected=has_quota)
    result["checks"] = checks

    observations = result.get("collection_results") or {}
    for name, value in (("model", result["model"]), ("client", environment["client"]),
                        ("state", result["state"]), ("tokens", tokens if has_tokens else None),
                        ("remaining_quota", result["quota"] or result["quota_after"] or result["quota_before"])):
        observation = observations.setdefault(name, {})
        observed = value is not None
        observation.setdefault("status", "observed" if observed else "not_observed")
        observation.setdefault("value", value)
        observation.setdefault("source", result["source"])
        observation.setdefault("reason", None if observed else "No value was supplied by this collector.")
    if has_tokens and tokens["total"] is None and observations["tokens"]["status"] == "observed":
        observations["tokens"]["status"] = "partial"
        observations["tokens"]["reason"] = "Token components were supplied without a reported total."
    if "remaining_quota" not in (record.get("collection_results") or {}) and has_quota:
        observations["remaining_quota"]["status"] = "partial"
        observations["remaining_quota"]["reason"] = "Quota data was supplied; its scope and remaining units require interpretation."
    result["collection_results"] = observations
    return _strip_nulls(result)
