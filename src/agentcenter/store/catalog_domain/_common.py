"""CatalogDomainStoreMixin 공통 헬퍼 — id 생성·JSON 컬럼 직렬화·LIKE 이스케이프."""

from __future__ import annotations

import json
import uuid
from typing import Any


def _new_id() -> str:
    return uuid.uuid4().hex


def _json_list(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value if value is not None else [], ensure_ascii=False)


def _json_obj(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value if value is not None else {}, ensure_ascii=False)


def _like_escape(value: str) -> str:
    """LIKE 패턴용 와일드카드 이스케이프 — ESCAPE '\\' 절과 짝을 이룬다.

    사용자 query의 %/_가 와일드카드로 해석되지 않게 백슬래시를 먼저
    이스케이프한다(SQLite/PostgreSQL 공통 문법)."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


_LIKE_SQL = " LIKE ? ESCAPE '\\'"
