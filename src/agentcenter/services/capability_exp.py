"""capability 실험 기록·평가 서비스 (spec 003 US3, T044).

19_플랫폼_연동_가이드 §8 capability 검증표 형식:
서비스·클라이언트·정확 버전·OS·asset_type·action·공식 근거·증거·결론을
``capability_records``의 evidence에 연결한다. 문서 확인만으로는
``verified_auto``를 부여할 수 없다 — ``evidence_ref``(실험 증거가 있는
artifact·기록 경로)가 반드시 필요하다(US3 AC-5, constitution II
deny-by-default).

판정 계약(UT-004/UT-005):
- ``(client, version, os, asset_type, action)`` 조합별로 평가한다 —
  서비스 전체 일괄 부여 없음(19 §도입부).
- ``verified_auto`` + ``verified_at`` + ``evidence_ref``가 모두 있을
  때만 쓰기 허용. ``guided``/``manual``/``investigating``/``unsupported``
  또는 레코드 부재·버전 미일치는 쓰기 거부 + 안내 경로만 반환한다.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ..store.db import Store

# 19 §8 결론 필드 — capability_records.support_level enum.
SUPPORT_LEVELS = frozenset(
    {
        "verified_auto",
        "guided",
        "manual",
        "investigating",
        "unsupported",
        "unknown",
    }
)

# §8 "식별" + "자산/행위" 필수 항목 — 이 중 비어 있으면 기록 거부.
_REQUIRED_FIELDS = (
    "service",
    "client",
    "version",
    "os",
    "asset_type",
    "action",
    "support_level",
)

# §8 표의 나머지 증거 항목 — 선택이지만 기록 시 함께 보존한다.
_OPTIONAL_FIELDS = (
    "official_reference",
    "evidence_ref",
    "reviewer",
    "reviewed_at",
    "constraints",
    "recheck_condition",
    "notes",
    "organization_id",
    "version_range",
)

# 쓰기 허용은 verified_auto뿐 — 나머지는 안내/수동 경로.
_WRITE_LEVEL = "verified_auto"


class CapabilityRecordError(ValueError):
    """capability 실험 기록 검증 실패 — §8 필수 항목·증거 요건 위반."""


def _norm(value: Any) -> str:
    return str(value or "").strip()


def _version_key(version: str) -> tuple[int, ...]:
    """'1.2.3' → (1,2,3) — 비교용 숫자 튜플. 비숫자 조각은 0 처리."""
    parts: list[int] = []
    for piece in version.split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def _version_satisfies(version: str, version_range: str) -> bool:
    """version_range 매칭 — 빈 범위는 전체 허용.

    지원 형식: 정확 버전('1.2.3'), 콤마 구분 비교자
    ('>=1.0,<2.0'), '==' 정확 일치. 해석 불가 형식은 매칭하지 않는다
    (deny-by-default).
    """
    rng = version_range.strip()
    if not rng:
        return True
    ver = _version_key(version)
    for clause in (c.strip() for c in rng.split(",")):
        if not clause:
            continue
        for op in (">=", "<=", ">", "<", "==", "="):
            if clause.startswith(op):
                bound = clause[len(op) :].strip()
                if op in ("=", "=="):
                    if _version_key(bound) != ver:
                        return False
                else:
                    b = _version_key(bound)
                    n = max(len(b), len(ver))
                    bv, vv = b + (0,) * (n - len(b)), ver + (0,) * (n - len(ver))
                    if op == ">=" and not vv >= bv:
                        return False
                    if op == "<=" and not vv <= bv:
                        return False
                    if op == ">" and not vv > bv:
                        return False
                    if op == "<" and not vv < bv:
                        return False
                break
        else:
            # 비교자 접두사가 없는 단일 절 — 정확 버전으로 해석.
            if _version_key(clause) != ver:
                return False
    return True


def normalize_experiment(experiment: Mapping[str, Any]) -> dict[str, Any]:
    """실험 입력을 19 §8 형식 레코드로 정규화·검증한다.

    반환 dict 키: §8 표의 식별·자산/행위·공식 근거·증거·결론 항목 +
    저장 매핑(client_family, version_range, support_level, evidence_ref,
    verified). 검증 실패 시 CapabilityRecordError.
    """
    if not isinstance(experiment, Mapping):
        raise CapabilityRecordError("experiment는 mapping이어야 한다")

    record: dict[str, Any] = {}
    for key in _REQUIRED_FIELDS + _OPTIONAL_FIELDS:
        val = experiment.get(key)
        record[key] = val if isinstance(val, (dict, list)) else _norm(val)

    missing = [k for k in _REQUIRED_FIELDS if not _norm(record.get(k))]
    if missing:
        raise CapabilityRecordError(f"§8 필수 항목 누락: {', '.join(missing)}")

    # os/asset_type의 '*'·'all'은 와일드카드 — 저장 시 빈 문자열로 정규화
    # (평가 시 빈 값은 모든 값을 매칭한다). '*'는 필수 항목 충족으로 본다.
    for key in ("os", "asset_type"):
        if _norm(record.get(key)) in ("*", "all"):
            record[key] = ""

    level = _norm(record["support_level"])
    if level not in SUPPORT_LEVELS:
        raise CapabilityRecordError(f"알 수 없는 support_level: {level!r}")
    record["support_level"] = level

    evidence_ref = _norm(record.get("evidence_ref"))
    record["evidence_ref"] = evidence_ref

    # 문서 확인만으로 verified_auto 부여 금지 — 실험 증거 참조 필수.
    if level == _WRITE_LEVEL and not evidence_ref:
        raise CapabilityRecordError(
            "verified_auto는 evidence_ref(실험 증거)가 필요하다 — "
            "문서 확인만으로는 부여할 수 없다(19 §8)"
        )

    # 저장 매핑 — client_family는 클라이언트 식별자(서비스는 §8 레코드에
    # 별도 보존), version_range는 정확 버전이 기본값.
    record["client_family"] = _norm(record["client"])
    record["version_range"] = _norm(record.get("version_range")) or _norm(
        record["version"]
    )
    record["verified"] = level == _WRITE_LEVEL and bool(evidence_ref)
    record["record_format"] = "19_플랫폼_연동_가이드_v1.0.0 §8"
    return record


def record_capability_experiment(
    store: Store,
    experiment: Mapping[str, Any],
    *,
    actor_id: str = "capability_exp",
) -> dict[str, Any]:
    """§8 형식 실험 결과를 capability_records에 기록한다.

    반환: {"record": capability_records 행, "experiment": 정규화 §8 레코드}.
    """
    normalized = normalize_experiment(experiment)
    org_id = _norm(normalized.get("organization_id"))
    row = store.upsert_capability_record(
        organization_id=org_id,
        client_family=normalized["client_family"],
        action=normalized["action"],
        support_level=normalized["support_level"],
        version_range=normalized["version_range"],
        os=normalized["os"],
        asset_type=normalized["asset_type"],
        evidence_ref=normalized["evidence_ref"],
        verified=bool(normalized["verified"]),
    )
    store.audit(
        org_id,
        "system",
        actor_id,
        "capability_record",
        details={
            "client_family": normalized["client_family"],
            "service": normalized["service"],
            "version": normalized["version"],
            "os": normalized["os"],
            "asset_type": normalized["asset_type"],
            "action": normalized["action"],
            "support_level": normalized["support_level"],
            "evidence_ref": normalized["evidence_ref"],
            "verified": normalized["verified"],
            "record_format": normalized["record_format"],
        },
        decision="recorded",
        reason="capability experiment §8 record",
    )
    return {"record": row, "experiment": normalized}


def _natural_key(row: Mapping[str, Any]) -> tuple[str, ...]:
    return (
        _norm(row.get("client_family")),
        _norm(row.get("version_range")),
        _norm(row.get("os")),
        _norm(row.get("asset_type")),
        _norm(row.get("action")),
    )


def _org_precedence(
    rows: Sequence[Mapping[str, Any]], organization_id: str
) -> list[Mapping[str, Any]]:
    """동일 자연키에서 조직 레코드가 전역을 덮어쓴다(list_capability_records
    계약의 보완 — 조회 결과에 org 우선 중복 제거를 적용한다).

    organization_id가 비어 있으면 전역('') 레코드만 평가 대상으로 남긴다
    — 다른 조직의 capability가 새어 들어오지 않도록 한다."""
    scoped = [
        r
        for r in rows
        if _norm(r.get("organization_id")) in ("", _norm(organization_id))
    ]
    best: dict[tuple[str, ...], tuple[tuple[int, str], Mapping[str, Any]]] = {}
    for row in scoped:
        key = _natural_key(row)
        org_match = bool(organization_id) and _norm(row.get("organization_id")) == _norm(
            organization_id
        )
        score = (1 if org_match else 0, _norm(row.get("updated_at")))
        cur = best.get(key)
        if cur is None or score > cur[0]:
            best[key] = (score, row)
    return [row for _, row in best.values()]


def _specificity(row: Mapping[str, Any]) -> int:
    return sum(1 for k in ("os", "asset_type", "version_range") if _norm(row.get(k)))


def evaluate_capability(
    store: Store,
    *,
    client_family: str,
    action: str,
    version: str = "",
    os: str = "",
    asset_type: str = "",
    organization_id: str = "",
) -> dict[str, Any]:
    """(client, version, os, asset_type, action) 조합의 쓰기 가능 여부 판정.

    반환:
      allowed — verified_auto + verified_at + evidence_ref 모두 충족 시에만 True
      mode — "auto" | "guided" | "manual" | "investigating" | "unsupported"
             | "unverified"
      support_level, matched_record, reasons, guidance
    """
    client = _norm(client_family)
    act = _norm(action)
    reasons: list[str] = []
    if not client or not act:
        return {
            "allowed": False,
            "mode": "unverified",
            "support_level": "",
            "matched_record": None,
            "reasons": ["missing_client_or_action"],
            "guidance": None,
        }

    rows = store.list_capability_records(
        organization_id=organization_id,
        client_family=client,
        action=act,
        include_global=True,
    )
    candidates = _org_precedence(rows, organization_id)

    # os/asset_type은 빈 값이 와일드카드 — 버전은 version_range로 매칭.
    matched = [
        r
        for r in candidates
        if _norm(r.get("os")) in ("", _norm(os))
        and _norm(r.get("asset_type")) in ("", _norm(asset_type))
        and _version_satisfies(_norm(version), _norm(r.get("version_range")))
    ]
    matched.sort(key=_specificity, reverse=True)
    record = matched[0] if matched else None

    if record is None:
        return {
            "allowed": False,
            "mode": "unverified",
            "support_level": "",
            "matched_record": None,
            "reasons": ["no_matching_capability_record"],
            "guidance": _guidance_for("", client, act),
        }

    level = _norm(record.get("support_level"))
    has_evidence = bool(_norm(record.get("evidence_ref")))
    verified_at = bool(_norm(record.get("verified_at")))

    if level == _WRITE_LEVEL:
        if verified_at and has_evidence:
            return {
                "allowed": True,
                "mode": "auto",
                "support_level": level,
                "matched_record": dict(record),
                "reasons": [],
                "guidance": None,
            }
        reasons.append("verification_evidence_missing")
        return {
            "allowed": False,
            "mode": "unverified",
            "support_level": level,
            "matched_record": dict(record),
            "reasons": reasons,
            "guidance": _guidance_for(level, client, act),
        }

    if level in {"guided", "manual", "investigating", "unsupported"}:
        return {
            "allowed": False,
            "mode": level,
            "support_level": level,
            "matched_record": dict(record),
            "reasons": [f"support_level_{level}"],
            "guidance": _guidance_for(level, client, act),
        }

    return {
        "allowed": False,
        "mode": "unverified",
        "support_level": level or "unknown",
        "matched_record": dict(record),
        "reasons": ["unrecognized_support_level"],
        "guidance": _guidance_for("", client, act),
    }


def _guidance_for(level: str, client: str, action: str) -> dict[str, Any]:
    """쓰기 불가 조합의 안내 경로 — 공식 절차 안내·수동 등록 경로만 제공."""
    base = {
        "client": client,
        "action": action,
        "write_issued": False,
        "note": "미검증 capability — 쓰기 명령을 발행하지 않고 안내만 제공한다.",
    }
    if level == "manual":
        base["path"] = "manual_registration"
        base["detail"] = (
            "공식 UI/문서의 수동 절차로 등록한다. agentcenter는 자동 쓰기를 "
            "수행하지 않으며 manual 출처로만 기록한다(19 §6.1)."
        )
    elif level == "guided":
        base["path"] = "guided_steps"
        base["detail"] = (
            "검증된 안내 절차를 사용자에게 표시하고 각 단계를 수동 확인한다."
        )
    elif level == "investigating":
        base["path"] = "investigation_pending"
        base["detail"] = (
            "capability 조사 진행 중 — 실험 기록(§8)이 확보될 때까지 "
            "자동 쓰기 불가."
        )
    elif level == "unsupported":
        base["path"] = "not_supported"
        base["detail"] = "이 조합은 지원하지 않는다 — 대체 경로를 안내한다."
    else:
        base["path"] = "verification_required"
        base["detail"] = (
            "일치하는 capability 기록이 없거나 검증 근거가 부족하다 — "
            "IT-022 opt-in 실험 절차로 검증한 뒤 기록한다."
        )
    return base
