"""로컬 수집기(org) config 문서 검증·정규화·버전 발급 — spec 009 US2.

contracts/collector-config.md가 유일한 스키마 기준이다. 서버는 PUT 본문의
config를 ``normalize_config()``로 정규화해 저장하고, 수집기 측
(``connector/pc_config.py``)도 같은 규칙으로 재검증한다 — 알려진 키·범위·
기본값이 양쪽에서 일치해야 hot-reload 의미가 어긋나지 않는다.

규칙(data-model.md `collector_configs.config_json`):

- 알 수 없는 최상위 키·소스 키는 무시한다(전방 호환).
- ``sources``는 알려진 5종(claude/codex/gemini/devin/local_agent)만 bool로
  취급하고, 나머지는 버린다. bool이 아닌 값·누락은 기본값(True)으로 대체.
- ``poll_seconds``/``heartbeat_seconds``는 10~3600초로 클램프한다.
  숫자가 아니거나 bool이면 기본값(30/60)으로 대체한다.
- ``skill_actions.enabled``는 bool, 그 외 형태는 기본값(True).
- ``min_agent_version``은 64자 이하 문자열, 아니면 기본값 "0.1.0".
- version은 서버가 발급하는 단조 증가 값 — PUT마다 이전 version+1.
"""

from __future__ import annotations

import json
from typing import Any

from ..store.db import Store

# 알려진 수집 소스 — contracts/collector-config.md의 sources 맵 키.
KNOWN_SOURCES: tuple[str, ...] = ("claude", "codex", "gemini", "devin", "local_agent")

POLL_SECONDS_MIN = 10
POLL_SECONDS_MAX = 3600
DEFAULT_POLL_SECONDS = 30
DEFAULT_HEARTBEAT_SECONDS = 60
DEFAULT_MIN_AGENT_VERSION = "0.1.0"
_MIN_AGENT_VERSION_MAX_LEN = 64


def default_config() -> dict[str, Any]:
    """모든 소스 enabled인 기본 config 문서 — org 행이 없을 때 반환."""
    return normalize_config(None)


def normalize_config(raw: Any) -> dict[str, Any]:
    """임의 입력을 계약 스키마의 정규화본으로 변환한다.

    필드 단위 fail-safe — 깨진 필드만 기본값으로 대체하고 나머지는
    유지한다. dict가 아닌 입력은 전체 기본값을 반환한다."""
    src = raw if isinstance(raw, dict) else {}

    sources_raw = src.get("sources")
    sources: dict[str, bool] = {}
    for name in KNOWN_SOURCES:
        v = sources_raw.get(name) if isinstance(sources_raw, dict) else None
        # bool만 신뢰 — "false" 문자열·0 같은 비-bool은 기본값(True)으로.
        sources[name] = v if isinstance(v, bool) else True

    skill_raw = src.get("skill_actions")
    skill_enabled_raw = skill_raw.get("enabled") if isinstance(skill_raw, dict) else None
    skill_actions = {"enabled": skill_enabled_raw if isinstance(skill_enabled_raw, bool) else True}

    # spec 011 — usage HUD 리포터. 서버가 키를 내려보내지 않아도 기본 활성.
    hud_raw = src.get("usage_hud")
    hud_enabled_raw = hud_raw.get("enabled") if isinstance(hud_raw, dict) else None
    usage_hud = {"enabled": hud_enabled_raw if isinstance(hud_enabled_raw, bool) else True}

    min_ver = src.get("min_agent_version")
    if not isinstance(min_ver, str) or not min_ver.strip():
        min_agent_version = DEFAULT_MIN_AGENT_VERSION
    else:
        min_agent_version = min_ver.strip()[:_MIN_AGENT_VERSION_MAX_LEN]

    return {
        "min_agent_version": min_agent_version,
        "sources": sources,
        "poll_seconds": _clamp_seconds(src.get("poll_seconds"), DEFAULT_POLL_SECONDS),
        "heartbeat_seconds": _clamp_seconds(
            src.get("heartbeat_seconds"), DEFAULT_HEARTBEAT_SECONDS
        ),
        "skill_actions": skill_actions,
        "usage_hud": usage_hud,
    }


