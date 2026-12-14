"""RuntimeDomainStoreMixin 공통 헬퍼 — id 생성·JSON 컬럼 직렬화.

`_new_id`는 관제 observability 헬퍼를, limit/시각 헬퍼는 util을 그대로
재사용한다(분할 전 runtime_domain.py와 동일 출처)."""

from __future__ import annotations

import json
from typing import Any

from ..observability._common import _new_id
from ..util import _clamp_limit, _iso, _now

__all__ = ["_clamp_limit", "_iso", "_j", "_new_id", "_now"]


def _j(value: Any, default: str) -> str:
    """list/dict → JSON 문자열. 이미 문자열이면 그대로, None/기타는 default."""
    if isinstance(value, str):
        return value
    if value is None:
        return default
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return default
