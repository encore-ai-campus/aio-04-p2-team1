# mypy: disable-error-code="attr-defined"
"""RuntimeAgentsStoreMixin — agent_definitions CRUD + 관제 agents 미러 보조.

runtime_domain 패키지 분할의 일부 — RuntimeDomainStoreMixin의
agent_definitions 섹션."""

from __future__ import annotations

from typing import Any

from ._common import _clamp_limit, _iso, _j, _new_id, _now


class RuntimeAgentsStoreMixin:
    # ---- agent_definitions ----

    _AGENT_DEFINITION_FIELDS = {
        "name",
        "description",
        "system_prompt",
        "model",
        "tools",
        "step_budget",
        "memory_policy",
        "graph",
        "enabled",
    }

    def create_agent_definition(
        self,
        organization_id: str,
        *,
        name: str,
        system_prompt: str,
        model: str,
        description: str = "",
        tools: Any = None,
        step_budget: int = 10,
        memory_policy: str = "session",
        graph: Any = "",
        enabled: bool = True,
    ) -> dict[str, Any]:
        aid = _new_id()
        now = _iso(_now())
        with self.tx() as c:
            c.execute(
                "INSERT INTO agent_definitions(id,organization_id,name,"
                "description,system_prompt,model,tools,step_budget,"
                "memory_policy,graph,enabled,version,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    aid,
                    organization_id,
                    name,
                    description,
                    system_prompt,
                    model,
                    _j(tools, "[]") if tools is not None else "[]",
                    int(step_budget),
                    memory_policy,
                    _j(graph, ""),
                    1 if enabled else 0,
                    1,
                    now,
                    now,
                ),
            )
        row = self.get_agent_definition(aid)
        assert row is not None
        return row

    def get_agent_definition(self, definition_id: str) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM agent_definitions WHERE id=?", (definition_id,)
        ).fetchone()
        return dict(r) if r else None

    def list_agent_definitions(
        self,
        organization_id: str,
        *,
        enabled_only: bool = False,
        limit: int = 50,
        cursor: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """정의 목록 — created_at,id ASC keyset 페이지."""
        n = _clamp_limit(limit, default=50, maximum=1000)
        sql = "SELECT * FROM agent_definitions WHERE organization_id=?"
        params: list[Any] = [organization_id]
        if enabled_only:
            sql += " AND enabled=1"
        if cursor is not None:
            ts, did = cursor
            sql += " AND (created_at > ? OR (created_at = ? AND id > ?))"
            params += [ts, ts, did]
        sql += " ORDER BY created_at ASC, id ASC LIMIT ?"
        params.append(n + 1)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows[:n]]

    def update_agent_definition(
        self,
        definition_id: str,
        *,
        fields: dict[str, Any],
    ) -> dict[str, Any] | None:
        """정의 갱신 — version=version+1·updated_at=서버 시각.

        정의 변경은 run이 참조하는 스냅샷 버전을 바꾸므로 enabled 토글을
        포함한 모든 변경이 version을 올린다. fields는 화이트리스트 컬럼만
        받는다. JSON 컬럼(tools/graph)은 list/dict/str 모두 허용."""
        sets = ["version=version+1", "updated_at=?"]
        params: list[Any] = [_iso(_now())]
        for col, val in fields.items():
            if col not in self._AGENT_DEFINITION_FIELDS:
                raise ValueError(f"agent_definition field not updatable: {col}")
            if col in ("tools", "graph"):
                val = _j(val, "[]" if col == "tools" else "")
            elif col == "enabled":
                val = 1 if val else 0
            sets.append(f"{col}=?")
            params.append(val)
        params += [definition_id]
        with self.tx() as c:
            cur = c.execute(
                f"UPDATE agent_definitions SET {', '.join(sets)} WHERE id=?",  # noqa: S608 — sets는 고정 컬럼명만 포함, 값은 전부 바인딩
                params,
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                return None
        return self.get_agent_definition(definition_id)

    def set_agent_definition_enabled(
        self, definition_id: str, enabled: bool
    ) -> dict[str, Any] | None:
        """활성화 토글 — update_agent_definition과 동일하게 version +1."""
        return self.update_agent_definition(definition_id, fields={"enabled": enabled})

    def _ensure_runtime_agent_row(
        self, c: Any, organization_id: str, definition: dict[str, Any]
    ) -> dict[str, Any]:
        """agent_definitions 행에 대응하는 관제 agents 행을 찾거나 만든다.

        client_name='runtime:{definition_id}'로 결정적 dedupe — 같은 정의의
        run은 같은 agents 행을 공유한다. registration_mode='manual'은
        connector dedupe 부분 UNIQUE 인덱스 대상이 아니므로 machine_id
        공백에서도 충돌하지 않는다(모듈 docstring 참조)."""
        client_name = f"runtime:{definition['id']}"
        row = c.execute(
            "SELECT * FROM agents WHERE organization_id=?"
            " AND registration_mode='manual' AND client_name=?"
            " ORDER BY created_at ASC, id ASC LIMIT 1",
            (organization_id, client_name),
        ).fetchone()
        if row is not None:
            return dict(row)
        # create_agent는 자체 tx를 열지만 호출부 tx 안에서는 savepoint로
        # 중첩돼 원자성을 유지한다.
        return self.create_agent(
            organization_id,
            client_name=client_name,
            display_name=str(definition.get("name") or client_name),
            provider_family="runtime",
            surface="runtime",
            registration_mode="manual",
            model_label=str(definition.get("model") or "") or None,
        )