def _clamp_seconds(value: Any, default: int) -> int:
    """poll/heartbeat 초 — 숫자(int/float, bool 제외)만 받고 10~3600 클램프."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return int(min(POLL_SECONDS_MAX, max(POLL_SECONDS_MIN, int(value))))


def _changed_keys(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """정규화된 두 config의 차이를 점 표기 경로 목록으로 반환한다(감사 details용)."""
    changed: list[str] = []
    for key in ("min_agent_version", "poll_seconds", "heartbeat_seconds"):
        if old.get(key) != new.get(key):
            changed.append(key)
    old_skill = old.get("skill_actions") or {}
    new_skill = new.get("skill_actions") or {}
    if old_skill.get("enabled") != new_skill.get("enabled"):
        changed.append("skill_actions.enabled")
    old_hud = old.get("usage_hud") or {}
    new_hud = new.get("usage_hud") or {}
    if old_hud.get("enabled") != new_hud.get("enabled"):
        changed.append("usage_hud.enabled")
    old_src = old.get("sources") or {}
    new_src = new.get("sources") or {}
    for name in KNOWN_SOURCES:
        if old_src.get(name) != new_src.get(name):
            changed.append(f"sources.{name}")
    return sorted(changed)


def config_document(store: Store, organization_id: str) -> dict[str, Any]:
    """조직의 유효 config 문서 — 행이 없으면 version=1 기본 문서를 반환한다.

    반환: {version, config, updated_by, updated_at}. updated_by/updated_at은
    가상 기본 문서에서 None이다(404가 아니라 계약상 정상 응답)."""
    row = store.get_collector_config(organization_id)
    if row is None:
        return {
            "version": 1,
            "config": default_config(),
            "updated_by": None,
            "updated_at": None,
        }
    raw: Any = {}
    try:
        parsed = json.loads(str(row.get("config_json") or "{}"))
        if isinstance(parsed, dict):
            raw = parsed
    except (TypeError, ValueError):
        raw = {}
    try:
        version = int(row.get("version") or 1)
    except (TypeError, ValueError):
        version = 1
    return {
        "version": version,
        "config": normalize_config(raw),
        "updated_by": row.get("updated_by"),
        "updated_at": row.get("updated_at"),
    }


def self_config_document(store: Store, organization_id: str) -> dict[str, Any]:
    """GET /connectors/self/config 응답 — {version, config, updated_at}만."""
    doc = config_document(store, organization_id)
    return {
        "version": doc["version"],
        "config": doc["config"],
        "updated_at": doc["updated_at"],
    }


def update_config(
    store: Store,
    organization_id: str,
    raw_config: Any,
    *,
    updated_by: str,
) -> dict[str, Any]:
    """PUT /collector-config 처리 — 정규화 → version+1 upsert.

    반환: {version, config, updated_at, changed_keys}. changed_keys는
    이전 정규화본 대비 달라진 점 표기 경로 목록(감사 details용)."""
    new_config = normalize_config(raw_config)
    old_doc = config_document(store, organization_id)
    old_version = int(old_doc["version"])
    # version은 저장 시 DB가 원자적으로 +1 한다(store upsert의
    # ON CONFLICT 경로) — 여기서는 INSERT용 초기값과 changed_keys
    # 계산에만 old_version을 쓴다. 실제 version은 반환 row에서 읽는다.
    changed = _changed_keys(old_doc["config"], new_config)
    row = store.upsert_collector_config(
        organization_id,
        json.dumps(new_config, ensure_ascii=False),
        version=old_version + 1,
        updated_by=updated_by,
    )
    return {
        "version": int(row.get("version") or old_version + 1),
        "config": new_config,
        "updated_at": row.get("updated_at"),
        "changed_keys": changed,
    }
