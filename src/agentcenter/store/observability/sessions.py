# mypy: disable-error-code="attr-defined"
"""SessionsMixin — agent_sessions 저장소 (spec 005, 07_DB §7).

observability 패키지 분할의 일부 — 세션 수명주기·조회·목록."""
from __future__ import annotations

from typing import Any

from ..util import _clamp_limit, _iso, _now
from ._common import _REVIEW_THREAD_SQL, _UNSET, _new_id


class SessionsMixin:
    # ---- agent_sessions ----

    def get_agent_session(
        self, agent_id: str, external_session_id: str
    ) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM agent_sessions WHERE agent_id=? AND external_session_id=?",
            (agent_id, external_session_id),
        ).fetchone()
        return dict(r) if r else None

    def create_agent_session(
        self,
        organization_id: str,
        *,
        agent_id: str,
        external_session_id: str,
        project_id: str = "",
        title: str = "",
        started_at: str | None = None,
    ) -> dict[str, Any]:
        sid = _new_id()
        now = _iso(_now())
        with self.tx() as c:
            c.execute(
                "INSERT INTO agent_sessions(id,organization_id,agent_id,project_id,"
                "external_session_id,title,started_at,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    sid,
                    organization_id,
                    agent_id,
                    project_id,
                    external_session_id,
                    title,
                    started_at or now,
                    now,
                    now,
                ),
            )
        row = self._conn.execute(
            "SELECT * FROM agent_sessions WHERE id=?", (sid,)
        ).fetchone()
        assert row is not None
        return dict(row)

    def touch_agent_session(
        self,
        session_id: str,
        *,
        started_at: str | None = None,
        ended_at: str | None = _UNSET,
        project_id: str | None = None,
        title: str | None = None,
    ) -> dict[str, Any] | None:
        """세션 수명주기 갱신 — session_started/ended 이벤트 투영용.

        project_id는 비어 있지 않은 값만 설정한다 — 이미 바인딩된
        project_id를 이후 이벤트가 덮어쓰지 않는다(호출부가 빈 값일
        때만 넘긴다)."""
        now = _iso(_now())
        sets = ["updated_at=?"]
        params: list[Any] = [now]
        if started_at is not None:
            sets.append("started_at=?")
            params.append(started_at)
        if ended_at is not _UNSET:
            sets.append("ended_at=?")
            params.append(ended_at)
        if project_id:
            # 최초 바인딩만 유지 — 이미 값이 있으면 COALESCE가 기존 값을
            # 보존한다(UPDATE 전체의 WHERE 가드가 아니므로 started_at 등
            # 다른 필드 갱신은 항상 적용된다). 동시 이벤트의 TOCTOU 덮어쓰기
            # 방지 — 판정이 아니라 같은 UPDATE 식 안에서 원자적으로 결정.
            sets.append("project_id=COALESCE(NULLIF(project_id,''),?)")
            params.append(project_id)
        if title:
            sets.append("title=?")
            params.append(title)
        params.append(session_id)
        with self.tx() as c:
            c.execute(
                f"UPDATE agent_sessions SET {', '.join(sets)} WHERE id=?",  # noqa: S608 — sets는 고정 컬럼명만 포함
                params,
            )
        return self.get_agent_session_by_id(session_id)

    def get_agent_session_by_id(self, session_id: str) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM agent_sessions WHERE id=?", (session_id,)
        ).fetchone()
        return dict(r) if r else None

    def find_agent_session_by_external(
        self, organization_id: str, external_session_id: str
    ) -> dict[str, Any] | None:
        """외부 session id로 조직 내 세션 조회 — id 또는 external_session_id."""
        r = self._conn.execute(
            "SELECT * FROM agent_sessions WHERE organization_id=?"
            " AND (id=? OR external_session_id=?)"
            " ORDER BY created_at ASC, id ASC LIMIT 1",
            (organization_id, external_session_id, external_session_id),
        ).fetchone()
        return dict(r) if r else None

    def list_agent_sessions(
        self,
        organization_id: str,
        *,
        agent_id: str = "",
        project_id: str = "",
        client_name: str = "",
        status: str = "",
        limit: int = 50,
        cursor: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """세션 목록 — updated_at,id DESC keyset 페이지(최근 활동 순).

        agents를 조인해 client_name/display_name/machine_id를 붙이고
        runs 개수를 서브쿼리로 계산한다 — run_count는 페이지·필터와
        무관하게 해당 세션의 전체 실행 수다. status는 저장 컬럼이
        아니라 ended_at 유무로 필터한다("active"/"ended")."""
        n = _clamp_limit(limit, default=50, maximum=1000)
        sql = (
            "SELECT s.*, a.client_name AS agent_client_name,"  # noqa: S608
            " a.display_name AS agent_display_name,"
            " a.machine_id AS agent_machine_id,"
            " (SELECT COUNT(*) FROM runs r WHERE r.organization_id=s.organization_id"
            " AND r.session_id=s.id) AS run_count,"
            + _REVIEW_THREAD_SQL
            + " AS is_review_thread"
            " FROM agent_sessions s"
            " JOIN agents a ON a.id=s.agent_id"
            " WHERE s.organization_id=?"
        )
        params: list[Any] = [organization_id]
        if agent_id:
            sql += " AND s.agent_id=?"
            params.append(agent_id)
        if project_id:
            sql += " AND s.project_id=?"
            params.append(project_id)
        if client_name:
            sql += " AND a.client_name=?"
            params.append(client_name)
        if status == "active":
            sql += " AND s.ended_at IS NULL"
        elif status == "ended":
            sql += " AND s.ended_at IS NOT NULL"
        if cursor is not None:
            ts, sid = cursor
            sql += " AND (s.updated_at < ? OR (s.updated_at = ? AND s.id < ?))"
            params += [ts, ts, sid]
        sql += " ORDER BY s.updated_at DESC, s.id DESC LIMIT ?"
        params.append(n + 1)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows[:n]]
