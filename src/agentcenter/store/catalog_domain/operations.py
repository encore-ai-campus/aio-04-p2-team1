# mypy: disable-error-code="attr-defined"
"""CatalogOperationsStoreMixin — change_operations·operation_targets·보조 조회.

catalog_domain 패키지 분할의 일부 — CatalogDomainStoreMixin의
change_operations / operation_targets / jobs 보조 / US5 보조 섹션."""

from __future__ import annotations

from typing import Any

from ..util import _iso, _now
from ._common import _json_obj, _new_id


class CatalogOperationsStoreMixin:
    # ---- change_operations / operation_targets ----

    def create_change_operation(
        self,
        *,
        organization_id: str,
        action: str,
        asset_version_id: str = "",
        merge_proposal_id: str = "",
        parent_operation_id: str = "",
        plan_hash: str = "",
        created_by: str = "",
    ) -> dict[str, Any]:
        """planned 계획 생성 — status='planned', version=1 고정.
        action enum 검증·plan_hash 계산은 서비스 계층(operations.py) 책임."""
        now = _iso(_now())
        oid = _new_id()
        with self.tx() as c:
            c.execute(
                "INSERT INTO change_operations(id,organization_id,action,"
                "asset_version_id,merge_proposal_id,parent_operation_id,"
                "plan_hash,status,version,created_by,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    oid,
                    organization_id,
                    action,
                    asset_version_id,
                    merge_proposal_id,
                    parent_operation_id,
                    plan_hash,
                    "planned",
                    1,
                    created_by,
                    now,
                    now,
                ),
            )
        row = self._conn.execute("SELECT * FROM change_operations WHERE id=?", (oid,)).fetchone()
        assert row is not None
        return dict(row)

    def get_change_operation(self, operation_id: str) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM change_operations WHERE id=?", (operation_id,)
        ).fetchone()
        return dict(r) if r else None

    def get_change_operation_for_update(
        self, operation_id: str
    ) -> dict[str, Any] | None:
        """tx 내 operation 행 잠금 조회 — 반드시 store.tx() 안에서 호출.

        PG는 SELECT ... FOR UPDATE로 행 락을 잡아 같은 operation의
        check-then-act(rollback prepare/execute의 승인·복원 target
        재사용 판독)를 다중 인스턴스에서 직렬화한다 — 잠금을 기다리는
        후행 트랜잭션은 커밋된 최신 행을 다시 읽는다(read committed의
        문장 단위 스냅샷). UPDATE/DELETE도 같은 행 락에 걸리므로 다른
        쓰기 경로와도 직렬화된다. SQLite는 FOR UPDATE를 지원하지 않으므로
        tx(immediate=True)의 쓰기 잠금이 같은 역할을 한다 — 일반 SELECT로
        충분하다(같은 커넥션·같은 트랜잭션이라 자기 쓰기도 보인다)."""
        sql = "SELECT * FROM change_operations WHERE id=?"
        if getattr(self, "_pg", False):
            sql += " FOR UPDATE"
        r = self._conn.execute(sql, (operation_id,)).fetchone()
        return dict(r) if r else None

    def list_change_operations(
        self,
        organization_id: str,
        *,
        status: str = "",
        action: str = "",
        limit: int = 50,
        cursor: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """변경 계획 목록 — created_at,id DESC keyset(최신 우선)."""
        from ..util import _clamp_limit

        n = _clamp_limit(limit, default=50, maximum=1000)
        sql = "SELECT * FROM change_operations WHERE organization_id=?"
        params: list[Any] = [organization_id]
        if status:
            sql += " AND status=?"
            params.append(status)
        if action:
            sql += " AND action=?"
            params.append(action)
        if cursor is not None:
            ts, oid = cursor
            sql += " AND (created_at < ? OR (created_at = ? AND id < ?))"
            params += [ts, ts, oid]
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(n + 1)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows[:n]]

    def update_change_operation_status(
        self,
        operation_id: str,
        *,
        expected_version: int,
        status: str,
    ) -> dict[str, Any] | None:
        """상태 전이 CAS — version이 expected_version과 다르면 None(충돌).

        성공 시 version+1, updated_at 갱신. 허용 상태 enum 검증은 서비스
        계층(operations.py) 책임 — 원장 전이 규칙은 04 §3."""
        now = _iso(_now())
        with self.tx() as c:
            cur = c.execute(
                "UPDATE change_operations SET status=?, version=version+1,"
                " updated_at=? WHERE id=? AND version=?",
                (status, now, operation_id, int(expected_version)),
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                return None
        return self.get_change_operation(operation_id)

    def create_operation_targets(
        self,
        operation_id: str,
        targets: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """대상별 행 일괄 생성 — operation의 organization_id를 상속.

        targets 각 행 키: machine_id, client_id?, project_id?, scope?,
        expected_snapshot_id?, expected_configuration_hash?, status?,
        before_ref?, after_ref?. 한 tx로 삽입한다."""
        op = self.get_change_operation(operation_id)
        if op is None:
            raise ValueError(f"change operation not found: {operation_id}")
        org_id = str(op["organization_id"])
        now = _iso(_now())
        ids = [_new_id() for _ in targets]
        with self.tx() as c:
            for tid, entry in zip(ids, targets, strict=True):
                c.execute(
                    "INSERT INTO operation_targets(id,organization_id,operation_id,"
                    "machine_id,client_id,project_id,scope,expected_snapshot_id,"
                    "expected_configuration_hash,status,before_ref,after_ref,"
                    "result,rollback_source_target_id,created_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        tid,
                        org_id,
                        operation_id,
                        str(entry.get("machine_id") or ""),
                        str(entry.get("client_id") or ""),
                        str(entry.get("project_id") or ""),
                        str(entry.get("scope") or ""),
                        str(entry.get("expected_snapshot_id") or ""),
                        str(entry.get("expected_configuration_hash") or ""),
                        str(entry.get("status") or "pending"),
                        str(entry.get("before_ref") or ""),
                        str(entry.get("after_ref") or ""),
                        _json_obj(entry.get("result")),
                        # spec 003 fix-diff R1 — 복원 target의 원본 target
                        # 결합. 비어 있지 않으면 부분 UNIQUE가 같은
                        # (operation_id, source)의 중복 생성을 차단한다.
                        str(entry.get("rollback_source_target_id") or ""),
                        now,
                    ),
                )
        created: list[dict[str, Any]] = []
        for tid in ids:
            row = self._conn.execute(
                "SELECT * FROM operation_targets WHERE id=?", (tid,)
            ).fetchone()
            if row is not None:
                created.append(dict(row))
        return created

    def list_operation_targets(
        self,
        organization_id: str,
        *,
        operation_id: str = "",
        machine_id: str = "",
        status: str = "",
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        from ..util import _clamp_limit

        n = _clamp_limit(limit, default=500, maximum=5000)
        sql = "SELECT * FROM operation_targets WHERE organization_id=?"
        params: list[Any] = [organization_id]
        if operation_id:
            sql += " AND operation_id=?"
            params.append(operation_id)
        if machine_id:
            sql += " AND machine_id=?"
            params.append(machine_id)
        if status:
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY created_at ASC, id ASC LIMIT ?"
        params.append(n)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def get_operation_target(self, target_id: str) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM operation_targets WHERE id=?", (target_id,)
        ).fetchone()
        return dict(r) if r else None

    def update_operation_target_status(
        self,
        target_id: str,
        *,
        status: str | None = None,
        before_ref: str | None = None,
        after_ref: str | None = None,
        result: Any = None,
    ) -> dict[str, Any] | None:
        """대상 상태/결과 갱신 — expected_* 해시·scope는 불변 입력 유지."""
        sets: list[str] = []
        params: list[Any] = []
        if status is not None:
            sets.append("status=?")
            params.append(status)
        if before_ref is not None:
            sets.append("before_ref=?")
            params.append(before_ref)
        if after_ref is not None:
            sets.append("after_ref=?")
            params.append(after_ref)
        if result is not None:
            sets.append("result=?")
            params.append(_json_obj(result))
        if not sets:
            return self.get_operation_target(target_id)
        with self.tx() as c:
            c.execute(
                f"UPDATE operation_targets SET {', '.join(sets)} WHERE id=?",  # noqa: S608 — sets는 고정 컬럼명
                [*params, target_id],
            )
        return self.get_operation_target(target_id)

    # ---- jobs 보조 (도메인 핸들러의 결과 ID 기록) ----

    def set_job_resource_id(self, job_id: str, resource_id: str) -> bool:
        """job의 resource_id 갱신 — 도메인 결과 ID 확정 시 호출.

        asset_import처럼 enqueue 시점에 결과 ID가 없는 kind가 완료 후
        asset_version_id 등을 기록하기 위한 최소 갱신 경로. 종료 상태
        전이는 dispatcher의 fencing 계약이 담당하므로 여기서는
        resource_id 컬럼만 바꾼다."""
        now = _iso(_now())
        with self.tx() as c:
            cur = c.execute(
                "UPDATE jobs SET resource_id=?, updated_at=? WHERE id=?",
                (resource_id, now, job_id),
            )
        return int(getattr(cur, "rowcount", 0) or 0) > 0

    # ---- US5 보조 — operations 라우터의 대상 필터·클라이언트 검증 ----

    def get_client_installation(self, client_id: str) -> dict[str, Any] | None:
        """client_installations 단건 조회 — operation target의 client_id
        존재·조직 검증용(identity 도메인 행이지만 읽기 전용 접근)."""
        r = self._conn.execute(
            "SELECT * FROM client_installations WHERE id=?", (client_id,)
        ).fetchone()
        return dict(r) if r else None

    def list_change_operations_by_target(
        self,
        organization_id: str,
        *,
        machine_id: str = "",
        project_id: str = "",
        status: str = "",
        action: str = "",
        limit: int = 50,
        cursor: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """대상(machine_id/project_id) 필터가 있는 변경 계획 목록 —
        06_API §4.1 "조직·대상·상태 필터". operation_targets 조인 대신
        IN 서브쿼리로 dialect 공통하게 구현한다. 정렬·커서는
        list_change_operations와 동일(created_at,id DESC keyset)."""
        from ..util import _clamp_limit

        n = _clamp_limit(limit, default=50, maximum=1000)
        sql = "SELECT * FROM change_operations WHERE organization_id=?"
        params: list[Any] = [organization_id]
        target_clauses: list[str] = []
        target_params: list[Any] = [organization_id]
        if machine_id:
            target_clauses.append("machine_id=?")
            target_params.append(machine_id)
        if project_id:
            target_clauses.append("project_id=?")
            target_params.append(project_id)
        if target_clauses:
            # target_clauses는 "machine_id=?"/"project_id=?" 고정 문자열만
            # 포함하고 값은 전부 바인딩 파라미터다.
            subquery = (
                " AND id IN (SELECT operation_id FROM operation_targets"  # noqa: S608 — 고정 절+바인딩만
                " WHERE organization_id=? AND " + " AND ".join(target_clauses) + ")"
            )
            sql += subquery
            params.extend(target_params)
        if status:
            sql += " AND status=?"
            params.append(status)
        if action:
            sql += " AND action=?"
            params.append(action)
        if cursor is not None:
            ts, oid = cursor
            sql += " AND (created_at < ? OR (created_at = ? AND id < ?))"
            params += [ts, ts, oid]
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(n + 1)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows[:n]]

    def list_operation_targets_for_operations(
        self,
        organization_id: str,
        operation_ids: list[str],
    ) -> list[dict[str, Any]]:
        """여러 operation의 targets 일괄 조회 — 목록 페이지의
        expected_snapshot_id·target_count 파생용 N+1 방지."""
        ids = [str(i) for i in operation_ids if i]
        if not ids:
            return []
        marks = ",".join("?" for _ in ids)
        stmt = (
            "SELECT * FROM operation_targets WHERE organization_id=?"  # noqa: S608 — marks는 '?' 플레이스홀더 반복
            f" AND operation_id IN ({marks})"
            " ORDER BY created_at ASC, id ASC"
        )
        rows = self._conn.execute(stmt, [organization_id, *ids]).fetchall()
        return [dict(r) for r in rows]
