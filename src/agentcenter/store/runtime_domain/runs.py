# mypy: disable-error-code="attr-defined"
"""RuntimeRunsStoreMixin — runs 연동 (spec 012, origin='runtime').

runtime_domain 패키지 분할의 일부 — RuntimeDomainStoreMixin의 runs 연동
섹션. 관제 runs는 agent_sessions⋈agents JOIN으로만 목록에 노출되므로
런타임 세션마다 미러 행을 지연 생성한다(모듈 docstring 참조)."""

from __future__ import annotations

from typing import Any

from ._common import _iso, _new_id, _now


class RuntimeRunsStoreMixin:
    # ---- runs 연동 (spec 012 — 관제 runs에 origin='runtime'으로 투영) ----

    def _ensure_runtime_agent_session(
        self,
        c: Any,
        organization_id: str,
        agent_row: dict[str, Any],
        runtime_session_id: str,
    ) -> dict[str, Any]:
        """runtime_session에 대응하는 관제 agent_sessions 미러 행."""
        ext = f"runtime:{runtime_session_id}"
        row = c.execute(
            "SELECT * FROM agent_sessions WHERE agent_id=? AND external_session_id=?",
            (agent_row["id"], ext),
        ).fetchone()
        if row is not None:
            return dict(row)
        return self.create_agent_session(
            organization_id,
            agent_id=str(agent_row["id"]),
            external_session_id=ext,
            started_at=_iso(_now()),
        )

    def create_runtime_run(
        self,
        organization_id: str,
        *,
        runtime_session_id: str,
        external_run_id: str = "",
        requested_model: str | None = None,
        created_by: str = "",
        agent_id: str = "",
    ) -> dict[str, Any]:
        """런타임 run 생성 — runs 행(origin='runtime', status='queued').

        관제 runs는 agent_sessions⋈agents JOIN으로만 목록에 노출되므로
        런타임 세션마다 agents(정의당 1행)·agent_sessions(세션당 1행)
        미러를 지연 생성한다 — 모두 find-or-create라 재시도해도 중복
        행이 생기지 않는다. 반환 행은 runs 행 그대로; 런타임 세션과의
        대응은 agent_sessions.external_session_id='runtime:{id}'로 추적한다.
        """
        sess = self.get_runtime_session(runtime_session_id)
        if sess is None or sess["organization_id"] != organization_id:
            raise ValueError("runtime session not found in organization")
        definition = self.get_agent_definition(str(sess["agent_id"]))
        if definition is None or definition["organization_id"] != organization_id:
            raise ValueError("agent definition not found in organization")
        # 관측 미러(agents·agent_sessions)는 세션을 시작한 에이전트 기준으로 유지하고,
        # 실제로 실행할 에이전트와 모델은 run의 agent_id를 따른다(SV08 라우팅).
        run_def = definition
        if agent_id and agent_id != str(sess["agent_id"]):
            run_def = self.get_agent_definition(agent_id)
            if run_def is None or run_def["organization_id"] != organization_id:
                raise ValueError("agent definition not found in organization")
        with self.tx(immediate=True) as c:
            agent_row = self._ensure_runtime_agent_row(c, organization_id, definition)
            obs_session = self._ensure_runtime_agent_session(
                c, organization_id, agent_row, runtime_session_id
            )
            run = self.create_run(
                organization_id,
                session_id=str(obs_session["id"]),
                external_run_id=external_run_id or _new_id(),
                requested_model=(
                    requested_model
                    if requested_model is not None
                    else str(run_def.get("model") or "") or None
                ),
                status="queued",
                last_observed_at=_iso(_now()) or "",
            )
            # create_run은 origin 컬럼을 모르므로(공용 INSERT) 여기서
            # 마킹한다 — spec 012 runs.origin='runtime'.
            c.execute(
                "UPDATE runs SET origin='runtime', created_by=?, runtime_agent_id=? WHERE id=?",
                (created_by, str(run_def["id"]), run["id"]),
            )
        row = self.get_run(str(run["id"]))
        assert row is not None
        return row
