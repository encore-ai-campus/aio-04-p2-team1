# mypy: disable-error-code="attr-defined"
"""RuntimeSessionsStoreMixin — runtime_sessions·runtime_messages.

runtime_domain 패키지 분할의 일부 — RuntimeDomainStoreMixin의
runtime_sessions / runtime_messages 섹션.

메모리 진실 원천은 runtime_messages다 — seq는 세션 내 MAX(seq)+1로
자동 부여하고, append는 tx(immediate=True)로 check-then-act 경합을
직렬화한다."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from ._common import _clamp_limit, _iso, _j, _new_id, _now


class RuntimeSessionsStoreMixin:
    # ---- runtime_sessions / runtime_messages ----

    def create_runtime_session(
        self,
        organization_id: str,
        *,
        agent_id: str,
        title: str = "",
        created_by: str = "",
    ) -> dict[str, Any]:
        sid = _new_id()
        now = _iso(_now())
        with self.tx() as c:
            c.execute(
                "INSERT INTO runtime_sessions(id,organization_id,agent_id,"
                "title,created_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (sid, organization_id, agent_id, title, created_by, now, now),
            )
        row = self.get_runtime_session(sid)
        assert row is not None
        return row

    def get_runtime_session(self, session_id: str) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM runtime_sessions WHERE id=?", (session_id,)
        ).fetchone()
        return dict(r) if r else None

    def list_runtime_sessions(
        self,
        organization_id: str,
        *,
        agent_id: str = "",
        created_by: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """세션 목록 — updated_at DESC(최근 활동 순)."""
        n = _clamp_limit(limit, default=50, maximum=1000)
        sql = "SELECT * FROM runtime_sessions WHERE organization_id=?"
        params: list[Any] = [organization_id]
        if agent_id:
            sql += " AND agent_id=?"
            params.append(agent_id)
        if created_by is not None:
            sql += " AND created_by=?"
            params.append(created_by)
        sql += " ORDER BY updated_at DESC, id DESC LIMIT ?"
        params.append(n)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def append_runtime_message(
        self,
        organization_id: str,
        session_id: str,
        *,
        role: str,
        content: str = "",
        run_id: str = "",
        tool_calls: Any = None,
        tool_call_id: str = "",
    ) -> dict[str, Any]:
        """메시지 추가 — seq는 세션 내 MAX(seq)+1 자동 부여.

        tx(immediate=True)로 SQLite 쓰기 잠금을 즉시 잡아 check-then-act
        경합을 직렬화한다(PG는 단일 연결 tx가 행 잠금 수준에서 직렬화 —
        동시 append의 seq 중복 가능성은 UNIQUE 제약이 없어 허용한다).
        세션이 organization_id 소유가 아니면 ValueError."""
        sess = self.get_runtime_session(session_id)
        if sess is None or sess["organization_id"] != organization_id:
            raise ValueError("runtime session not found in organization")
        mid = _new_id()
        now_dt = _now()
        now = _iso(now_dt)
        expires = _iso(
            now_dt + timedelta(days=int(getattr(self, "runtime_message_retention_days", 30)))
        )
        with self.tx(immediate=True) as c:
            row = c.execute(
                "SELECT COALESCE(MAX(seq),0)+1 AS next_seq"
                " FROM runtime_messages WHERE session_id=?",
                (session_id,),
            ).fetchone()
            seq = int(row["next_seq"] if isinstance(row, dict) else row[0])
            c.execute(
                "INSERT INTO runtime_messages(id,session_id,run_id,seq,role,"
                "content,tool_calls,tool_call_id,compacted,created_at,expires_at)"
                " VALUES(?,?,?,?,?,?,?,?,0,?,?)",
                (
                    mid,
                    session_id,
                    run_id,
                    seq,
                    role,
                    content,
                    _j(tool_calls, "[]") if tool_calls is not None else "[]",
                    tool_call_id,
                    now,
                    expires,
                ),
            )
        row = self._conn.execute("SELECT * FROM runtime_messages WHERE id=?", (mid,)).fetchone()
        assert row is not None
        return dict(row)

    def list_runtime_messages(
        self,
        organization_id: str,
        session_id: str,
        *,
        after_seq: int = 0,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """메시지 목록 — seq ASC 순(대화 재생 순서). after_seq 이후만."""
        n = _clamp_limit(limit, default=500, maximum=1000)
        sess = self.get_runtime_session(session_id)
        if sess is None or sess["organization_id"] != organization_id:
            return []
        rows = self._conn.execute(
            "SELECT * FROM runtime_messages WHERE session_id=? AND seq>? ORDER BY seq ASC LIMIT ?",
            (session_id, int(after_seq), n),
        ).fetchall()
        return [dict(r) for r in rows]

    def purge_expired_runtime_messages(self, now_iso: str | None = None) -> int:
        """만료된 runtime message를 삭제한다.

        비종단 run이 있는 세션은 이전 이력도 모델 입력으로 다시 읽히므로
        만료됐어도 보존한다."""
        cutoff = now_iso or _iso(_now())
        with self.tx() as c:
            cur = c.execute(
                "DELETE FROM runtime_messages"
                " WHERE expires_at IS NOT NULL AND expires_at<?"
                " AND NOT EXISTS ("
                " SELECT 1 FROM agent_sessions s"
                " JOIN runs r ON r.session_id=s.id"
                " WHERE s.external_session_id='runtime:' || runtime_messages.session_id"
                " AND r.status NOT IN ('completed','failed','cancelled')"
                " )",
                (cutoff,),
            )
        return int(getattr(cur, "rowcount", 0) or 0)

    def mark_runtime_messages_compacted(
        self, organization_id: str, session_id: str, *, before_seq: int
    ) -> int:
        """seq < before_seq인 메시지를 compacted=1로 표시 — compaction이
        이전 턴을 요약으로 대체했음을 기록한다. 표시된 행 수를 반환."""
        sess = self.get_runtime_session(session_id)
        if sess is None or sess["organization_id"] != organization_id:
            raise ValueError("runtime session not found in organization")
        with self.tx() as c:
            cur = c.execute(
                "UPDATE runtime_messages SET compacted=1"
                " WHERE session_id=? AND seq<? AND compacted=0",
                (session_id, int(before_seq)),
            )
        return int(getattr(cur, "rowcount", 0) or 0)
