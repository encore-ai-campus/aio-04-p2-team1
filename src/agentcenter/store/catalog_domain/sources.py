# mypy: disable-error-code="attr-defined"
"""CatalogSourcesStoreMixin — sources(승인 출처) 도메인 (07_DB §4).

catalog_domain 패키지 분할의 일부 — CatalogDomainStoreMixin의 sources 섹션."""

from __future__ import annotations

from typing import Any

from ..util import _iso, _now
from ._common import _new_id


class CatalogSourcesStoreMixin:
    # ---- sources ----

    def create_source(
        self,
        *,
        organization_id: str = "",
        source_url: str,
        allowed: bool = False,
        source_type: str = "",
        policy_version: str = "",
    ) -> dict[str, Any]:
        """승인 출처 등록 — organization_id=''는 공개 카탈로그."""
        now = _iso(_now())
        sid = _new_id()
        with self.tx() as c:
            c.execute(
                "INSERT INTO sources(id,organization_id,source_url,allowed,"
                "source_type,policy_version,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (
                    sid,
                    organization_id,
                    source_url,
                    1 if allowed else 0,
                    source_type,
                    policy_version,
                    now,
                    now,
                ),
            )
        row = self._conn.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone()
        assert row is not None
        return dict(row)

    def get_source(self, source_id: str) -> dict[str, Any] | None:
        r = self._conn.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
        return dict(r) if r else None

    def list_sources(
        self,
        organization_id: str,
        *,
        include_public: bool = True,
        allowed_only: bool = False,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """조직 출처 + (include_public이면) 공개 카탈로그 출처."""
        from ..util import _clamp_limit

        n = _clamp_limit(limit, default=200, maximum=1000)
        sql = "SELECT * FROM sources WHERE 1=1"
        params: list[Any] = []
        if include_public and organization_id:
            sql += " AND (organization_id=? OR organization_id='')"
            params.append(organization_id)
        elif organization_id:
            sql += " AND organization_id=?"
            params.append(organization_id)
        else:
            sql += " AND organization_id=''"
        if allowed_only:
            sql += " AND allowed=1"
        sql += " ORDER BY created_at ASC, id ASC LIMIT ?"
        params.append(n)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def find_source_by_url(self, organization_id: str, source_url: str) -> dict[str, Any] | None:
        """org 또는 공개 카탈로그의 출처를 URL로 조회 — org 소유 행을 우선."""
        rows = self._conn.execute(
            "SELECT * FROM sources WHERE source_url=?"
            " AND (organization_id=? OR organization_id='')",
            (source_url, organization_id),
        ).fetchall()
        if not rows:
            return None
        org_rows = [r for r in rows if str(r["organization_id"] or "") == organization_id]
        pick = org_rows[0] if org_rows else rows[0]
        return dict(pick)
