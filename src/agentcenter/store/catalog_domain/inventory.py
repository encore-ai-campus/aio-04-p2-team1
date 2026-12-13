# mypy: disable-error-code="attr-defined"
"""CatalogInventoryStoreMixin — inventory_snapshots·installed_assets·조회 보조.

catalog_domain 패키지 분할의 일부 — CatalogDomainStoreMixin의
inventory_snapshots / installed_assets / inventory 조회 보조 섹션."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from ..util import _dt, _iso, _now
from ._common import _json_list, _json_obj, _new_id


class CatalogInventoryStoreMixin:
    # ---- inventory_snapshots / installed_assets ----

    def create_inventory_snapshot(
        self,
        *,
        organization_id: str,
        machine_id: str,
        client_id: str = "",
        project_id: str = "",
        scope: str = "",
        configuration_hash: str = "",
        observed_at: str | None = None,
        entries: Any = None,
    ) -> dict[str, Any]:
        """불변 스냅샷 생성 — received_at은 서버 수신 시각(UTC ISO)."""
        sid = _new_id()
        with self.tx(immediate=True) as c:
            # 존재하지 않는 machine ID도 허용하는 저장 계약이므로 부모 행
            # 대신 조직/머신별 트랜잭션 잠금을 사용한다(PG).
            if self._pg:
                c.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(?), hashtext(?))",
                    (f"inventory:{organization_id}", machine_id),
                )
            previous = c.execute(
                "SELECT received_at FROM inventory_snapshots"
                " WHERE organization_id=? AND machine_id=?"
                " ORDER BY received_at DESC, id DESC LIMIT 1",
                (organization_id, machine_id),
            ).fetchone()
            now_dt = _now()
            if previous is not None:
                previous_dt = _dt(previous["received_at"])
                if previous_dt is not None and now_dt <= previous_dt:
                    now_dt = previous_dt + timedelta(microseconds=1)
            now = _iso(now_dt)
            c.execute(
                "INSERT INTO inventory_snapshots(id,organization_id,machine_id,"
                "client_id,project_id,scope,configuration_hash,observed_at,"
                "received_at,entries) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    sid,
                    organization_id,
                    machine_id,
                    client_id,
                    project_id,
                    scope,
                    configuration_hash,
                    observed_at,
                    now,
                    _json_list(entries),
                ),
            )
        row = self._conn.execute("SELECT * FROM inventory_snapshots WHERE id=?", (sid,)).fetchone()
        assert row is not None
        return dict(row)

    def get_inventory_snapshot(self, snapshot_id: str) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM inventory_snapshots WHERE id=?", (snapshot_id,)
        ).fetchone()
        return dict(r) if r else None

    def list_inventory_snapshots(
        self,
        organization_id: str,
        *,
        machine_id: str = "",
        client_id: str = "",
        project_id: str = "",
        limit: int = 50,
        cursor: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """스냅샷 목록 — received_at,id DESC keyset(최신 우선)."""
        from ..util import _clamp_limit

        n = _clamp_limit(limit, default=50, maximum=1000)
        sql = "SELECT * FROM inventory_snapshots WHERE organization_id=?"
        params: list[Any] = [organization_id]
        for col, val in (
            ("machine_id", machine_id),
            ("client_id", client_id),
            ("project_id", project_id),
        ):
            if val:
                sql += f" AND {col}=?"
                params.append(val)
        if cursor is not None:
            ts, sid = cursor
            sql += " AND (received_at < ? OR (received_at = ? AND id < ?))"
            params += [ts, ts, sid]
        sql += " ORDER BY received_at DESC, id DESC LIMIT ?"
        params.append(n + 1)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows[:n]]

    def create_installed_assets(
        self,
        snapshot_id: str,
        entries: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """스냅샷의 설치 자산 일괄 투영 — snapshot의 organization_id를 상속.

        entries 각 행 키: asset_version_id?, native_id, enabled?,
        auth_binding_ref?, scope?, evidence?. 한 tx로 삽입한다."""
        snap = self.get_inventory_snapshot(snapshot_id)
        if snap is None:
            raise ValueError(f"inventory snapshot not found: {snapshot_id}")
        org_id = str(snap["organization_id"])
        now = _iso(_now())
        created: list[dict[str, Any]] = []
        ids = [_new_id() for _ in entries]
        with self.tx() as c:
            for iid, entry in zip(ids, entries, strict=True):
                c.execute(
                    "INSERT INTO installed_assets(id,organization_id,snapshot_id,"
                    "asset_version_id,native_id,enabled,auth_binding_ref,scope,"
                    "evidence,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        iid,
                        org_id,
                        snapshot_id,
                        str(entry.get("asset_version_id") or ""),
                        str(entry.get("native_id") or ""),
                        1 if entry.get("enabled", True) else 0,
                        str(entry.get("auth_binding_ref") or ""),
                        str(entry.get("scope") or ""),
                        _json_obj(entry.get("evidence")),
                        now,
                    ),
                )
        for iid in ids:
            row = self._conn.execute("SELECT * FROM installed_assets WHERE id=?", (iid,)).fetchone()
            if row is not None:
                created.append(dict(row))
        return created

    def list_installed_assets(
        self,
        organization_id: str,
        *,
        snapshot_id: str = "",
        machine_id: str = "",
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        """설치 자산 조회 — snapshot_id 또는 machine_id(스냅샷 조인)로 필터.

        machine_id 필터는 해당 머신의 최신 스냅샷이 아니라 조직 내 모든
        스냅샷의 행을 반환한다 — '현재 설치' 해석은 서비스 계층 책임."""
        from ..util import _clamp_limit

        n = _clamp_limit(limit, default=1000, maximum=10000)
        sql = (
            "SELECT ia.* FROM installed_assets ia"
            " JOIN inventory_snapshots s ON s.id = ia.snapshot_id"
            " WHERE ia.organization_id=?"
        )
        params: list[Any] = [organization_id]
        if snapshot_id:
            sql += " AND ia.snapshot_id=?"
            params.append(snapshot_id)
        if machine_id:
            sql += " AND s.machine_id=?"
            params.append(machine_id)
        sql += " ORDER BY ia.created_at ASC, ia.id ASC LIMIT ?"
        params.append(n)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    # ---- inventory 조회 보조 (US2 — GET /inventory·검색 추천 조인용) ----

    def list_inventory_items(
        self,
        organization_id: str,
        *,
        machine_id: str = "",
        project_id: str = "",
        include_retired_machine: bool = False,
        limit: int = 10000,
    ) -> list[dict[str, Any]]:
        """설치 자산 + 소속 스냅샷 메타데이터 조인 목록 (GET /inventory 원천).

        '현재 설치' 해석(머신별 최신 스냅샷 선택)·페이지네이션은 서비스
        계층 책임 — 여기서는 필터된 전체 후보를 received_at DESC,
        ia.id DESC 정렬로 반환한다. 스냅샷 컬럼은 snapshot_* 접두사로
        구분해 installed_assets의 동명 컬럼(scope 등)과 충돌하지 않게 한다.
        include_retired_machine은 명시적 tombstone 이력 조회 전용이다 — 기본
        fleet 현재 목록에서는 retired 머신을 계속 숨긴다."""
        from ..util import _clamp_limit

        n = _clamp_limit(limit, default=10000, maximum=50000)
        sql = (
            "SELECT ia.*, s.machine_id AS snapshot_machine_id,"
            " s.client_id AS snapshot_client_id,"
            " s.project_id AS snapshot_project_id,"
            " s.scope AS snapshot_scope, s.configuration_hash,"
            " s.observed_at, s.received_at"
            " FROM installed_assets ia"
            " JOIN inventory_snapshots s ON s.id = ia.snapshot_id"
            " LEFT JOIN machines m ON m.id = s.machine_id"
            " AND m.organization_id = ia.organization_id"
            " WHERE ia.organization_id=?"
        )
        if not include_retired_machine:
            sql += " AND (m.id IS NULL OR m.retired_at IS NULL)"
        params: list[Any] = [organization_id]
        if machine_id:
            sql += " AND s.machine_id=?"
            params.append(machine_id)
        if project_id:
            sql += " AND s.project_id=?"
            params.append(project_id)
        sql += " ORDER BY s.received_at DESC, ia.id DESC LIMIT ?"
        params.append(n)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def find_asset_version_by_hash(
        self,
        organization_id: str,
        content_hash: str,
        *,
        name: str = "",
    ) -> dict[str, Any] | None:
        """스냅샷 entry의 content_hash → 등록 asset_version (T027 매핑).

        조직 자산 + 공개 카탈로그만 대상 — 다른 조직 버전으로의 연결은
        테넌트 경계를 넘으므로 허용하지 않는다. 같은 hash가 여러 자산에
        있으면 entry name과 일치하는 자산을 우선하고, 그래도 복수면
        최신 버전을 고른다(모호성은 evidence에 원본 값을 보존해 추적)."""
        if not content_hash:
            return None
        sql = (
            "SELECT av.* FROM asset_versions av"
            " JOIN assets a ON a.id = av.asset_id"
            " WHERE av.content_hash=? AND (a.organization_id=? OR a.organization_id='')"
        )
        params: list[Any] = [content_hash, organization_id]
        if name:
            sql += (
                " ORDER BY CASE WHEN lower(a.name)=lower(?) THEN 0 ELSE 1 END,"
                " av.created_at DESC, av.id DESC LIMIT 1"
            )
            params.append(name)
        else:
            sql += " ORDER BY av.created_at DESC, av.id DESC LIMIT 1"
        r = self._conn.execute(sql, params).fetchone()
        return dict(r) if r else None

    def installed_asset_version_ids(
        self,
        organization_id: str,
        asset_version_ids: list[str],
    ) -> set[str]:
        """조직의 installed_assets에 존재하는 asset_version_id 집합.

        GET /assets 추천의 'already_installed' 근거용 배치 조회 —
        IN 절 플레이스홀더만 사용(값은 전부 바인딩)."""
        ids = [str(v) for v in asset_version_ids if v]
        if not ids:
            return set()
        marks = ",".join("?" for _ in ids)
        rows = self._conn.execute(
            "SELECT DISTINCT asset_version_id FROM installed_assets"  # noqa: S608 — marks는 '?' 플레이스홀더 반복
            f" WHERE organization_id=? AND asset_version_id IN ({marks})",
            [organization_id, *ids],
        ).fetchall()
        return {str(r["asset_version_id"]) for r in rows}
