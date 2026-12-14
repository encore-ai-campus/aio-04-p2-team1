# mypy: disable-error-code="attr-defined"
"""AgentsMixin — agents·client_installations 저장소 (spec 005, 07_DB §7).

observability 패키지 분할의 일부 — 에이전트 실측/수동 등록과 설치 이력."""
from __future__ import annotations

from typing import Any

from ..util import _clamp_limit, _iso, _now
from ._common import _new_id


class AgentsMixin:
    # ---- agents ----

    @staticmethod
    def _agent_json(r: Any) -> dict[str, Any]:
        return dict(r)

    def create_agent(
        self,
        organization_id: str,
        *,
        machine_id: str = "",
        client_id: str = "",
        client_name: str = "",
        provider_family: str = "",
        surface: str = "",
        display_name: str = "",
        registration_mode: str = "connector",
        model_label: str | None = None,
        reported_work_status: str | None = None,
        evidence: str = "unknown",
        confirmed_by: str | None = None,
        last_confirmed_at: str | None = None,
        response_model: str | None = None,
        connection_state: str | None = None,
        last_seen_at: str | None = None,
    ) -> dict[str, Any]:
        aid = _new_id()
        now = _iso(_now())
        with self.tx() as c:
            c.execute(
                "INSERT INTO agents(id,organization_id,machine_id,client_id,"
                "client_name,provider_family,surface,display_name,"
                "registration_mode,model_label,reported_work_status,evidence,"
                "confirmed_by,last_confirmed_at,response_model,connection_state,"
                "last_seen_at,version,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    aid,
                    organization_id,
                    machine_id,
                    client_id,
                    client_name,
                    provider_family,
                    surface,
                    display_name or client_name,
                    registration_mode,
                    model_label,
                    reported_work_status,
                    evidence,
                    confirmed_by,
                    last_confirmed_at,
                    response_model,
                    connection_state,
                    last_seen_at,
                    1,
                    now,
                    now,
                ),
            )
        row = self.get_agent(aid)
        assert row is not None
        return row

    def get_agent(self, agent_id: str) -> dict[str, Any] | None:
        r = self._conn.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
        return self._agent_json(r) if r else None

    def get_connector_agent(
        self, organization_id: str, machine_id: str, client_name: str
    ) -> dict[str, Any] | None:
        """커넥터 실측 agent dedupe 조회 — (org,machine,client_name,connector)."""
        r = self._conn.execute(
            "SELECT * FROM agents WHERE organization_id=? AND machine_id=?"
            " AND client_name=? AND registration_mode='connector'"
            " ORDER BY created_at ASC, id ASC LIMIT 1",
            (organization_id, machine_id, client_name),
        ).fetchone()
        return self._agent_json(r) if r else None

    def list_agents(
        self,
        organization_id: str,
        *,
        machine_id: str = "",
        client_name: str = "",
        provider_family: str = "",
        registration_mode: str = "",
        limit: int = 50,
        cursor: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """에이전트 목록 — created_at,id ASC keyset 페이지.

        connection_state 필터는 저장 컬럼이 아니라 라우터가 계산값으로
        후처리한다(저장값은 heartbeat 시점의 캐시 — 읽기 경로는 항상
        connectors.last_seen_at 기준으로 재계산한다)."""
        n = _clamp_limit(limit, default=50, maximum=1000)
        # 현재 fleet 목록이므로 tombstone 머신의 agent는 숨긴다. manual hard
        # delete로 machine 행 자체가 없어진 legacy orphan 행은 기존처럼 남긴다
        # (NOT EXISTS는 tombstone이 있을 때만 false다).
        sql = (
            "SELECT * FROM agents WHERE organization_id=?"
            " AND (machine_id='' OR NOT EXISTS ("
            "SELECT 1 FROM machines m WHERE m.id=agents.machine_id"
            " AND m.retired_at IS NOT NULL))"
        )
        params: list[Any] = [organization_id]
        if machine_id:
            sql += " AND machine_id=?"
            params.append(machine_id)
        if client_name:
            sql += " AND client_name=?"
            params.append(client_name)
        if provider_family:
            sql += " AND provider_family=?"
            params.append(provider_family)
        if registration_mode:
            sql += " AND registration_mode=?"
            params.append(registration_mode)
        if cursor is not None:
            ts, aid = cursor
            sql += " AND (created_at > ? OR (created_at = ? AND id > ?))"
            params += [ts, ts, aid]
        sql += " ORDER BY created_at ASC, id ASC LIMIT ?"
        params.append(n + 1)
        rows = self._conn.execute(sql, params).fetchall()
        return [self._agent_json(r) for r in rows[:n]]

    def update_agent_cas(
        self,
        agent_id: str,
        *,
        expected_version: int,
        fields: dict[str, Any],
    ) -> dict[str, Any] | None:
        """agent 갱신 — version CAS. 충돌·미존재 시 None.

        fields는 화이트리스트 컬럼만 받는다(서비스 계층이 검증).
        version은 항상 +1, updated_at은 서버 시각."""
        allowed = {
            "machine_id",
            "client_id",
            "client_name",
            "provider_family",
            "surface",
            "display_name",
            "model_label",
            "reported_work_status",
            "evidence",
            "confirmed_by",
            "last_confirmed_at",
            "response_model",
            "connection_state",
            "last_seen_at",
        }
        sets = ["version=version+1", "updated_at=?"]
        params: list[Any] = [_iso(_now())]
        for col, val in fields.items():
            if col not in allowed:
                raise ValueError(f"agent field not updatable: {col}")
            sets.append(f"{col}=?")
            params.append(val)
        params += [agent_id, expected_version]
        with self.tx() as c:
            cur = c.execute(
                f"UPDATE agents SET {', '.join(sets)} WHERE id=? AND version=?",  # noqa: S608 — sets는 고정 컬럼명만 포함, 값은 전부 바인딩
                params,
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                return None
        return self.get_agent(agent_id)

    def touch_machine_agents_seen(
        self,
        organization_id: str,
        machine_id: str,
        *,
        last_seen_at: str,
        connection_state: str,
    ) -> int:
        """heartbeat 수신 시각 전파 — 해당 머신의 connector-mode agent만
        last_seen_at·connection_state를 갱신한다(manual agent는 연결 상태를
        갖지 않으므로 건드리지 않는다)."""
        now = _iso(_now())
        with self.tx() as c:
            cur = c.execute(
                "UPDATE agents SET last_seen_at=?, connection_state=?,"
                " updated_at=? WHERE organization_id=? AND machine_id=?"
                " AND registration_mode='connector'",
                (last_seen_at, connection_state, now, organization_id, machine_id),
            )
        return int(getattr(cur, "rowcount", 0) or 0)

    # ---- client_installations (수동 등록이 생성) ----

    def find_client_installation(
        self, organization_id: str, machine_id: str, client_name: str
    ) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM client_installations WHERE organization_id=?"
            " AND machine_id=? AND client_name=?"
            " ORDER BY created_at ASC, id ASC LIMIT 1",
            (organization_id, machine_id, client_name),
        ).fetchone()
        return dict(r) if r else None

    def create_client_installation(
        self,
        organization_id: str,
        *,
        machine_id: str,
        client_name: str,
        client_version: str = "",
        provider_family: str = "",
        surface: str = "",
        scope: str = "",
    ) -> dict[str, Any]:
        cid = _new_id()
        now = _iso(_now())
        with self.tx() as c:
            c.execute(
                "INSERT INTO client_installations(id,organization_id,machine_id,"
                "provider_family,client_name,client_version,surface,scope,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    cid,
                    organization_id,
                    machine_id,
                    provider_family,
                    client_name,
                    client_version,
                    surface,
                    scope,
                    now,
                    now,
                ),
            )
        row = self._conn.execute(
            "SELECT * FROM client_installations WHERE id=?", (cid,)
        ).fetchone()
        assert row is not None
        return dict(row)

    def update_client_installation_version(
        self, installation_id: str, *, client_version: str
    ) -> None:
        now = _iso(_now())
        with self.tx() as c:
            c.execute(
                "UPDATE client_installations SET client_version=?, updated_at=?"
                " WHERE id=?",
                (client_version, now, installation_id),
            )

    def latest_observed_model_for_agent(
        self, organization_id: str, agent_id: str
    ) -> dict[str, Any] | None:
        """커넥터 에이전트의 가장 최근 관측(observed) 모델과 시각을 반환한다."""
        row = self._conn.execute(
            "SELECT r.response_model, r.last_observed_at FROM runs r"
            " JOIN agent_sessions s ON s.id=r.session_id"
            " WHERE r.organization_id=? AND s.organization_id=? AND s.agent_id=?"
            " AND r.model_evidence='observed'"
            " AND r.response_model IS NOT NULL AND r.response_model<>''"
            " ORDER BY r.last_observed_at DESC, r.id DESC LIMIT 1",
            (organization_id, organization_id, agent_id),
        ).fetchone()
        return dict(row) if row is not None else None
