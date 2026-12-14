"""검색·추천 보조 — GET /assets의 description_ko·recommendation 조립 (US2).

분할 전 services/catalog.py의 "검색·추천 보조" 섹션."""

from __future__ import annotations

import json
from typing import Any

from ...store.db import Store
from .common import _safe_json_loads

# description_ko는 readme_analyses(US3)의 완료 분석 summary.text에서만
# 가져온다 — 분석이 없거나 미완료면 None(빈 문자열·추측으로 채우지 않는다).
# recommendation은 "설치 승인"이 아니라 근거 표시다: reasons는 관측된
# 사실의 코드 목록이고, 인기·별 수 같은 신호는 존재하지 않으므로
# 안전·설치 가능 여부를 어떤 필드로도 단정하지 않는다. 지원 상태는
# capability 평가(M3)가 아직 입력(작업 목적·클라이언트·OS)을 받지
# 않으므로 "unknown"을 명시한다(04 §4 "미확인을 명시").

_ANALYSIS_SCAN_LIMIT = 5
_ALT_VERSION_LIMIT = 5


def _completed_analysis_summary(
    store: Store, organization_id: str, asset_version_id: str
) -> str | None:
    """버전의 완료 readme 분석 summary.text — 한국어 설명 원천.

    최신 completed 분석의 summary.text — queued/failed/partial 행을
    SQL 단계에서 제외한다(최신 5건 스캔 후 Python 필터는 completed가
    그 뒤에 있으면 놓친다)."""
    if not asset_version_id:
        return None
    for row in store.list_readme_analyses(
        organization_id,
        asset_version_id=asset_version_id,
        status="completed",
        limit=_ANALYSIS_SCAN_LIMIT,
    ):
        summary = _safe_json_loads(str(row.get("summary") or ""))
        text = str(summary.get("text") or "").strip()
        if text:
            return text[:2000]
    return None


def _latest_scan_brief(
    store: Store, organization_id: str, asset_version_id: str
) -> dict[str, Any] | None:
    """버전의 최신 scan_reports 1건 — 상태·위험·완전성만 발췌."""
    if not asset_version_id:
        return None
    rows = store.list_scan_reports(organization_id, asset_version_id=asset_version_id, limit=1)
    if not rows:
        return None
    row = rows[0]
    return {
        "id": row.get("id"),
        "status": row.get("status") or "",
        "risk": row.get("risk") or "unknown",
        "completeness": row.get("completeness") or "unknown",
        "rule_version": row.get("rule_version") or "",
    }


def _alternative_versions(
    store: Store, asset_id: str, latest_version_id: str
) -> list[dict[str, Any]]:
    """같은 자산의 다른 버전 — '기존 대안'(고정 ref 후보) 필드.

    최신 버전 자신은 제외하고 최대 _ALT_VERSION_LIMIT개, 최신순."""
    rows = store.list_asset_versions(asset_id, limit=50)
    others = [v for v in rows if str(v.get("id") or "") != latest_version_id]
    out: list[dict[str, Any]] = []
    for v in reversed(others[-_ALT_VERSION_LIMIT:]):
        out.append(
            {
                "id": v.get("id"),
                "source_ref": v.get("source_ref") or "",
                "content_hash": v.get("content_hash") or "",
                "created_at": v.get("created_at"),
            }
        )
    return out


def build_recommendation(
    store: Store,
    organization_id: str,
    asset: dict[str, Any],
    latest_version: dict[str, Any] | None,
    *,
    installed_version_ids: set[str] | None = None,
) -> dict[str, Any]:
    """자산 1건의 추천 블록 — GET /assets 항목의 recommendation 값.

    reasons는 관측 근거의 코드 목록이다(라이선스 확인 여부, 설치 이력,
    분석·검사 이력). 안전·설치 가능 판정은 포함하지 않는다 — 스캔
    unknown/partial은 "검사 미완료"로만 표시하고 low/medium 등급을
    안전 보증으로 바꾸지 않는다(04 §4, spec US2-5)."""
    version_id = str((latest_version or {}).get("id") or "")
    license_ = str(asset.get("license") or "")
    reasons: list[str] = []
    if license_:
        reasons.append("license_declared")
    else:
        reasons.append("license_unverified")

    installed = bool(version_id) and version_id in (installed_version_ids or set())
    if installed:
        reasons.append("already_installed")

    description_ko = _completed_analysis_summary(store, organization_id, version_id)
    if description_ko is not None:
        reasons.append("analysis_available")

    scan = _latest_scan_brief(store, organization_id, version_id)
    if scan is not None:
        if scan["status"] == "completed" and scan["completeness"] == "complete":
            reasons.append("scan_completed")
        else:
            # failed/timed_out/partial/unknown — 완료로 위장하지 않는다.
            reasons.append("scan_incomplete")

    permissions = _json_list_field(latest_version, "permissions")
    alternatives = (
        _alternative_versions(store, str(asset.get("id") or ""), version_id)
        if latest_version is not None
        else []
    )
    return {
        "reasons": reasons,
        "required_permissions": permissions,
        "alternatives": alternatives,
        "installed": installed,
        "scan": scan,
        # capability 평가는 작업 목적·클라이언트·OS 입력이 필요 —
        # GET /assets는 그 입력을 받지 않으므로 항상 unknown을 명시한다.
        "support_status": {"status": "unknown"},
    }


def _json_list_field(row: dict[str, Any] | None, key: str) -> list[Any]:
    if not row:
        return []
    value = _json_field_value(row.get(key))
    return value if isinstance(value, list) else []


def _json_field_value(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return []
    return raw if raw is not None else []


def asset_extras(
    store: Store,
    organization_id: str,
    assets: list[dict[str, Any]],
    latest_versions: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """GET /assets 페이지 일괄 보강 — asset_id → {"description_ko",
    "recommendation"}.

    installed_version_ids는 페이지의 최신 버전 id 전체로 1회 조회한다
    (버전이 없는 자산은 ""로 빠진다)."""
    version_ids = [str(v.get("id") or "") for v in latest_versions.values() if v.get("id")]
    installed_ids = store.installed_asset_version_ids(organization_id, version_ids)
    extras: dict[str, dict[str, Any]] = {}
    for asset in assets:
        aid = str(asset.get("id") or "")
        version = latest_versions.get(aid)
        version_id = str((version or {}).get("id") or "")
        extras[aid] = {
            "description_ko": _completed_analysis_summary(store, organization_id, version_id),
            "recommendation": build_recommendation(
                store,
                organization_id,
                asset,
                version,
                installed_version_ids=installed_ids,
            ),
        }
    return extras
