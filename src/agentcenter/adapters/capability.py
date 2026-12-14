# mypy: disable-error-code="attr-defined"
"""capability write gate — (client, version, os, asset_type, action) 판정.

06_API §3: support_level은 verified_auto/guided/manual/investigating/
unsupported이며 verified_auto 외에는 자동 쓰기를 허용하지 않는다.
capability_records 조회는 list_capability_records의 조직+전역 병합
계약(조직 레코드가 동일 자연키의 전역 레코드를 덮어씀)을 그대로 쓰고,
여기서는 자연키 매칭·version_range 해석·evidence_ref 요구를 추가한다.

반환: (allowed, reason)
- (True,  "verified_auto")          — verified_auto + verified_at + evidence_ref
- (False, "missing_evidence")       — verified_auto인데 evidence_ref 공백
- (False, "missing_verified_at")    — verified_auto인데 verified_at 공백
- (False, "not_verified:<level>")   — 레코드는 있으나 미검증 수준
- (False, "no_record")              — 매칭 레코드 없음 (deny-by-default)

verified 판정은 services.operations._capability_verified와 같은 기준을
유지해야 한다 — verified_auto라도 verified_at이 비어 있으면(검증 시각
미기록) 자동 쓰기를 허용하지 않는다(deny-by-default). 두 경로가 다른
verified 술어를 쓰면 'dispatch 재검증 통과·authorize-write 실패' 같은
판정 불일치가 생긴다.
"""

from __future__ import annotations

import re
from typing import Any

_CLAUSE_RE = re.compile(r"^\s*(>=|<=|>|<|=)?\s*v?(\d+(?:\.\d+)*)\s*$")


def _version_tuple(version: str) -> tuple[int, ...] | None:
    """'1.2.3' → (1,2,3). 숫자 세그먼트가 아닌 버전은 None(범위 매칭 불가)."""
    text = version.strip().lstrip("vV")
    if not text:
        return None
    parts: list[int] = []
    for seg in text.split("."):
        m = re.match(r"\d+", seg)
        if m is None:
            return None
        parts.append(int(m.group(0)))
    return tuple(parts)


def _cmp(a: tuple[int, ...], b: tuple[int, ...]) -> int:
    """버전 튜플 비교 — 길이가 다르면 짧은 쪽을 0으로 패딩."""
    n = max(len(a), len(b))
    pa = a + (0,) * (n - len(a))
    pb = b + (0,) * (n - len(b))
    return (pa > pb) - (pa < pb)


def _range_allows(version_range: str, version: str) -> bool:
    """version_range('>=1.0,<2.0' 형태, 쉼표 구분 절)을 version이 만족하는지.

    빈 version_range는 '모든 버전' 와일드카드. 비어 있지 않은 범위는
    version이 파싱 가능해야 하며 모든 절을 만족해야 한다 — 해석 불가
    절이 하나라도 있으면 매칭하지 않는다(deny-by-default)."""
    vr = version_range.strip()
    if not vr:
        return True
    ver = _version_tuple(version)
    if ver is None:
        return False
    for raw in vr.split(","):
        clause = raw.strip()
        if not clause:
            continue
        m = _CLAUSE_RE.match(clause)
        if m is None:
            return False
        op, vs = m.group(1) or "=", m.group(2)
        bound = _version_tuple(vs)
        if bound is None:
            return False
        c = _cmp(ver, bound)
        ok = {
            ">=": c >= 0,
            "<=": c <= 0,
            ">": c > 0,
            "<": c < 0,
            "=": c == 0,
        }[op]
        if not ok:
            return False
    return True


def _natural_key(row: dict[str, Any]) -> tuple[str, ...]:
    return (
        str(row.get("client_family") or ""),
        str(row.get("version_range") or ""),
        str(row.get("os") or ""),
        str(row.get("asset_type") or ""),
        str(row.get("action") or ""),
    )


def _field_matches(record_value: str, given: str) -> bool:
    """레코드 측 빈 값(os/asset_type/version_range의 '')은 와일드카드 —
    비어 있지 않으면 정확 일치를 요구한다."""
    rv = (record_value or "").strip()
    if not rv:
        return True
    return rv == (given or "").strip()


def capability_allows_write(
    store: Any,
    organization_id: str,
    *,
    client: str,
    version: str,
    os_name: str,
    asset_type: str,
    action: str,
) -> tuple[bool, str]:
    """쓰기 허용 판정 — verified_auto + evidence_ref일 때만 True.

    조회는 조직 레코드 + 전역(organization_id='') 레코드를 함께 가져와
    자연키(client_family·version_range·os·asset_type·action) 기준으로
    조직 행이 전역을 덮어쓰게 한다(routers/capabilities.py와 동일 규칙).
    복수 매칭 시 필드가 더 구체적인(non-empty os/asset_type/version_range)
    레코드를 우선하고, 동률이면 updated_at 최신을 택한다."""
    rows = store.list_capability_records(
        organization_id=organization_id,
        client_family=(client or "").strip(),
        action=(action or "").strip(),
        include_global=True,
    )

    # 자연키 병합 — 조직 레코드가 전역을 덮어쓴다.
    merged: dict[tuple[str, ...], dict[str, Any]] = {}
    for row in rows:
        key = _natural_key(row)
        existing = merged.get(key)
        if existing is None or (
            str(existing.get("organization_id") or "") == ""
            and str(row.get("organization_id") or "") == organization_id
        ):
            merged[key] = row

    candidates = [
        r
        for r in merged.values()
        if _field_matches(str(r.get("os") or ""), os_name)
        and _field_matches(str(r.get("asset_type") or ""), asset_type)
        and _range_allows(str(r.get("version_range") or ""), version)
    ]
    if not candidates:
        return False, "no_record"

    def _specificity(r: dict[str, Any]) -> tuple[int, str]:
        specific = sum(
            1
            for col in ("os", "asset_type", "version_range")
            if str(r.get(col) or "").strip()
        )
        return (specific, str(r.get("updated_at") or ""))

    best = max(candidates, key=_specificity)
    verdict = str(best.get("support_level") or "")
    if verdict != "verified_auto":
        return False, f"not_verified:{verdict or 'unknown'}"
    # verified_auto라도 검증 시각(verified_at)이 비어 있으면 자동 쓰기
    # 불가 — services.operations._capability_verified와 동일 술어.
    if not str(best.get("verified_at") or "").strip():
        return False, "missing_verified_at"
    if not str(best.get("evidence_ref") or "").strip():
        return False, "missing_evidence"
    return True, "verified_auto"
