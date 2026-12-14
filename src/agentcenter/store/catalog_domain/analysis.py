# mypy: disable-error-code="attr-defined"
"""CatalogAnalysisStoreMixin — readme_analyses·scan_reports 도메인 (07_DB §4).

catalog_domain 패키지 분할의 일부 — CatalogDomainStoreMixin의
readme_analyses / scan_reports 섹션."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from ..util import _iso, _now
from ._common import _json_list, _new_id


class CatalogAnalysisStoreMixin:
    # ---- readme_analyses ----

    def create_readme_analysis(
        self,
        *,
        organization_id: str,
        asset_version_id: str,
        language: str = "",
        source_hash: str = "",
        source_link: str = "",
        covered_ranges: Any = None,
        summary: str = "",
        translation: str = "",
        model_version: str = "",
        job_id: str = "",
        status: str = "queued",
    ) -> dict[str, Any]:
        aid = _new_id()
        with self.tx(immediate=True) as c:
            if self._pg:
                # Serialize writers for the same version across PostgreSQL workers.
                c.execute(
                    "SELECT id FROM asset_versions WHERE id=? FOR UPDATE", (asset_version_id,)
                )
            latest = c.execute(
                "SELECT MAX(created_at) FROM readme_analyses"
                " WHERE organization_id=? AND asset_version_id=?",
                (organization_id, asset_version_id),
            ).fetchone()[0]
            now_dt = _now()
            if latest:
                previous = datetime.fromisoformat(latest)
                if now_dt <= previous:
                    now_dt = previous + timedelta(microseconds=1)
            now = _iso(now_dt)
            c.execute(
                "INSERT INTO readme_analyses(id,organization_id,asset_version_id,"
                "language,source_hash,source_link,covered_ranges,summary,"
                "translation,model_version,job_id,status,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    aid,
                    organization_id,
                    asset_version_id,
                    language,
                    source_hash,
                    source_link,
                    _json_list(covered_ranges),
                    summary,
                    translation,
                    model_version,
                    job_id,
                    status,
                    now,
                ),
            )
        row = self._conn.execute("SELECT * FROM readme_analyses WHERE id=?", (aid,)).fetchone()
        assert row is not None
        return dict(row)

    def get_readme_analysis(self, analysis_id: str) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM readme_analyses WHERE id=?", (analysis_id,)
        ).fetchone()
        return dict(r) if r else None

    def list_readme_analyses(
        self,
        organization_id: str,
        *,
        asset_version_id: str = "",
        status: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        from ..util import _clamp_limit

        n = _clamp_limit(limit, default=100, maximum=1000)
        sql = "SELECT * FROM readme_analyses WHERE organization_id=?"
        params: list[Any] = [organization_id]
        if asset_version_id:
            sql += " AND asset_version_id=?"
            params.append(asset_version_id)
        if status:
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(n)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def update_readme_analysis(
        self,
        analysis_id: str,
        *,
        status: str | None = None,
        covered_ranges: Any = None,
        summary: str | None = None,
        translation: str | None = None,
        model_version: str | None = None,
        job_id: str | None = None,
    ) -> dict[str, Any] | None:
        """분석 상태/결과 갱신 — asset_version_id·source_hash 등 입력 결합
        필드는 갱신 대상이 아니다(불변 입력 보존)."""
        sets: list[str] = []
        params: list[Any] = []
        if status is not None:
            sets.append("status=?")
            params.append(status)
        if covered_ranges is not None:
            sets.append("covered_ranges=?")
            params.append(_json_list(covered_ranges))
        if summary is not None:
            sets.append("summary=?")
            params.append(summary)
        if translation is not None:
            sets.append("translation=?")
            params.append(translation)
        if model_version is not None:
            sets.append("model_version=?")
            params.append(model_version)
        if job_id is not None:
            sets.append("job_id=?")
            params.append(job_id)
        if not sets:
            return self.get_readme_analysis(analysis_id)
        with self.tx() as c:
            c.execute(
                f"UPDATE readme_analyses SET {', '.join(sets)} WHERE id=?",  # noqa: S608 — sets는 고정 컬럼명
                [*params, analysis_id],
            )
        return self.get_readme_analysis(analysis_id)

    # ---- scan_reports ----

    def create_scan_report(
        self,
        *,
        organization_id: str,
        asset_version_id: str,
        content_hash: str = "",
        rule_version: str = "",
        status: str = "queued",
        risk: str = "unknown",
        completeness: str = "unknown",
        findings: Any = None,
        uninspected: Any = None,
        job_id: str = "",
        finding_count: int = 0,
        findings_truncated: bool = False,
    ) -> dict[str, Any]:
        """스캔 결과 행 — content_hash·rule_version은 검사 대상 결합 키로
        갱신하지 않는다(해시/규칙 변경 시 새 행 = 재검사, UT-014)."""
        now = _iso(_now())
        sid = _new_id()
        with self.tx() as c:
            c.execute(
                "INSERT INTO scan_reports(id,organization_id,asset_version_id,"
                "content_hash,rule_version,status,risk,completeness,findings,"
                "uninspected,job_id,finding_count,findings_truncated,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    sid,
                    organization_id,
                    asset_version_id,
                    content_hash,
                    rule_version,
                    status,
                    risk,
                    completeness,
                    _json_list(findings),
                    _json_list(uninspected),
                    job_id,
                    int(finding_count),
                    1 if findings_truncated else 0,
                    now,
                ),
            )
        row = self._conn.execute("SELECT * FROM scan_reports WHERE id=?", (sid,)).fetchone()
        assert row is not None
        return dict(row)

    def get_scan_report(self, scan_id: str) -> dict[str, Any] | None:
        r = self._conn.execute("SELECT * FROM scan_reports WHERE id=?", (scan_id,)).fetchone()
        return dict(r) if r else None

    def get_scan_report_by_job(self, organization_id: str, job_id: str) -> dict[str, Any] | None:
        """job_id로 스캔 보고서 직접 조회 — job.resource_id가 자산 버전 id인
        구버전 잡과 scan_id인 신버전 잡 모두 커버한다(스캐너 폴백용)."""
        r = self._conn.execute(
            "SELECT * FROM scan_reports WHERE organization_id=? AND job_id=?"
            " ORDER BY created_at DESC, id DESC LIMIT 1",
            (organization_id, job_id),
        ).fetchone()
        return dict(r) if r else None

    def list_scan_reports(
        self,
        organization_id: str,
        *,
        asset_version_id: str = "",
        status: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        from ..util import _clamp_limit

        n = _clamp_limit(limit, default=100, maximum=1000)
        sql = "SELECT * FROM scan_reports WHERE organization_id=?"
        params: list[Any] = [organization_id]
        if asset_version_id:
            sql += " AND asset_version_id=?"
            params.append(asset_version_id)
        if status:
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(n)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def update_scan_report(
        self,
        scan_id: str,
        *,
        status: str | None = None,
        risk: str | None = None,
        completeness: str | None = None,
        findings: Any = None,
        uninspected: Any = None,
        finding_count: int | None = None,
        findings_truncated: bool | None = None,
    ) -> dict[str, Any] | None:
        """스캔 상태/결과 갱신 — content_hash·rule_version·asset_version_id는
        불변 입력이므로 갱신 대상에서 제외한다."""
        sets: list[str] = []
        params: list[Any] = []
        if status is not None:
            sets.append("status=?")
            params.append(status)
        if risk is not None:
            sets.append("risk=?")
            params.append(risk)
        if completeness is not None:
            sets.append("completeness=?")
            params.append(completeness)
        if findings is not None:
            sets.append("findings=?")
            params.append(_json_list(findings))
        if uninspected is not None:
            sets.append("uninspected=?")
            params.append(_json_list(uninspected))
        if finding_count is not None:
            sets.append("finding_count=?")
            params.append(int(finding_count))
        if findings_truncated is not None:
            sets.append("findings_truncated=?")
            params.append(1 if findings_truncated else 0)
        if not sets:
            return self.get_scan_report(scan_id)
        with self.tx() as c:
            c.execute(
                f"UPDATE scan_reports SET {', '.join(sets)} WHERE id=?",  # noqa: S608 — sets는 고정 컬럼명
                [*params, scan_id],
            )
        return self.get_scan_report(scan_id)
