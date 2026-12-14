# mypy: disable-error-code="attr-defined"
"""PlatformStoreMixin — 감사·큐·outbox·멱등성 foundation 헬퍼.

07_DB_설계서 §7(audit_logs)·§8(jobs/outbox/idempotency_records) 테이블의
저수준 접근만 제공한다. 도메인별 호출부는 기능 구현 단계에서 추가한다.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import timedelta
from typing import Any

from .util import _iso, _now


def _new_id() -> str:
    return uuid.uuid4().hex


class PlatformStoreMixin:
    # ---- audit_logs (append-only) ----

    def audit(
        self,
        organization_id: str,
        actor_type: str,
        actor_id: str,
        action: str,
        details: dict[str, Any] | None = None,
        *,
        decision: str = "",
        reason: str = "",
        operation_id: str | None = None,
        request_id: str = "",
    ) -> str:
        """감사 행 추가 — append-only. 비밀 원문은 호출부가 마스킹해 넘긴다.

        반환: 생성된 audit row id."""
        aid = _new_id()
        with self.tx() as c:
            c.execute(
                "INSERT INTO audit_logs(id,organization_id,actor_type,actor_id,"
                "operation_id,action,decision,reason,request_id,redacted_details,"
                "recorded_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    aid,
                    organization_id or "",
                    actor_type or "",
                    actor_id or "",
                    operation_id,
                    action,
                    decision,
                    reason,
                    request_id,
                    json.dumps(details or {}, ensure_ascii=False),
                    _iso(_now()),
                ),
            )
        return aid

    def list_audit_logs(
        self,
        organization_id: str,
        *,
        limit: int = 50,
        cursor: str | None = None,
    ) -> list[dict[str, Any]]:
        """조직 감사 로그 조회 — recorded_at,id 내림차순 keyset 페이지.
        라우터 +1 피크를 수용하도록 상한은 페이지 크기보다 크게 둔다."""
        from .util import _clamp_limit

        n = _clamp_limit(limit, default=50, maximum=1000)
        sql = "SELECT * FROM audit_logs WHERE organization_id=?"
        params: list[Any] = [organization_id]
        if cursor:
            # cursor = "<recorded_at>|<id>" — keyset (recorded_at,id) DESC
            try:
                ts, rid = cursor.rsplit("|", 1)
                sql += " AND (recorded_at < ? OR (recorded_at = ? AND id < ?))"
                params += [ts, ts, rid]
            except ValueError:
                pass
        sql += " ORDER BY recorded_at DESC, id DESC LIMIT ?"
        params.append(n + 1)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows[:n]]

    # ---- jobs (lease 큐 — SKIP LOCKED는 PG 전용, SQLite는 직렬화에 의존) ----

    def create_job(
        self,
        kind: str,
        organization_id: str = "",
        resource_id: str = "",
        available_at: str | None = None,
    ) -> dict[str, Any]:
        jid = _new_id()
        now = _iso(_now())
        avail = available_at or now
        with self.tx() as c:
            c.execute(
                "INSERT INTO jobs(id,organization_id,kind,resource_id,state,attempts,"
                "available_at,fencing_token,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (jid, organization_id, kind, resource_id, "queued", 0, avail, 0, now, now),
            )
        row = self._conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
        assert row is not None
        return dict(row)

    # ---- outbox ----

    def enqueue_outbox(
        self,
        aggregate_id: str,
        event_type: str,
        organization_id: str = "",
        payload_ref: str = "",
    ) -> str:
        """원장 변경과 같은 tx에서 호출 — dispatcher가 재전달한다."""
        oid = _new_id()
        with self.tx() as c:
            c.execute(
                "INSERT INTO outbox(id,organization_id,aggregate_id,event_type,"
                "payload_ref,attempts,created_at) VALUES(?,?,?,?,?,?,?)",
                (oid, organization_id, aggregate_id, event_type, payload_ref, 0, _iso(_now())),
            )
        return oid

    # ---- idempotency_records ----

    # 선점(pending) 후 응답 기록까지 걸릴 수 있는 최대 시간 — 이 시간을 넘긴
    # pending 행은 핸들러 크래시로 보고 다음 claim이 재선점한다.
    _IDEMPOTENCY_PENDING_STALE_SECONDS = 600

    @staticmethod
    def hash_request_body(body: str) -> str:
        """멱등성 body hash — 정규화된 요청 본문의 SHA-256."""
        return hashlib.sha256(body.encode("utf-8")).hexdigest()

    def idempotency_claim(
        self,
        principal_id: str,
        route: str,
        key_hash: str,
        body_hash: str,
        *,
        ttl_hours: int = 24,
    ) -> dict[str, Any]:
        """멱등 키 원자 선점 — 동시 동일 요청의 이중 실행을 막는다(06 §1.2).

        반환 {"state": "claimed", "row": pending 행} — 호출부는 핸들러
        실행 후 idempotency_store로 응답을 채운다.
        반환 {"state": "existing", "row": 기존 행} — body_hash 비교와
        response_status(없으면 처리 중) 판정은 호출부 책임.

        같은 tx에서 만료 행과 stale pending 행을 제거하므로 TTL 경과 후
        동일 키 재사용이 영구 실패로 굳는 일도 없다."""
        now = _now()
        now_iso = _iso(now)
        stale_iso = _iso(now - timedelta(seconds=self._IDEMPOTENCY_PENDING_STALE_SECONDS))
        iid = _new_id()
        exp = now + timedelta(hours=ttl_hours)
        with self.tx(immediate=True) as c:
            c.execute(
                "DELETE FROM idempotency_records WHERE principal_id=? AND route=?"
                " AND key_hash=? AND (expires_at<=?"
                " OR (response_status IS NULL AND created_at<=?))",
                (principal_id, route, key_hash, now_iso, stale_iso),
            )
            existing = c.execute(
                "SELECT * FROM idempotency_records WHERE principal_id=? AND route=? AND key_hash=?",
                (principal_id, route, key_hash),
            ).fetchone()
            if existing is not None:
                return {"state": "existing", "row": dict(existing)}
            # INSERT OR IGNORE — PG는 ON CONFLICT DO NOTHING으로 번역된다.
            # 경합으로 상대가 먼저 넣었으면 rowcount=0이고 아래 재조회가
            # 상대의 pending 행을 existing으로 돌려준다.
            cur = c.execute(
                "INSERT OR IGNORE INTO idempotency_records(id,principal_id,route,"
                "key_hash,body_hash,resource_id,response_status,"
                "redacted_response,expires_at,created_at)"
                " VALUES(?,?,?,?,?,? ,NULL,'',?,?)",
                (
                    iid,
                    principal_id,
                    route,
                    key_hash,
                    body_hash,
                    "",
                    _iso(exp),
                    now_iso,
                ),
            )
            row = c.execute(
                "SELECT * FROM idempotency_records WHERE principal_id=? AND route=? AND key_hash=?",
                (principal_id, route, key_hash),
            ).fetchone()
            assert row is not None
            d = dict(row)
            if int(getattr(cur, "rowcount", 0) or 0) == 0 or d.get("id") != iid:
                return {"state": "existing", "row": d}
            return {"state": "claimed", "row": d}

    def idempotency_lookup(
        self, principal_id: str, route: str, key_hash: str
    ) -> dict[str, Any] | None:
        """유효(미만료) 멱등 레코드 조회."""
        r = self._conn.execute(
            "SELECT * FROM idempotency_records"
            " WHERE principal_id=? AND route=? AND key_hash=? AND expires_at>?",
            (principal_id, route, key_hash, _iso(_now())),
        ).fetchone()
        return dict(r) if r else None

    def idempotency_store(
        self,
        principal_id: str,
        route: str,
        key_hash: str,
        body_hash: str,
        *,
        resource_id: str = "",
        response_status: int | None = None,
        redacted_response: str = "",
        ttl_hours: int = 24,
    ) -> str:
        """멱등 레코드 저장 — credential·일회 등록 응답 원문은 넣지 않는다
        (07 §8: 응답 원문 대신 검증 참조/요약만 redacted_response에 둔다)."""
        iid = _new_id()
        now = _now()
        exp = now + timedelta(hours=ttl_hours)
        exp_iso = _iso(exp)
        now_iso = _iso(now)
        with self.tx() as c:
            # idempotency_claim이 만든 pending 행을 완성 — 응답이 아직 없는
            # 행만 갱신해, 선점 후 다른 요청이 재생/충돌 판정한 행을 덮지 않는다.
            cur = c.execute(
                "UPDATE idempotency_records SET body_hash=?, resource_id=?,"
                " response_status=?, redacted_response=?, expires_at=?"
                " WHERE principal_id=? AND route=? AND key_hash=?"
                " AND response_status IS NULL",
                (
                    body_hash,
                    resource_id,
                    response_status,
                    redacted_response,
                    exp_iso,
                    principal_id,
                    route,
                    key_hash,
                ),
            )
            if int(getattr(cur, "rowcount", 0) or 0) > 0:
                return iid
            # pending 행이 없으면(claim 없이 직접 호출·만료 정리 경합)
            # 새 레코드로 기록 — UNIQUE 충돌은 OR IGNORE가 흡수한다.
            c.execute(
                "INSERT OR IGNORE INTO idempotency_records(id,principal_id,route,"
                "key_hash,body_hash,resource_id,response_status,"
                "redacted_response,expires_at,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    iid,
                    principal_id,
                    route,
                    key_hash,
                    body_hash,
                    resource_id,
                    response_status,
                    redacted_response,
                    exp_iso,
                    now_iso,
                ),
            )
        return iid

    def idempotency_release(
        self, principal_id: str, route: str, key_hash: str
    ) -> None:
        """pending(응답 미기록) 멱등 행 해제 — claim 이후 핸들러가 검증
        오류 등으로 store_response 없이 종료할 때 호출한다. 완료된
        행(response_status 있음)은 절대 지우지 않는다."""
        with self.tx() as c:
            c.execute(
                "DELETE FROM idempotency_records WHERE principal_id=? AND route=?"
                " AND key_hash=? AND response_status IS NULL",
                (principal_id, route, key_hash),
            )

    def purge_expired_idempotency(self) -> int:
        """만료 멱등 레코드 정리 — 주기적 정리 잡에서 호출."""
        with self.tx() as c:
            cur = c.execute("DELETE FROM idempotency_records WHERE expires_at<?", (_iso(_now()),))
        return int(getattr(cur, "rowcount", 0) or 0)
