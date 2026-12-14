"""Shared row/value helpers for store mixins."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any

_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def clean_scope_id(scope_id: str) -> str:
    """scope_id 정규화 — 제어문자 제거(로그 위조 방지) + 길이 제한."""
    return _CTRL_CHARS_RE.sub("", str(scope_id or "")).strip()[:200]


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _dt(s: str | None) -> datetime | None:
    """ISO 문자열 → datetime. naive는 UTC로 해석한다.

    서버가 쓰는 타임스탬프는 전부 UTC라 tz 마커가 빠진 행(수동 삽입 사고)도
    UTC 의미뿐이다. 그대로 naive를 반환하면 aware와의 비교가 TypeError로
    크래시해 요청 전체가 500이 된다."""
    if not s:
        return None
    dt = datetime.fromisoformat(s)
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt


def _loads(s: str) -> dict[str, Any]:
    try:
        v = json.loads(s)
        return v if isinstance(v, dict) else {}
    except json.JSONDecodeError:
        return {}


def _loads_list(s: str) -> list[Any]:
    try:
        v = json.loads(s)
        return v if isinstance(v, list) else []
    except json.JSONDecodeError:
        return []


def _clamp_limit(limit: Any, default: int = 50, maximum: int = 1000) -> int:
    """LIMIT 파라미터 정규화 — 음수/비정수/None이 SQLite `LIMIT -1`(무제한)
    반환으로 이어지지 않도록 최소 1·최대 maximum로 클램프한다."""
    try:
        n = int(limit)
    except (TypeError, ValueError):
        n = default
    return max(1, min(n, maximum))
