"""catalog 패키지 공통 상수·로거·JSON 헬퍼.

분할 전 services/catalog.py 모듈 레벨 정의를 그대로 옮긴다 —
로거 이름("agentcenter.services.catalog")과 JOB_KIND 값은 불변."""

from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger("agentcenter.services.catalog")

JOB_KIND = "asset_import"


def _safe_json_loads(text: str) -> dict[str, Any]:
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}
