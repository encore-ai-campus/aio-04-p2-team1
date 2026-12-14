# mypy: disable-error-code="attr-defined"
"""ConflictDomainStoreMixin — 중복·상충·통합 원장 (07_DB §5, spec 004).

catalog_domain.py/operations_domain.py와 같은 §5~§6 인접 도메인이지만
파일 충돌 회피를 위해 별도 모듈에 둔다(기존 mixin 분리 관례와 동일).

불변·CAS 규칙:
- conflict_checks/conflicts는 결과 행 — 생성 후 상태·review_status
  컬럼만 갱신한다(입력 snapshot_id·asset_version_id·kind·refs는 불변).
- merge_proposals는 version CAS(optimistic concurrency)로 PATCH 전이를
  수행한다 — revision 증가·후보 교체는 update_merge_proposal 한 곳에서
  원자적으로 처리해 '새 revision인데 옛 후보가 남는' 상태를 막는다.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from .util import _iso, _now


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


class ConflictDomainStoreMixin:
    # ---- conflict_checks ----

    def create_conflict_check(
        self,
        *,
        organization_id: str,
        snapshot_id: str,
        asset_version_id: str,
        rule_version: str = "",
        job_id: str = "",
        status: str = "queued",
    ) -> dict[str, Any]:
        """분석 대상이 고정된 검사 행 생성 — snapshot·asset_version·
        rule_version은 생성 후 불변(새 검사 입력은 새 행)."""
        now = _iso(_now())
        cid = _new_id()
        with self.tx() as c:
            c.execute(
                "INSERT INTO conflict_checks(id,organization_id,snapshot_id,"
                "asset_version_id,rule_version,job_id,status,limitations,"
                "created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    cid,
                    organization_id,
                    snapshot_id,
                    asset_version_id,
                    rule_version,
                    job_id,
                    status,
                    "[]",
                    now,
                ),
            )
        row = self._conn.execute("SELECT * FROM conflict_checks WHERE id=?", (cid,)).fetchone()
        assert row is not None
        return dict(row)

    def get_conflict_check(self, check_id: str) -> dict[str, Any] | None:
        r = self._conn.execute("SELECT * FROM conflict_checks WHERE id=?", (check_id,)).fetchone()
        return dict(r) if r else None

    def update_conflict_check(
        self,
        check_id: str,
        *,
        status: str | None = None,
        limitations: Any = None,
        job_id: str | None = None,
    ) -> dict[str, Any] | None:
        """검사 상태/한계 갱신 — snapshot·asset_version·rule_version은
        불변 입력이므로 갱신 대상에서 제외한다."""
        sets: list[str] = []
        params: list[Any] = []
        if status is not None:
            sets.append("status=?")
            params.append(status)
        if limitations is not None:
            sets.append("limitations=?")
            params.append(_json_list(limitations))
        if job_id is not None:
            sets.append("job_id=?")
            params.append(job_id)
        if not sets:
            return self.get_conflict_check(check_id)
        with self.tx() as c:
            c.execute(
                f"UPDATE conflict_checks SET {', '.join(sets)} WHERE id=?",  # noqa: S608 — sets는 고정 컬럼명
                [*params, check_id],
            )
        return self.get_conflict_check(check_id)

    # ---- conflicts ----

    def create_conflict(
        self,
        *,
        organization_id: str,
        check_id: str,
        kind: str,
        left_ref: str = "",
        right_ref: str = "",
        evidence: Any = None,
        severity: str = "info",
        review_status: str = "open",
    ) -> dict[str, Any]:
        """상충 1건 기록 — kind enum 검증은 서비스 계층 책임."""
        now = _iso(_now())
        fid = _new_id()
        with self.tx() as c:
            c.execute(
                "INSERT INTO conflicts(id,organization_id,check_id,kind,"
                "left_ref,right_ref,evidence,severity,review_status,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    fid,
                    organization_id,
                    check_id,
                    kind,
                    left_ref,
                    right_ref,
                    _json_obj(evidence),
                    severity,
                    review_status,
                    now,
                ),
            )
        row = self._conn.execute("SELECT * FROM conflicts WHERE id=?", (fid,)).fetchone()
        assert row is not None
        return dict(row)

    @staticmethod
    def _insert_conflicts(c: Any, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """호출부 tx의 커넥션 c로 conflicts 행 삽입 — 벌크 삽입 공통 본체."""
        out: list[dict[str, Any]] = []
        for row in rows:
            now = _iso(_now())
            fid = _new_id()
            c.execute(
                "INSERT INTO conflicts(id,organization_id,check_id,kind,"
                "left_ref,right_ref,evidence,severity,review_status,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    fid,
                    str(row.get("organization_id") or ""),
                    str(row.get("check_id") or ""),
                    str(row.get("kind") or ""),
                    str(row.get("left_ref") or ""),
                    str(row.get("right_ref") or ""),
                    _json_obj(row.get("evidence")),
                    str(row.get("severity") or "info"),
                    str(row.get("review_status") or "open"),
                    now,
                ),
            )
            out.append(
                {
                    "id": fid,
                    "organization_id": str(row.get("organization_id") or ""),
                    "check_id": str(row.get("check_id") or ""),
                    "kind": str(row.get("kind") or ""),
                    "left_ref": str(row.get("left_ref") or ""),
                    "right_ref": str(row.get("right_ref") or ""),
                    "evidence": row.get("evidence"),
                    "severity": str(row.get("severity") or "info"),
                    "review_status": str(row.get("review_status") or "open"),
                    "created_at": now,
                }
            )
        return out

    def replace_conflicts_for_check(
        self, organization_id: str, check_id: str, rows: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """검사 1건의 conflicts를 삭제 후 rows로 교체 — job 재시도 시
        부분 결과를 지우고 재기록하는 멱등 경로. 삭제+삽입은 하나의 tx라
        크래시 시 옛 결과가 반쪽만 남는 상태가 없다. 반환: 삽입 행 목록."""
        with self.tx() as c:
            c.execute(
                "DELETE FROM conflicts WHERE organization_id=? AND check_id=?",
                (organization_id, check_id),
            )
            return self._insert_conflicts(c, rows)

    def count_conflicts_by_kind(
        self, organization_id: str, *, check_id: str = ""
    ) -> dict[str, int]:
        """conflicts kind별 건수 — 목록 잘림과 무관한 정확한 집계."""
        sql = (
            "SELECT kind, COUNT(*) AS n FROM conflicts"
            " WHERE organization_id=?"
        )
        params: list[Any] = [organization_id]
        if check_id:
            sql += " AND check_id=?"
            params.append(check_id)
        sql += " GROUP BY kind"
        rows = self._conn.execute(sql, params).fetchall()
        return {str(r["kind"]): int(r["n"]) for r in rows}

    def list_conflict_checks(
        self,
        organization_id: str,
        *,
        status: str = "",
        limit: int = 50,
        cursor: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """검사 목록 — created_at,id DESC keyset(최신 우선)."""
        from .util import _clamp_limit

        n = _clamp_limit(limit, default=50, maximum=1000)
        sql = "SELECT * FROM conflict_checks WHERE organization_id=?"
        params: list[Any] = [organization_id]
        if status:
            sql += " AND status=?"
            params.append(status)
        if cursor is not None:
            ts, cid = cursor
            sql += " AND (created_at < ? OR (created_at = ? AND id < ?))"
            params += [ts, ts, cid]
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(n + 1)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows[:n]]

    def list_conflicts(
        self,
        organization_id: str,
        *,
        check_id: str = "",
        kind: str = "",
        limit: int = 500,
        cursor: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """상충 목록 — check_id·kind 필터, created_at,id ASC keyset.

        다른 목록과 같은 규약으로 n+1 행을 가져와 [:n]으로 자른다 —
        has_more 판정은 호출부(라우터)가 len(rows)>size로 한다."""
        from .util import _clamp_limit

        n = _clamp_limit(limit, default=500, maximum=5000)
        sql = "SELECT * FROM conflicts WHERE organization_id=?"
        params: list[Any] = [organization_id]
        if check_id:
            sql += " AND check_id=?"
            params.append(check_id)
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        if cursor is not None:
            ts, cid = cursor
            sql += " AND (created_at > ? OR (created_at = ? AND id > ?))"
            params += [ts, ts, cid]
        sql += " ORDER BY created_at ASC, id ASC LIMIT ?"
        params.append(n + 1)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows[:n]]

    def update_conflict_review(
        self,
        conflict_id: str,
        *,
        review_status: str,
    ) -> dict[str, Any] | None:
        """검토 상태 갱신 — kind·refs·evidence는 불변(결과 원본 보존)."""
        with self.tx() as c:
            c.execute(
                "UPDATE conflicts SET review_status=? WHERE id=?",
                (review_status, conflict_id),
            )
        r = self._conn.execute("SELECT * FROM conflicts WHERE id=?", (conflict_id,)).fetchone()
        return dict(r) if r else None

    # ---- merge_proposals ----

    def create_merge_proposal(
        self,
        *,
        organization_id: str,
        source_version_ids: Any,
        snapshot_id: str = "",
        revision: int = 1,
        candidate_version_id: str = "",
        diff_ref: str = "",
        rationale: str = "",
        status: str = "draft",
        job_id: str = "",
        created_by: str = "",
        limitations: Any = None,
        options: Any = None,
    ) -> dict[str, Any]:
        """파생 후보 원장 생성 — 원본 asset_versions는 건드리지 않는다."""
        now = _iso(_now())
        pid = _new_id()
        with self.tx() as c:
            c.execute(
                "INSERT INTO merge_proposals(id,organization_id,"
                "source_version_ids,snapshot_id,revision,candidate_version_id,"
                "diff_ref,rationale,status,version,job_id,created_by,"
                "limitations,options,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    pid,
                    organization_id,
                    _json_list(source_version_ids),
                    snapshot_id,
                    int(revision),
                    candidate_version_id,
                    diff_ref,
                    rationale,
                    status,
                    1,
                    job_id,
                    created_by,
                    _json_list(limitations),
                    _json_obj(options),
                    now,
                    now,
                ),
            )
        row = self._conn.execute("SELECT * FROM merge_proposals WHERE id=?", (pid,)).fetchone()
        assert row is not None
        return dict(row)

    def get_merge_proposal(self, proposal_id: str) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM merge_proposals WHERE id=?", (proposal_id,)
        ).fetchone()
        return dict(r) if r else None

    def list_merge_proposals(
        self,
        organization_id: str,
        *,
        status: str = "",
        limit: int = 50,
        cursor: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """후보 목록 — created_at,id DESC keyset(최신 우선)."""
        from .util import _clamp_limit

        n = _clamp_limit(limit, default=50, maximum=1000)
        sql = "SELECT * FROM merge_proposals WHERE organization_id=?"
        params: list[Any] = [organization_id]
        if status:
            sql += " AND status=?"
            params.append(status)
        if cursor is not None:
            ts, pid = cursor
            sql += " AND (created_at < ? OR (created_at = ? AND id < ?))"
            params += [ts, ts, pid]
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(n + 1)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows[:n]]

    def update_merge_proposal(
        self,
        proposal_id: str,
        *,
        expected_version: int,
        revision: int | None = None,
        candidate_version_id: str | None = None,
        diff_ref: str | None = None,
        rationale: str | None = None,
        source_version_ids: Any = None,
        status: str | None = None,
        job_id: str | None = None,
        limitations: Any = None,
        options: Any = None,
    ) -> dict[str, Any] | None:
        """후보 갱신 CAS — version이 expected_version과 다르면 None.

        성공 시 version+1·updated_at 갱신. revision·후보·diff·status·
        limitations·job_id는 호출부(서비스)가 새 revision 규칙에 맞춰
        함께 넘긴다 — 부분 갱신만으로 '새 후보인데 옛 승인' 상태가
        생기지 않게 서비스가 한 tx 논리로 묶는다."""
        sets: list[str] = []
        params: list[Any] = []
        if revision is not None:
            sets.append("revision=?")
            params.append(int(revision))
        if candidate_version_id is not None:
            sets.append("candidate_version_id=?")
            params.append(candidate_version_id)
        if diff_ref is not None:
            sets.append("diff_ref=?")
            params.append(diff_ref)
        if rationale is not None:
            sets.append("rationale=?")
            params.append(rationale)
        if source_version_ids is not None:
            sets.append("source_version_ids=?")
            params.append(_json_list(source_version_ids))
        if status is not None:
            sets.append("status=?")
            params.append(status)
        if job_id is not None:
            sets.append("job_id=?")
            params.append(job_id)
        if limitations is not None:
            sets.append("limitations=?")
            params.append(_json_list(limitations))
        if options is not None:
            sets.append("options=?")
            params.append(_json_obj(options))
        now = _iso(_now())
        with self.tx() as c:
            if sets:
                cur = c.execute(
                    f"UPDATE merge_proposals SET {', '.join(sets)},"  # noqa: S608 — sets는 고정 컬럼명
                    " version=version+1, updated_at=?"
                    " WHERE id=? AND version=?",
                    [*params, now, proposal_id, int(expected_version)],
                )
                if int(getattr(cur, "rowcount", 0) or 0) == 0:
                    return None
            else:
                cur = c.execute(
                    "UPDATE merge_proposals SET version=version+1, updated_at=?"
                    " WHERE id=? AND version=?",
                    (now, proposal_id, int(expected_version)),
                )
                if int(getattr(cur, "rowcount", 0) or 0) == 0:
                    return None
        return self.get_merge_proposal(proposal_id)

    def list_change_operations_by_proposal(
        self,
        organization_id: str,
        proposal_id: str,
    ) -> list[dict[str, Any]]:
        """merge_proposal_id로 연결된 change_operations 조회 —
        PATCH 시 옛 revision에 묶인 진행 중 승인을 무효화하는 데 사용."""
        rows = self._conn.execute(
            "SELECT * FROM change_operations WHERE organization_id=?"
            " AND merge_proposal_id=? ORDER BY created_at ASC, id ASC",
            (organization_id, proposal_id),
        ).fetchall()
        return [dict(r) for r in rows]
