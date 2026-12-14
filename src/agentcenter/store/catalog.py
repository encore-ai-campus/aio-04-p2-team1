# mypy: disable-error-code="attr-defined"
"""CatalogStoreMixin — artifact_refs + capability_records (07_DB_설계서 §4).

artifact_refs는 대용량 blob의 소유권·무결성 메타데이터다. 조직 범위 조회만
허용하고 다른 조직의 ref는 존재 자체를 노출하지 않는다(404 정책과 동일).
capability_records는 검증 수준별 플랫폼/커넥터 능력 원장이다.
"""

from __future__ import annotations

import uuid
from typing import Any

from .util import _iso, _now


def _new_id() -> str:
    return uuid.uuid4().hex


class CatalogStoreMixin:
    # ---- artifact_refs ----

    def create_artifact_ref(
        self,
        organization_id: str,
        *,
        storage_key: str,
        sha256: str,
        size_bytes: int = 0,
        media_type: str = "",
        retention_until: str | None = None,
        encryption_key_ref: str = "",
    ) -> dict[str, Any]:
        now = _iso(_now())
        aid = _new_id()
        with self.tx() as c:
            c.execute(
                "INSERT INTO artifact_refs(id,organization_id,storage_key,sha256,"
                "size_bytes,media_type,retention_until,encryption_key_ref,"
                "deleted_at,created_at) VALUES(?,?,?,?,?,?,?,?,NULL,?)",
                (
                    aid,
                    organization_id,
                    storage_key,
                    sha256,
                    int(size_bytes),
                    media_type,
                    retention_until,
                    encryption_key_ref,
                    now,
                ),
            )
        row = self._conn.execute("SELECT * FROM artifact_refs WHERE id=?", (aid,)).fetchone()
        assert row is not None
        return dict(row)

    def get_artifact_ref(self, artifact_id: str) -> dict[str, Any] | None:
        r = self._conn.execute("SELECT * FROM artifact_refs WHERE id=?", (artifact_id,)).fetchone()
        return dict(r) if r else None

    def get_artifact_ref_by_key(self, storage_key: str) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM artifact_refs WHERE storage_key=?", (storage_key,)
        ).fetchone()
        return dict(r) if r else None

    def list_artifact_refs(
        self,
        organization_id: str,
        *,
        include_deleted: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        from .util import _clamp_limit

        n = _clamp_limit(limit, default=100, maximum=500)
        sql = "SELECT * FROM artifact_refs WHERE organization_id=?"
        if not include_deleted:
            sql += " AND deleted_at IS NULL"
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        rows = self._conn.execute(sql, (organization_id, n)).fetchall()
        return [dict(r) for r in rows]

    def mark_artifact_deleted(self, artifact_id: str) -> bool:
        """삭제 표식 — 파일 본문 삭제는 artifact 저장소 계층이 수행한다.
        deleted_at이 찍힌 ref는 읽기 경로에서 404로 처리한다."""
        now = _iso(_now())
        with self.tx() as c:
            cur = c.execute(
                "UPDATE artifact_refs SET deleted_at=? WHERE id=? AND deleted_at IS NULL",
                (now, artifact_id),
            )
        return int(getattr(cur, "rowcount", 0) or 0) > 0

    # ---- capability_records ----

    def upsert_capability_record(
        self,
        *,
        organization_id: str = "",
        client_family: str,
        action: str,
        support_level: str,
        version_range: str = "",
        os: str = "",
        asset_type: str = "",
        evidence_ref: str = "",
        verified: bool = False,
    ) -> dict[str, Any]:
        """능력 레코드 upsert — (org, family, action, version_range, os, asset_type)
        자연키 기준. support_level: verified_auto/guided/manual/unsupported 등."""
        now = _iso(_now())
        rid = _new_id()
        with self.tx() as c:
            row = c.execute(
                "SELECT id FROM capability_records WHERE organization_id=?"
                " AND client_family=? AND action=? AND version_range=?"
                " AND os=? AND asset_type=?",
                (organization_id, client_family, action, version_range, os, asset_type),
            ).fetchone()
            if row is not None:
                rid = row["id"] if isinstance(row, dict) else row[0]
                c.execute(
                    "UPDATE capability_records SET support_level=?,"
                    " verified_at=?, evidence_ref=?, updated_at=? WHERE id=?",
                    (
                        support_level,
                        now if verified else None,
                        evidence_ref,
                        now,
                        rid,
                    ),
                )
            else:
                c.execute(
                    "INSERT INTO capability_records(id,organization_id,"
                    "client_family,version_range,os,asset_type,action,"
                    "support_level,verified_at,evidence_ref,created_at,updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        rid,
                        organization_id,
                        client_family,
                        version_range,
                        os,
                        asset_type,
                        action,
                        support_level,
                        now if verified else None,
                        evidence_ref,
                        now,
                        now,
                    ),
                )
        got = self._conn.execute("SELECT * FROM capability_records WHERE id=?", (rid,)).fetchone()
        assert got is not None
        return dict(got)

    def list_capability_records(
        self,
        *,
        organization_id: str = "",
        client_family: str = "",
        action: str = "",
        support_level: str = "",
        os: str = "",
        asset_type: str = "",
        version: str = "",
        include_global: bool = True,
    ) -> list[dict[str, Any]]:
        """능력 조회 — 조직 레코드 + (include_global이면) 전역 레코드.

        org 레코드가 전역을 덮어쓴다(동일 자연키에서 org 우선)."""
        sql = "SELECT * FROM capability_records WHERE 1=1"
        params: list[Any] = []
        org_clause = ""
        if include_global and organization_id:
            org_clause = " AND (organization_id=? OR organization_id='')"
            params.append(organization_id)
        elif organization_id:
            org_clause = " AND organization_id=?"
            params.append(organization_id)
        sql += org_clause
        for col, val in (
            ("client_family", client_family),
            ("action", action),
            ("support_level", support_level),
            ("os", os),
            ("asset_type", asset_type),
        ):
            if val:
                sql += f" AND {col}=?"
                params.append(val)
        if version:
            # version_range는 '>=1.0,<2.0' 같은 범위 문자열 — 단순 비교로
            # 충분하지 않으므로 호출부가 범위 매칭을 추가로 수행한다.
            pass
        rows = self._conn.execute(sql + " ORDER BY updated_at DESC", params).fetchall()
        return [dict(r) for r in rows]
