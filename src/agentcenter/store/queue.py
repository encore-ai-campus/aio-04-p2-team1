# mypy: disable-error-code="attr-defined"
"""QueueStoreMixin — jobs lease 큐 + outbox 발행 (07_DB_설계서 §8).

jobs는 `FOR UPDATE SKIP LOCKED`(PG) 또는 직렬화된 SQLite tx로 claim하고
fencing_token을 발급한다. 상태 갱신은 현재 fencing token 조건을 요구해
만료된 워커의 stale 결과가 원장을 오염시키지 못하게 한다(UT-024).

outbox는 원장 변경과 같은 tx에서 enqueue되고(호출부 책임), dispatcher가
미발행 행을 due_outbox로 읽어 published_at을 찍는다. 재시작 시 미발행
행이 그대로 남아 재전달된다(IT-011).
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from .util import _dt, _iso, _now


def _new_id() -> str:
    return uuid.uuid4().hex


class QueueStoreMixin:
    # ---- jobs (lease 큐) ----

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        r = self._conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(r) if r else None

    def list_jobs(
        self,
        organization_id: str,
        *,
        state: str = "",
        limit: int = 50,
        cursor: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """조직 job 목록 — created_at,id DESC keyset 페이지.

        cursor는 라우터가 푼 (created_at,id) 튜플. 라우터의 +1 피크를
        수용하도록 상한은 페이지 크기보다 크게 둔다."""
        from .util import _clamp_limit

        n = _clamp_limit(limit, default=50, maximum=1000)
        sql = "SELECT * FROM jobs WHERE organization_id=?"
        params: list[Any] = [organization_id]
        if state:
            sql += " AND state=?"
            params.append(state)
        if cursor is not None:
            ts, jid = cursor
            sql += " AND (created_at < ? OR (created_at = ? AND id < ?))"
            params += [ts, ts, jid]
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(n + 1)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows[:n]]

    def job_resource_ids_since(self, kind: str, since_iso: str) -> set[str]:
        """since_iso 이후 생성된 해당 kind job의 resource_id 집합.

        스케줄러류 중복 enqueue 방지용 — 호출부가 이미 큐잉된 대상을
        건너뛸 수 있게 한다."""
        rows = self._conn.execute(
            "SELECT DISTINCT resource_id FROM jobs WHERE kind=? AND created_at>=?",
            (kind, since_iso),
        ).fetchall()
        return {str(r["resource_id"] or "") for r in rows}

    def claim_job(
        self, kind: str | None = None, *, lease_seconds: int = 300, owner: str = ""
    ) -> dict[str, Any] | None:
        """due job 1건을 원자 claim — (job dict + fencing_token) 반환, 없으면 None.

        PG는 FOR UPDATE SKIP LOCKED로 동시 워커가 같은 행을 집지 않는다.
        fencing_token은 claim마다 +1 — 이전 claim의 fence는 finish/fail에서
        거부된다. lease_until은 워커 크래시 시 만료 후 재claim되도록 한다."""
        now = _now()
        now_iso = _iso(now)
        lease_until = _iso(now + timedelta(seconds=max(1, lease_seconds)))
        owner_id = owner or _new_id()
        # 후보 선택 — kind 필터 + queued & available_at<=now
        sql = "SELECT id FROM jobs WHERE state='queued' AND available_at<=?"
        params: list[Any] = [now_iso]
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        sql += " ORDER BY available_at ASC, created_at ASC LIMIT 1"
        with self.tx(immediate=True) as c:
            if self._pg:
                row = c.execute(sql + " FOR UPDATE SKIP LOCKED", params).fetchone()
            else:
                # SQLite는 단일 라이터 — 직렬화된 tx 안에서 같은 SELECT.
                # 다른 프로세스가 먼저 claim하면 아래 UPDATE의 state 조건이 걸러낸다.
                row = c.execute(sql, params).fetchone()
            if row is None:
                return None
            jid = row["id"] if isinstance(row, dict) else row[0]
            cur = c.execute(
                "UPDATE jobs SET state='running', lease_owner=?, lease_until=?,"
                " fencing_token=fencing_token+1, attempts=attempts+1,"
                " updated_at=? WHERE id=? AND state='queued'",
                (owner_id, lease_until, now_iso, jid),
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                return None
            fresh = c.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
            if fresh is None:
                return None
            return dict(fresh)

    def finish_job(
        self,
        job_id: str,
        *,
        fencing_token: int,
        state: str,
        error_code: str = "",
    ) -> bool:
        """claim한 job의 종료 상태 기록 — 현재 fencing token이 아니면 False.

        허용 종료 상태: completed/failed/cancelled. running→queued 재큐는
        release_job을 사용한다."""
        if state not in ("completed", "failed", "cancelled"):
            raise ValueError(f"invalid job end state: {state}")
        now_iso = _iso(_now())
        with self.tx() as c:
            cur = c.execute(
                "UPDATE jobs SET state=?, error_code=?, lease_owner=NULL,"
                " lease_until=NULL, updated_at=?"
                " WHERE id=? AND state='running' AND fencing_token=?",
                (state, error_code or "", now_iso, job_id, fencing_token),
            )
        return int(getattr(cur, "rowcount", 0) or 0) > 0

    def release_job(
        self,
        job_id: str,
        *,
        fencing_token: int,
        delay_seconds: int = 0,
        error_code: str = "",
    ) -> bool:
        """실패한 job을 재큐 — attempts 상한은 호출부(워커)가 판단한다.

        delay_seconds>0이면 available_at을 미래로 미뤄 백오프한다."""
        now = _now()
        avail = _iso(now + timedelta(seconds=max(0, delay_seconds)))
        now_iso = _iso(now)
        with self.tx() as c:
            cur = c.execute(
                "UPDATE jobs SET state='queued', error_code=?, lease_owner=NULL,"
                " lease_until=NULL, available_at=?, updated_at=?"
                " WHERE id=? AND state='running' AND fencing_token=?",
                (error_code or "", avail, now_iso, job_id, fencing_token),
            )
        return int(getattr(cur, "rowcount", 0) or 0) > 0

    def requeue_expired_jobs(self, *, max_attempts: int = 10, kinds=None) -> int:
        """lease_until이 지난 running job 복구 — 워커 크래시 복구.

        attempts가 max_attempts 이상인 job은 재큐 대신 failed
        (lease_exhausted)로 전이한다 — 핸들러는 정상이나 워커 프로세스가
        반복 크래시하는 poison job이 무한 재시도되지 않게 한다.

        kinds가 주어지면 그 kind의 job만 복구한다 — 레인 분리 워커에서
        다른 레인이 실행 중인 job을 중복 실행하지 않기 위함이다."""
        now_iso = _iso(_now())
        # 만료 running을 읽어 kind는 Python에서 거른다 — SQL 문자열 연결을
        # 만들지 않기 위함(정적 SQL + 값 바인딩만). lane별 kind 수는 작다.
        total = 0
        with self.tx() as c:
            rows = c.execute(
                "SELECT id, kind, attempts FROM jobs"
                " WHERE state='running' AND lease_until IS NOT NULL AND lease_until<?",
                (now_iso,),
            ).fetchall()
            for row in rows:
                # kinds=None은 전체 복구(단일 프로세스), 빈 집합은 복구 없음
                # (프로세스 분리 배포에서 빈 lane이 다른 lane의 job을 집지 않게).
                if kinds is not None and row["kind"] not in kinds:
                    continue
                # CAS — 조회 후 다른 워커가 재claim한 job을 되돌리지 않게
                # 갱신 조건에 state='running'을 유지한다(다중 프로세스 배포).
                if int(row["attempts"]) >= max_attempts:
                    c.execute(
                        "UPDATE jobs SET state='failed', error_code='lease_exhausted',"
                        " lease_owner=NULL, lease_until=NULL, updated_at=?"
                        " WHERE id=? AND state='running'",
                        (now_iso, row["id"]),
                    )
                else:
                    cur = c.execute(
                        "UPDATE jobs SET state='queued', lease_owner=NULL,"
                        " lease_until=NULL, updated_at=? WHERE id=? AND state='running'",
                        (now_iso, row["id"]),
                    )
                    total += int(getattr(cur, "rowcount", 0) or 0)
        return total

    # ---- outbox ----

    def due_outbox(self, limit: int = 100) -> list[dict[str, Any]]:
        """미발행 outbox 행 — published_at IS NULL, 생성 순."""
        from .util import _clamp_limit

        n = _clamp_limit(limit, default=100, maximum=1000)
        rows = self._conn.execute(
            "SELECT * FROM outbox WHERE published_at IS NULL ORDER BY created_at ASC LIMIT ?",
            (n,),
        ).fetchall()
        return [dict(r) for r in rows]

    def mark_outbox_published(self, outbox_ids: list[str]) -> int:
        """발행 완료 표시 — published_at을 찍는다. 재호출은 무해(멱등)."""
        if not outbox_ids:
            return 0
        now_iso = _iso(_now())
        marks = ",".join("?" for _ in outbox_ids)
        with self.tx() as c:
            cur = c.execute(
                f"UPDATE outbox SET published_at=? WHERE id IN ({marks})"  # noqa: S608 — marks는 '?' 플레이스홀더 반복
                " AND published_at IS NULL",
                [now_iso, *outbox_ids],
            )
        return int(getattr(cur, "rowcount", 0) or 0)

    def purge_published_outbox(self, older_than_hours: int = 168) -> int:
        """발행된 지 오래된 outbox 정리 — 보존 정책(기본 7일) 정리 잡용."""
        cutoff = _iso(_now() - timedelta(hours=max(1, older_than_hours)))
        with self.tx() as c:
            cur = c.execute(
                "DELETE FROM outbox WHERE published_at IS NOT NULL AND published_at<?",
                (cutoff,),
            )
        return int(getattr(cur, "rowcount", 0) or 0)

    # ---- lease 만료 복구 헬퍼 ----

    def lease_expired(self, iso_ts: str | None) -> bool:
        """lease_until 비교 헬퍼 — dict 행의 lease_until이 과거인지."""
        if not iso_ts:
            return True
        dt = _dt(iso_ts)
        return dt is None or dt <= _now()
