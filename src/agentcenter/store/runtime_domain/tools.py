# mypy: disable-error-code="attr-defined"
"""RuntimeToolsStoreMixin — runtime_tools CRUD.

runtime_domain 패키지 분할의 일부 — RuntimeDomainStoreMixin의
runtime_tools 섹션."""

from __future__ import annotations

from typing import Any

from ._common import _clamp_limit, _iso, _j, _new_id, _now


class RuntimeToolsStoreMixin:
    # ---- runtime_tools ----

    _RUNTIME_TOOL_FIELDS = {
        "name",
        "description",
        "input_schema",
        "executor",
        "executor_config",
        "permission_scope",
        "requires_approval",
        "side_effect",
        "enabled",
    }

    def create_runtime_tool(
        self,
        organization_id: str,
        *,
        name: str,
        description: str,
        input_schema: Any,
        executor: str,
        executor_config: Any = None,
        permission_scope: str,
        requires_approval: bool = False,
        side_effect: str = "read",
        enabled: bool = True,
    ) -> dict[str, Any]:
        """도구 등록 — (organization_id,name) UNIQUE 위반 시 IntegrityError."""
        tid = _new_id()
        now = _iso(_now())
        with self.tx() as c:
            c.execute(
                "INSERT INTO runtime_tools(id,organization_id,name,description,"
                "input_schema,executor,executor_config,permission_scope,"
                "requires_approval,side_effect,enabled,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    tid,
                    organization_id,
                    name,
                    description,
                    _j(input_schema, "{}"),
                    executor,
                    _j(executor_config, "{}") if executor_config is not None else "{}",
                    permission_scope,
                    1 if requires_approval else 0,
                    side_effect,
                    1 if enabled else 0,
                    now,
                    now,
                ),
            )
        row = self.get_runtime_tool(tid)
        assert row is not None
        return row

    def get_runtime_tool(self, tool_id: str) -> dict[str, Any] | None:
        r = self._conn.execute("SELECT * FROM runtime_tools WHERE id=?", (tool_id,)).fetchone()
        return dict(r) if r else None

    def list_runtime_tools(
        self,
        organization_id: str,
        *,
        enabled_only: bool = False,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        n = _clamp_limit(limit, default=200, maximum=1000)
        sql = "SELECT * FROM runtime_tools WHERE organization_id=?"
        params: list[Any] = [organization_id]
        if enabled_only:
            sql += " AND enabled=1"
        sql += " ORDER BY name ASC, id ASC LIMIT ?"
        params.append(n)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def update_runtime_tool(
        self,
        tool_id: str,
        *,
        fields: dict[str, Any],
    ) -> dict[str, Any] | None:
        """도구 갱신 — 화이트리스트 컬럼만, updated_at=서버 시각."""
        sets = ["updated_at=?"]
        params: list[Any] = [_iso(_now())]
        for col, val in fields.items():
            if col not in self._RUNTIME_TOOL_FIELDS:
                raise ValueError(f"runtime_tool field not updatable: {col}")
            if col in ("input_schema", "executor_config"):
                val = _j(val, "{}")
            elif col in ("requires_approval", "enabled"):
                val = 1 if val else 0
            sets.append(f"{col}=?")
            params.append(val)
        params.append(tool_id)
        with self.tx() as c:
            cur = c.execute(
                f"UPDATE runtime_tools SET {', '.join(sets)} WHERE id=?",  # noqa: S608 — sets는 고정 컬럼명만 포함, 값은 전부 바인딩
                params,
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                return None
        return self.get_runtime_tool(tool_id)

    def delete_runtime_tool(self, tool_id: str) -> bool:
        with self.tx() as c:
            cur = c.execute("DELETE FROM runtime_tools WHERE id=?", (tool_id,))
        return int(getattr(cur, "rowcount", 0) or 0) > 0
