# mypy: disable-error-code="attr-defined"
"""OperationsDomainStoreMixin — 승인·명령·쓰기 권한 원장 (07_DB §6, spec 003).

catalog_domain.py의 change_operations/operation_targets와 같은 §6 도메인이지만
파일 충돌 회피를 위해 별도 모듈에 둔다(plan.md 구조 결정과 동일 취지).

불변·CAS 규칙(07 §6, spec FR-006/FR-007/FR-013):
- approvals는 pending 행에만 결정 CAS가 적용된다 — UPDATE ... WHERE
  decision='pending' 조건으로 동시 결정·만료 경합을 직렬화한다.
  plan_hash·expected_version·scope_snapshot은 요청 시점 결합값으로 불변.
- commands는 (connector_id, operation_target_id) UNIQUE로 이중 발행을
  막고, claim은 status/lease 조건 UPDATE로 원자화한다 — fencing_token은
  claim마다 +1. 종료·결과 반영은 현재 fencing_token 조건을 요구한다.
- command_write_authorizations는 (command_id, step_key) UNIQUE — 완료
  단계 재발급은 IntegrityError로 차단된다. grant 원문 대신 검증 참조
  (plan_hash·configuration_hash·fence·recovery_epoch)만 저장한다.
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any

from .util import _iso, _now


def _new_id() -> str:
    return uuid.uuid4().hex


def _json_obj(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value if value is not None else {}, ensure_ascii=False)


def _command_grantable_exists(
    operation_statuses: tuple[str, ...] | list[str],
) -> tuple[str, list[str]]:
    """grant 발급 원자 가드 EXISTS 절 — (sql_fragment, status_params).

    commands(running + fencing_token 일치 + lease 유효) →
    operation_targets → change_operations(grant 허용 상태) →
    connectors(revoked_at IS NULL)를 하나의 EXISTS로 묶는다.
    바인딩 순서: command_id, organization_id, fencing_token,
    lease_min_iso, *operation_statuses — 호출부가 이 순서로 넘긴다.

    PG read-committed에서는 tx()가 BEGIN IMMEDIATE가 아니므로(no-op)
    tx 안의 SELECT 재조회와 INSERT 사이에 다른 트랜잭션의 커밋
    (cancel·재claim)이 끼어들 수 있다. 조건을 INSERT/UPDATE 문장
    자체의 WHERE/EXISTS에 넣으면 스냅샷 평가와 쓰기가 같은 문장 안에서
    원자적으로 묶여 다중 인스턴스·프로세스 경합을 닫는다. SQLite에서도
    동일 의미로 동작한다."""
    marks = ",".join("?" for _ in operation_statuses)
    sql = (
        "EXISTS (SELECT 1 FROM commands gc"  # noqa: S608 — IN 절은 '?' 플레이스홀더 나열만 보간
        " JOIN operation_targets gt ON gt.id = gc.operation_target_id"
        " JOIN change_operations go ON go.id = gt.operation_id"
        " LEFT JOIN connectors gk ON gk.id = gc.connector_id"
        " WHERE gc.id=? AND gc.organization_id=?"
        " AND gc.status='running' AND gc.fencing_token=?"
        " AND gc.lease_until IS NOT NULL AND gc.lease_until>?"
        f" AND go.status IN ({marks})"
        " AND (gk.id IS NULL OR gk.revoked_at IS NULL))"
    )
    return sql, [str(s) for s in operation_statuses]


def _guard_params(
    *,
    command_id: str,
    organization_id: str,
    fencing_token: int,
    lease_min: str,
    operation_statuses: tuple[str, ...] | list[str],
) -> tuple[str, list[Any]]:
    """가드 인자 검증 + EXISTS 절/파라미터 생성."""
    if not command_id:
        raise ValueError("guard_command_id is required when guarding")
    if not operation_statuses:
        raise ValueError("guard_operation_statuses must not be empty")
    exists_sql, status_params = _command_grantable_exists(operation_statuses)
    params: list[Any] = [
        command_id,
        organization_id,
        int(fencing_token),
        lease_min,
        *status_params,
    ]
    return exists_sql, params


class OperationsDomainStoreMixin:
    # ---- approvals ----

    def create_approval(
        self,
        *,
        organization_id: str,
        operation_id: str,
        purpose: str = "apply",
        plan_hash: str = "",
        expected_version: int = 0,
        requested_by: str = "",
        expires_at: str = "",
        scope_snapshot: Any = None,
    ) -> dict[str, Any]:
        """승인 요청 생성 — decision='pending' 고정.

        expires_at은 ISO8601 UTC 문자열 — 서비스 계층이
        settings.approval_ttl_hours로 계산해 넘긴다. purpose enum
        (apply/rollback) 검증은 서비스 계층 책임."""
        now = _iso(_now())
        aid = _new_id()
        with self.tx() as c:
            c.execute(
                "INSERT INTO approvals(id,organization_id,operation_id,purpose,"
                "plan_hash,expected_version,decision,requested_by,decided_by,"
                "expires_at,decided_at,scope_snapshot,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,'pending',?,?,?,NULL,?,?,?)",
                (
                    aid,
                    organization_id,
                    operation_id,
                    purpose,
                    plan_hash,
                    int(expected_version),
                    requested_by,
                    "",
                    expires_at,
                    _json_obj(scope_snapshot),
                    now,
                    now,
                ),
            )
        row = self._conn.execute("SELECT * FROM approvals WHERE id=?", (aid,)).fetchone()
        assert row is not None
        return dict(row)

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        r = self._conn.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
        return dict(r) if r else None

    def list_approvals(
        self,
        organization_id: str,
        *,
        operation_id: str = "",
        decision: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """승인 목록 — created_at DESC (07 §9 인덱스 순서와 정합)."""
        from .util import _clamp_limit

        n = _clamp_limit(limit, default=100, maximum=1000)
        sql = "SELECT * FROM approvals WHERE organization_id=?"
        params: list[Any] = [organization_id]
        if operation_id:
            sql += " AND operation_id=?"
            params.append(operation_id)
        if decision:
            sql += " AND decision=?"
            params.append(decision)
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(n)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def update_approval_decision(
        self,
        approval_id: str,
        *,
        decision: str,
        decided_by: str = "",
        expected_decision: str = "pending",
    ) -> dict[str, Any] | None:
        """승인 결정 CAS — 현재 decision이 expected_decision과 다르면 None.

        decided_at·updated_at을 함께 갱신한다. 허용 decision enum
        (approved/rejected/invalidated 등) 검증은 서비스 계층 책임 —
        원장은 'pending에서 한 번만 전이'만 보장한다."""
        now = _iso(_now())
        with self.tx() as c:
            cur = c.execute(
                "UPDATE approvals SET decision=?, decided_by=?, decided_at=?,"
                " updated_at=? WHERE id=? AND decision=?",
                (decision, decided_by, now, now, approval_id, expected_decision),
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                return None
        return self.get_approval(approval_id)

    def expire_stale_approvals(self, *, organization_id: str = "") -> int:
        """만료된 pending 승인을 'expired'로 전이 — 스케줄러/쓰기 경로 공용.

        expires_at이 빈 문자열인 행(만료 없음)은 대상이 아니다. ISO8601
        UTC 문자열 비교로 충분하다(동일 포맷). organization_id를 주면
        해당 조직만, 비우면 전체."""
        now_iso = _iso(_now())
        sql = (
            "UPDATE approvals SET decision='expired', updated_at=?"
            " WHERE decision='pending' AND expires_at<>'' AND expires_at<?"
        )
        params: list[Any] = [now_iso, now_iso]
        if organization_id:
            sql += " AND organization_id=?"
            params.append(organization_id)
        with self.tx() as c:
            cur = c.execute(sql, params)
        return int(getattr(cur, "rowcount", 0) or 0)

    # ---- commands ----

    def create_command(
        self,
        *,
        organization_id: str,
        operation_target_id: str,
        connector_id: str,
        action: str,
        payload_hash: str = "",
        authorization_ref: str = "",
        recovery_epoch: int = 1,
        status: str = "queued",
    ) -> dict[str, Any]:
        """대상별 명령 발행 — status='queued', fencing_token=0.

        (connector_id, operation_target_id) UNIQUE 충돌은 호출부가
        store._integrity_errors로 분기한다 — 이중 발행은 도메인 키로 차단.
        상태 enum(queued/running/completed/failed/cancelled)·payload 해시
        계산은 서비스 계층 책임."""
        now = _iso(_now())
        cid = _new_id()
        with self.tx() as c:
            c.execute(
                "INSERT INTO commands(id,organization_id,operation_target_id,"
                "connector_id,action,payload_hash,authorization_ref,"
                "recovery_epoch,status,lease_owner,lease_until,fencing_token,"
                "result_ref,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,NULL,NULL,0,'',?,?)",
                (
                    cid,
                    organization_id,
                    operation_target_id,
                    connector_id,
                    action,
                    payload_hash,
                    authorization_ref,
                    int(recovery_epoch),
                    status,
                    now,
                    now,
                ),
            )
        row = self._conn.execute("SELECT * FROM commands WHERE id=?", (cid,)).fetchone()
        assert row is not None
        return dict(row)

    def get_command(self, command_id: str) -> dict[str, Any] | None:
        r = self._conn.execute("SELECT * FROM commands WHERE id=?", (command_id,)).fetchone()
        return dict(r) if r else None

    def get_command_for_update(self, command_id: str) -> dict[str, Any] | None:
        """tx 내 command 행 잠금 조회 — 반드시 store.tx() 안에서 호출.

        PG는 SELECT ... FOR UPDATE로 행 락을 잡아 authorize-write의
        grant 발급과 results/cancel의 finish_command 종료 전이를
        직렬화한다 — 잠금을 기다리는 후행 트랜잭션은 커밋된 최신 행을
        다시 읽는다(read committed의 문장 단위 스냅샷). UPDATE도 같은
        행 락에 걸리므로 terminal 전이와 상호 배타다. SQLite는 FOR
        UPDATE를 지원하지 않으므로 일반 SELECT로 충분하다 — tx
        (immediate=True)의 쓰기 잠금이 같은 직렬화 역할을 한다
        (get_change_operation_for_update와 동일 패턴)."""
        sql = "SELECT * FROM commands WHERE id=?"
        if getattr(self, "_pg", False):
            sql += " FOR UPDATE"
        r = self._conn.execute(sql, (command_id,)).fetchone()
        return dict(r) if r else None

    def get_command_by_target(
        self, organization_id: str, operation_target_id: str
    ) -> dict[str, Any] | None:
        """대상의 최신 명령 1건 — UNIQUE(connector_id,target)라 복수 connector
        발행 가능성을 고려해 최신 created_at을 고른다."""
        r = self._conn.execute(
            "SELECT * FROM commands WHERE organization_id=? AND operation_target_id=?"
            " ORDER BY created_at DESC, id DESC LIMIT 1",
            (organization_id, operation_target_id),
        ).fetchone()
        return dict(r) if r else None

    def list_commands_for_connector(
        self,
        organization_id: str,
        connector_id: str,
        *,
        status: str = "",
        statuses: list[str] | tuple[str, ...] | None = None,
        cursor: tuple[str, str] | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """커넥터 폴링 목록 — created_at ASC, id ASC (claim 순서 = 발행 순서).

        status/statuses·cursor를 SQL WHERE로 밀어 넣는다 — 폴링이 누적된
        종료 행에 굶지 않도록(status IN + keyset) 필터는 DB가 수행한다.
        statuses가 status보다 우선한다. cursor=(created_at,id)는 그 행
        '이후'만 반환하는 keyset 경계다."""
        from .util import _clamp_limit

        n = _clamp_limit(limit, default=100, maximum=1000)
        sql = "SELECT * FROM commands WHERE organization_id=? AND connector_id=?"
        params: list[Any] = [organization_id, connector_id]
        if statuses:
            marks = ",".join("?" for _ in statuses)
            sql += f" AND status IN ({marks})"
            params.extend(str(s) for s in statuses)
        elif status:
            sql += " AND status=?"
            params.append(status)
        if cursor is not None:
            c_ts, c_id = cursor
            sql += " AND (created_at > ? OR (created_at = ? AND id > ?))"
            params.extend([c_ts, c_ts, c_id])
        sql += " ORDER BY created_at ASC, id ASC LIMIT ?"
        params.append(n)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def claim_command(
        self,
        command_id: str,
        *,
        organization_id: str = "",
        connector_id: str = "",
        owner: str = "",
        lease_seconds: int = 120,
    ) -> dict[str, Any] | None:
        """명령 1건을 원자 claim — fencing_token+1 발급, 없으면 None.

        claim 가능 조건: status='queued' 이거나, status='running'이면서
        lease_until이 만료된 행(워커/커넥터 크래시 복구 — jobs의
        requeue_expired_jobs와 달리 명령은 별도 스위퍼 없이 claim 경로에서
        재획득한다). organization_id·connector_id를 주면 소유 검증을 겸한다.
        상태 전이·fence 증가는 단일 UPDATE의 WHERE 조건으로 직렬화된다."""
        now = _now()
        now_iso = _iso(now)
        lease_until = _iso(now + timedelta(seconds=max(1, lease_seconds)))
        owner_id = owner or _new_id()
        sql = (
            "UPDATE commands SET status='running', lease_owner=?, lease_until=?,"
            " fencing_token=fencing_token+1, updated_at=?"
            " WHERE id=?"
            " AND (status='queued' OR (status='running' AND lease_until IS NOT NULL"
            " AND lease_until<?))"
        )
        params: list[Any] = [owner_id, lease_until, now_iso, command_id, now_iso]
        if organization_id:
            sql += " AND organization_id=?"
            params.append(organization_id)
        if connector_id:
            sql += " AND connector_id=?"
            params.append(connector_id)
        with self.tx(immediate=True) as c:
            cur = c.execute(sql, params)
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                return None
            fresh = c.execute("SELECT * FROM commands WHERE id=?", (command_id,)).fetchone()
            if fresh is None:
                return None
            return dict(fresh)

    def finish_command(
        self,
        command_id: str,
        *,
        fencing_token: int,
        status: str,
        result_ref: str = "",
    ) -> bool:
        """명령 종료·결과 반영 — 현재 fencing_token 조건(CAS).

        허용 종료 상태: completed/failed/cancelled. running이 아니거나
        fence가 다르면(재claim된 stale 워커) False — jobs.finish_job과
        동일 계약."""
        if status not in ("completed", "failed", "cancelled"):
            raise ValueError(f"invalid command end state: {status}")
        now_iso = _iso(_now())
        with self.tx() as c:
            cur = c.execute(
                "UPDATE commands SET status=?, result_ref=?, lease_owner=NULL,"
                " lease_until=NULL, updated_at=?"
                " WHERE id=? AND status='running' AND fencing_token=?",
                (status, result_ref or "", now_iso, command_id, int(fencing_token)),
            )
        return int(getattr(cur, "rowcount", 0) or 0) > 0

    # ---- command_write_authorizations ----

    def create_write_authorization(
        self,
        *,
        organization_id: str,
        command_id: str,
        step_key: str,
        purpose: str = "",
        plan_hash: str = "",
        configuration_hash: str = "",
        fencing_token: int = 0,
        recovery_epoch: int = 1,
        expires_at: str = "",
        state: str = "issued",
        result_ref: str = "",
        guard_command_id: str = "",
        guard_organization_id: str = "",
        guard_fencing_token: int = 0,
        guard_lease_min: str = "",
        guard_operation_statuses: tuple[str, ...] | list[str] = (),
    ) -> dict[str, Any] | None:
        """단일 단계 write_grant 발급 — (command_id,step_key) UNIQUE.

        완료 단계 재발급은 IntegrityError로 차단된다(호출부가 기존 행을
        조회해 state를 확인). state 기본값 'issued' — 소비/완료/폐기
        전이는 update_write_authorization_state의 CAS가 담당한다.

        guard_command_id를 주면 INSERT ... SELECT ... WHERE EXISTS 형태의
        조건부 삽입이 된다 — command running+fence+lease·operation
        writable·connector 미revoked를 삽입 문장 안에서 원자적으로
        재확인한다(PG read-committed 다중 인스턴스 경합 대응, SQLite는
        BEGIN IMMEDIATE로 이미 직렬화되지만 동일 SQL로 동작). 가드
        불충족 시 0행 삽입으로 None을 반환한다 — UNIQUE 충돌은 여전히
        _integrity_errors로 전파된다."""
        now = _iso(_now())
        wid = _new_id()
        values = (
            wid,
            organization_id,
            command_id,
            step_key,
            purpose,
            plan_hash,
            configuration_hash,
            int(fencing_token),
            int(recovery_epoch),
            expires_at,
            result_ref,
            state,
            now,
            now,
        )
        cols = (
            "id,organization_id,command_id,step_key,purpose,plan_hash,"
            "configuration_hash,fencing_token,recovery_epoch,expires_at,"
            "result_ref,state,created_at,updated_at"
        )
        if guard_command_id:
            exists_sql, guard_params = _guard_params(
                command_id=guard_command_id,
                organization_id=guard_organization_id,
                fencing_token=guard_fencing_token,
                lease_min=guard_lease_min,
                operation_statuses=guard_operation_statuses,
            )
            sql = (
                f"INSERT INTO command_write_authorizations({cols})"
                " SELECT ?,?,?,?,?,?,?,?,?,?,?,?,?,?"
                f" WHERE {exists_sql}"
            )
            params: tuple[Any, ...] | list[Any] = [*values, *guard_params]
        else:
            sql = (
                f"INSERT INTO command_write_authorizations({cols})"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            )
            params = values
        with self.tx() as c:
            c.execute(sql, params)
        row = self._conn.execute(
            "SELECT * FROM command_write_authorizations WHERE id=?", (wid,)
        ).fetchone()
        if row is None:
            # 가드 불충족(0행 삽입) — 조건이 트랜잭션 사이에 깨졌다.
            return None
        return dict(row)

    def get_write_authorization(self, authorization_id: str) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM command_write_authorizations WHERE id=?", (authorization_id,)
        ).fetchone()
        return dict(r) if r else None

    def get_write_authorization_by_step(
        self, command_id: str, step_key: str
    ) -> dict[str, Any] | None:
        """(command_id, step_key) 단일 단계 grant 조회 — UNIQUE 제약의
        조회면. authorize-write 재발급 CAS의 기존 행 확인에 사용한다."""
        r = self._conn.execute(
            "SELECT * FROM command_write_authorizations WHERE command_id=? AND step_key=?",
            (command_id, step_key),
        ).fetchone()
        return dict(r) if r else None

    def list_for_command(
        self,
        organization_id: str,
        command_id: str,
        *,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """명령의 단계별 grant 목록 — step_key ASC (실행 순서 가정)."""
        from .util import _clamp_limit

        n = _clamp_limit(limit, default=500, maximum=5000)
        sql = (
            "SELECT * FROM command_write_authorizations"
            " WHERE organization_id=? AND command_id=?"
            " ORDER BY step_key ASC, created_at ASC LIMIT ?"
        )
        rows = self._conn.execute(sql, (organization_id, command_id, n)).fetchall()
        return [dict(r) for r in rows]

    def update_write_authorization_state(
        self,
        authorization_id: str,
        *,
        expected_state: str,
        state: str,
        result_ref: str | None = None,
        fencing_token: int | None = None,
        guard_command_id: str = "",
        guard_organization_id: str = "",
        guard_fencing_token: int = 0,
        guard_lease_min: str = "",
        guard_operation_statuses: tuple[str, ...] | list[str] = (),
    ) -> dict[str, Any] | None:
        """grant 상태 전이 CAS — 현재 state가 expected_state와 다르면 None.

        미실행 grant 재발급(issued→issued 갱신은 별도 경로)·소비
        (issued→consumed)·완료(completed) 전이를 직렬화한다. state enum
        검증은 서비스 계층(writegrants) 책임. fencing_token을 함께
        넘기면 재발급으로 바뀐 fence를 컬럼에도 반영한다 — 응답이 최신
        fence를 반환하도록 result_ref JSON과 컬럼을 일치시킨다.

        guard_command_id를 주면 state CAS에 command running+fence+lease·
        operation writable·connector 미revoked EXISTS를 AND로 추가한다 —
        재발급 CAS가 command cancel·재claim과 원자적으로 직렬화되도록
        한다(PG read-committed 다중 인스턴스 경합 대응). 가드 불충족도
        rowcount=0 → None으로 수렴한다."""
        now = _iso(_now())
        sets = "state=?, updated_at=?"
        params: list[Any] = [state, now]
        if result_ref is not None:
            sets += ", result_ref=?"
            params.append(result_ref)
        if fencing_token is not None:
            sets += ", fencing_token=?"
            params.append(int(fencing_token))
        where = "id=? AND state=?"
        where_params: list[Any] = [authorization_id, expected_state]
        if guard_command_id:
            exists_sql, guard_params = _guard_params(
                command_id=guard_command_id,
                organization_id=guard_organization_id,
                fencing_token=guard_fencing_token,
                lease_min=guard_lease_min,
                operation_statuses=guard_operation_statuses,
            )
            where += f" AND {exists_sql}"
            where_params += guard_params
        with self.tx() as c:
            cur = c.execute(
                f"UPDATE command_write_authorizations SET {sets}"  # noqa: S608 — sets는 고정 컬럼명
                f" WHERE {where}",
                [*params, *where_params],
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                return None
        return self.get_write_authorization(authorization_id)

    def recover_reissuing_write_authorization(
        self, authorization_id: str, *, stale_before: str
    ) -> dict[str, Any] | None:
        """reissuing 고착 회복 — updated_at이 stale_before보다 오래된
        reissuing 행만 issued로 CAS 복귀한다.

        재발급은 issued→reissuing→issued 두 CAS로 직렬화되는데, 두 CAS
        사이에 프로세스가 죽거나 guard 불일치로 두 번째 CAS가 실패하면
        행이 reissuing에 영구 고착돼 이후 모든 재발급·결과 반영이
        conflict가 된다. updated_at 임계로 '진행 중'과 '고착'을 구분해
        고착 행만 되돌린다 — 신선한 reissuing(실제 동시 재발급 진행 중)은
        건드리지 않는다."""
        now = _iso(_now())
        with self.tx() as c:
            cur = c.execute(
                "UPDATE command_write_authorizations SET state='issued',"
                " updated_at=? WHERE id=? AND state='reissuing'"
                " AND updated_at<?",
                (now, authorization_id, stale_before),
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                return None
        return self.get_write_authorization(authorization_id)

    # state 값('issued'/'reissuing')은 서비스 계층(writegrants)의 어휘 —
    # 원장은 임의 문자열 state를 받으며 아래 기본값은 그 어휘와의 약속이다.
    _UNFINISHED_GRANT_STATES: tuple[str, ...] = ("issued", "reissuing")

    def list_unfinished_grants_for_command(
        self,
        organization_id: str,
        command_id: str,
        *,
        states: tuple[str, ...] | list[str] | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """command의 미종결 grant 조회 — command 종료 시 수렴(converge)
        대상 선별용. states 기본값은 writegrants의 미완료 어휘
        ('issued','reissuing') — completed/revoked/expired는 제외된다."""
        from .util import _clamp_limit

        n = _clamp_limit(limit, default=500, maximum=5000)
        wanted = tuple(states) if states is not None else self._UNFINISHED_GRANT_STATES
        if not wanted:
            return []
        marks = ",".join("?" for _ in wanted)
        sql = (
            "SELECT * FROM command_write_authorizations"  # noqa: S608 — IN 절은 '?' 플레이스홀더 나열만 보간
            f" WHERE organization_id=? AND command_id=? AND state IN ({marks})"
            " ORDER BY step_key ASC, created_at ASC LIMIT ?"
        )
        rows = self._conn.execute(sql, [organization_id, command_id, *wanted, n]).fetchall()
        return [dict(r) for r in rows]

    def revoke_unfinished_write_authorizations(
        self,
        organization_id: str,
        command_id: str,
        *,
        states: tuple[str, ...] | list[str] | None = None,
    ) -> int:
        """command 종료 시 미보고 grant 일괄 폐기 — state='revoked' 단일
        UPDATE로 원자화한다.

        사용법(호출부는 services 계층 소유): finish_command 성공과 같은
        tx 안에서 호출하면 'command는 끝났는데 grant는 issued'인 고아
        권한이 원자적으로 수렴한다. 예:
            with store.tx():
                ... finish_command(...) 가 True이면
                store.revoke_unfinished_write_authorizations(org, cid)
        'issued' 외 'reissuing'도 포함한다 — 폐기된 reissuing 위에서
        진행 중이던 재발급의 두 번째 CAS는 실패해 conflict로 수렴하고
        행은 revoked로 확정된다(고착 방지). 이미 completed/revoked/
        expired인 행은 건드리지 않는다 — 보고된 grant의 완료 전이는
        유지된다."""
        wanted = tuple(states) if states is not None else self._UNFINISHED_GRANT_STATES
        if not wanted:
            return 0
        marks = ",".join("?" for _ in wanted)
        now = _iso(_now())
        with self.tx() as c:
            cur = c.execute(
                "UPDATE command_write_authorizations SET state='revoked',"  # noqa: S608 — IN 절은 '?' 플레이스홀더 나열만 보간
                " updated_at=? WHERE organization_id=? AND command_id=?"
                f" AND state IN ({marks})",
                [now, organization_id, command_id, *wanted],
            )
        return int(getattr(cur, "rowcount", 0) or 0)
