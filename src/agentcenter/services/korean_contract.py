"""Track A static output contract only; no transport, model or persistence."""

import json
import re

VERSION = "step7-mock-content-v0.1"

MAX_SOURCE_BYTES = 4096

MAX_RESPONSE_BYTES = 32768

MAX_DEPTH = 8

CATEGORIES = (
    "inspection",
    "reporting",
    "text_processing",
    "configuration",
    "data_conversion",
    "packaging",
    "security_review",
    "unknown",
)

FIELDS = {
    "usage_ko",
    "usage_evidence_ids",
    "summary_ko",
    "key_features",
    "categories",
    "commands",
    "constraints",
    "evidence",
    "omissions",
}


class Violation(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise Violation(reason)


def text(value, limit=1600):
    return type(value) is str and 0 < len(value.strip()) <= limit


def keys(value, expected):
    require(type(value) is dict and set(value) == set(expected), "object_fields")


def bounded_depth(raw):
    depth, quoted, escaped = 0, False, False
    for char in raw:
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[{":
            depth += 1
            require(depth <= MAX_DEPTH, "json_depth")
        elif char in "]}":
            depth -= 1


def decode(raw):
    require(type(raw) is str, "response_type")
    require(len(raw.encode("utf-8")) <= MAX_RESPONSE_BYTES, "response_bytes")
    bounded_depth(raw)

    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, "duplicate_json_key")
            result[key] = value
        return result

    def constant(_):
        raise Violation("nonfinite_json")

    try:
        value = json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)
    except (json.JSONDecodeError, RecursionError):
        raise Violation("invalid_json") from None
    require(type(value) is dict, "top_level_object")
    return value


def decode_list(raw):
    """서버가 저장한 JSON 목록(검증 사유 등)을 읽는다. decode는 모델 응답용이라 최상위 객체만
    받는다 — 저장 목록에 쓰면 빈 목록 "[]"까지 모두 잘못된 JSON으로 판정됐다(2026-12-13 배포:
    모든 한국어 설명이 content_state partial·stored_validation_invalid_json)."""
    require(type(raw) is str, "response_type")
    require(len(raw.encode("utf-8")) <= MAX_RESPONSE_BYTES, "response_bytes")
    bounded_depth(raw)
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, RecursionError):
        raise Violation("invalid_json") from None
    require(type(value) is list, "top_level_array")
    return value


def validate_content(source, payload):
    keys(payload, FIELDS)
    require(text(payload["usage_ko"]), "usage_text")
    summaries = payload["summary_ko"]
    require(type(summaries) is list and len(summaries) == 3, "summary_three_items")
    require(
        all(
            text(s, 120) and not any(ord(c) < 32 or c in "\u2028\u2029" for c in s)
            for s in summaries
        ),
        "summary_line_or_length",
    )
    evidence = payload["evidence"]
    require(type(evidence) is list and 1 <= len(evidence) <= 12, "evidence_count")
    index = {}
    for row in evidence:
        keys(row, ("id", "char_start", "char_end", "quote"))
        require(text(row["id"], 40) and row["id"] not in index, "evidence_identity")
        a, b = row["char_start"], row["char_end"]
        require(
            type(a) is int and type(b) is int and 0 <= a < b <= len(source["text"]),
            "evidence_bounds",
        )
        require(row["quote"] == source["text"][a:b], "evidence_quote")
        index[row["id"]] = row

    def refs(values):
        require(
            type(values) is list
            and 1 <= len(values) <= 12
            and all(type(v) is str and v in index for v in values)
            and len(values) == len(set(values)),
            "evidence_reference",
        )

    refs(payload["usage_evidence_ids"])
    features = payload["key_features"]
    require(type(features) is list and 1 <= len(features) <= 6, "feature_count")
    for feature in features:
        keys(feature, ("text_ko", "evidence_ids"))
        require(text(feature["text_ko"], 240), "feature_text")
        refs(feature["evidence_ids"])
    categories = payload["categories"]
    require(
        type(categories) is list
        and 1 <= len(categories) <= 3
        and all(type(v) is str and v in CATEGORIES for v in categories)
        and len(categories) == len(set(categories)),
        "category_enum",
    )
    commands = payload["commands"]
    require(type(commands) is list and len(commands) == len(source["commands"]), "command_count")
    for row, expected in zip(commands, source["commands"], strict=True):
        keys(row, ("literal", "evidence_id"))
        require(row["literal"] == expected, "command_changed_or_added")
        require(
            row["evidence_id"] in index and expected in index[row["evidence_id"]]["quote"],
            "command_evidence",
        )
        require("`" + expected + "`" in payload["usage_ko"], "usage_command_missing")
    authored_texts = [payload["usage_ko"], *summaries, *[f["text_ko"] for f in features]]
    allowed_literals = set(source["protected_literals"]) | set(source["commands"])
    for value in authored_texts:
        for literal in re.findall(r"`([^`\n]+)`", value):
            require(literal in allowed_literals, "new_or_changed_code_literal")
    for literal in source["protected_literals"]:
        require(literal in payload["usage_ko"], "protected_literal_missing")
    constraints = payload["constraints"]
    require(
        type(constraints) is list and len(constraints) == len(source["constraints"]),
        "constraint_count",
    )
    seen = set()
    for row, expected in zip(constraints, source["constraints"], strict=True):
        keys(row, ("id", "kind", "source_quote", "translation_ko", "evidence_id"))
        require(row["id"] == expected["id"] and row["id"] not in seen, "constraint_identity")
        seen.add(row["id"])
        require(
            row["kind"] == expected["kind"] and row["source_quote"] == expected["quote"],
            "constraint_polarity",
        )
        require(
            row["evidence_id"] in index
            and row["source_quote"] in index[row["evidence_id"]]["quote"],
            "constraint_evidence",
        )
        require(text(row["translation_ko"], 240), "constraint_translation")
        if row["kind"] == "must_not":
            require(
                any(t in row["translation_ko"] for t in ("금지", "않", "안 됩니다", "하지 마")),
                "negative_marker_missing",
            )
            require(
                any(t in payload["usage_ko"] for t in ("금지", "않", "안 됩니다", "하지 마")),
                "usage_negative_marker_missing",
            )
    omissions = payload["omissions"]
    require(type(omissions) is list and len(omissions) <= 12, "omissions_count")
    for row in omissions:
        keys(row, ("evidence_id", "reason"))
        require(row["evidence_id"] in index and text(row["reason"], 240), "omission_reference")
    return ["semantic_fidelity_unverified"] + (
        ["category_unknown"] if "unknown" in categories else []
    )
