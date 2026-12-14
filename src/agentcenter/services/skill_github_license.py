"""스킬 매니저 표시용 GitHub license — radar 스냅샷 기반 조회.

로컬 frontmatter/catalog license가 없는 스킬에 GitHub에서 이미 수집해 둔
radar_items.license를 붙인다. 저장소를 추측하지 않고, 저장소명 마지막
컴포넌트가 스킬 이름과 정확히(대소문자 무시) 일치할 때만 채택한다.

표시 전용이다. ``skills.license``(수집기 소유)와
``asset_matches[].license_state``(동의 게이트용)는 절대 덮어쓰지 않는다.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from .personal_install import UNKNOWN_LICENSES

logger = logging.getLogger("agentcenter.services.skill_github_license")

# SPDX 표기: 알파벳/숫자/점/하이플러스만. 세미콜론·공백 등은 거부(주입 방지).
_SPDX_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+-]{0,63}\Z")


def clean_github_license(value: Any) -> str:
    """radar에 저장된 license 문자열을 표시 가능한 SPDX ID로 정규화."""
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or text.lower() in UNKNOWN_LICENSES or not _SPDX_RE.fullmatch(text):
        return ""
    return text


def _clean_radar_text(value: Any, limit: int) -> str:
    """외부 GitHub/Radar 텍스트를 표시용으로 정제 — 제어문자 제거 + 길이 상한."""
    if not isinstance(value, str):
        return ""
    text = "".join(ch if ch >= " " or ch in "\n\t" else " " for ch in value).strip()
    return text[:limit]


def _attach_cached_lookups(store: Any, items: list[dict[str, Any]]) -> None:
    """실시간 조회 캐시(skill_license_lookup)를 radar 미매칭 item에 부착한다.

    radar 스냅샷에 없는 스킬의 GitHub license는 worker sweep이 미리 조회해
    둔 캐시에서만 읽는다 — 읽기 경로에서 네트워크 호출은 절대 하지 않는다.
    radar와 같은 ``github_license``/``github_repo`` 필드에 싣는다."""
    try:
        cached = store.skill_license_lookup_all()
    except Exception:
        logger.warning("skill license lookup cache read failed", exc_info=True)
        return
    if not cached:
        return
    for item in items:
        # radar가 이미 license를 붙였거나, radar repo만 매칭된 경우는 건드리지
        # 않는다 — repo A(radar) 라벨에 repo B(조회 캐시)의 license를 섞어
        # 표시하지 않기 위함이다.
        if item.get("github_license") or item.get("github_repo"):
            continue
        name = str(item.get("name") or "").strip().lower()
        hit = cached.get(name)
        if not hit:
            continue
        license_value = clean_github_license(hit.get("license"))
        if not license_value:
            continue
        item["github_license"] = license_value
        repo = _clean_radar_text(hit.get("repo"), 200)
        if repo:
            item["github_repo"] = repo


def attach_github_licenses(store: Any, items: list[dict[str, Any]]) -> None:
    """표시 전용 radar 기여 필드를 item에 부착한다.

    ``github_license``/``github_repo``(license)와 ``radar_description``/
    ``radar_summary``/``radar_topics``/``radar_stars``(기타 정보). 기존
    ``license``/``description`` 등 수집기 소유 필드는 건드리지 않는다.
    radar 스냅샷과 조회 캐시만 읽으므로 네트워크·토큰·레이트리밋이 관여하지 않는다."""
    by_basename = store.radar_licenses_by_repo_basename()
    if not by_basename:
        _attach_cached_lookups(store, items)
        return
    for item in items:
        name = str(item.get("name") or "").strip().lower()
        hit = by_basename.get(name)
        if not hit:
            continue
        item["github_repo"] = hit.get("repo") or ""
        license_value = clean_github_license(hit.get("license"))
        if license_value:
            item["github_license"] = license_value
        description = _clean_radar_text(hit.get("description"), 2000)
        if description:
            item["radar_description"] = description
        summary = _clean_radar_text(hit.get("summary_ko") or hit.get("summary_en"), 1000)
        if summary:
            item["radar_summary"] = summary
        topics_value = hit.get("topics_json")
        if isinstance(topics_value, str):
            try:
                topics = json.loads(topics_value)
            except (TypeError, ValueError):
                topics = []
        else:
            topics = []
        if isinstance(topics, list):
            clean_topics = [_clean_radar_text(t, 128) for t in topics[:64]]
            clean_topics = [t for t in clean_topics if t]
            if clean_topics:
                item["radar_topics"] = clean_topics
        stars = hit.get("stars")
        if isinstance(stars, int) and stars >= 0:
            item["radar_stars"] = stars
    _attach_cached_lookups(store, items)
