# mypy: disable-error-code="attr-defined"
"""RuntimeFeedbackStoreMixin — 사용자 피드백 로그 (migration 12).

runtime_domain 패키지 분할의 일부 — RuntimeDomainStoreMixin의
runtime_feedback 섹션."""

from __future__ import annotations

from typing import Any

from ._common import _clamp_limit, _iso, _new_id, _now


class RuntimeFeedbackStoreMixin:
    # ---- 사용자 피드백 로그 (migration 12) ----

    def upsert_runtime_feedback(
        self,
        *,
        organization_id: str,
        run_id: str,
        message_id: str = "",
        session_id: str = "",
        rating: int,
        reason: str = "",
        comment: str = "",
        latency_ms: int = 0,
        actor: str = "",
    ) -> dict[str, Any]:
        """메시지 단위 thumbs upsert — (org, run_id, message_id) 자연키.

        동일 키 재호출(중복 클릭)은 rating/reason/comment/latency/actor만
        갱신하고 id·created_at은 최초 값을 보존한다."""
        now = _iso(_now()) or ""
        with self.tx() as c:
            c.execute(
                "INSERT INTO runtime_feedback ("
                "id, organization_id, run_id, session_id, message_id, rating,"
                " reason, comment, latency_ms, actor, created_at, updated_at"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(organization_id, run_id, message_id) DO UPDATE SET"
                " session_id=excluded.session_id,"
                " rating=excluded.rating,"
                " reason=excluded.reason,"
                " comment=excluded.comment,"
                " latency_ms=excluded.latency_ms,"
                " actor=excluded.actor,"
                " updated_at=excluded.updated_at",
                (
                    _new_id(),
                    organization_id,
                    run_id,
                    session_id,
                    message_id,
                    int(rating),
                    reason,
                    comment,
                    int(latency_ms),
                    actor,
                    now,
                    now,
                ),
            )
            row = c.execute(
                "SELECT * FROM runtime_feedback"
                " WHERE organization_id=? AND run_id=? AND message_id=?",
                (organization_id, run_id, message_id),
            ).fetchone()
        assert row is not None
        return dict(row)

    def list_runtime_feedback(
        self,
        *,
        organization_id: str,
        run_id: str = "",
        rating: int | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """조직 스코프 피드백 목록 — updated_at DESC(최근 갱신 우선)."""
        sql = "SELECT * FROM runtime_feedback WHERE organization_id=?"
        params: list[Any] = [organization_id]
        if run_id:
            sql += " AND run_id=?"
            params.append(run_id)
        if rating is not None:
            sql += " AND rating=?"
            params.append(int(rating))
        sql += " ORDER BY updated_at DESC, id DESC LIMIT ?"
        params.append(_clamp_limit(limit, default=50, maximum=1000))
        rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [dict(r) for r in rows]
