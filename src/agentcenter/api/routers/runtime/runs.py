"""Runs — POST/GET /api/v1/runtime/runs, 이벤트·취소·재개·faithfulness 채점.

runs 모듈은 judge(eval.judge)를 직접 임포트한다 — monkeypatch 경로는
agentcenter.api.routers.runtime.runs.faithfulness_score / rubric_score다.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from ....eval.judge import faithfulness_score, rubric_score
from ....llm.provider import OpenAICompatProvider
from ....runtime import injection as _injection
from ....runtime import router as _router
from ....runtime.conversation.setup import ensure_builtin_agents
from ....runtime.models import RunCreateIn
from ....runtime.tool_policy import may_start
from ...deps import principal_id, require_org
from ..observability._common import _event_view
from ._common import (
    _LIMIT_MAX,
    _audit,
    _begin_guard,
    _gather_eval_inputs,
    _json_body,
    _model_error,
    _parse_limit,
    _q,
    _runtime_service,
    _svc_error,
)
from .conversation_agents import DEFAULT_MODEL as DEFAULT_CONVERSATION_MODEL

_CHECKPOINT_TEXT_LIMIT = 4000


def register(app: FastAPI, ctx: Any) -> None:
    # ---- Runs ----

    @app.get("/api/v1/runtime/runs")
    def list_runtime_runs(request: Request) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        status = _q(request, "status") or ""
        session_id = _q(request, "session_id") or ""
        limit, err = _parse_limit(request, ctx, max_limit=_LIMIT_MAX)
        if err is not None:
            return err
        # store.list_runs는 관제 전체 run을 list로 돌려준다 — 런타임 run만 추려 limit까지 자른다.
        rows = store.list_runs(
            scope.org_id,
            status=status,
            session_id=session_id,
            limit=min(limit * 4, 500),
        )
        items = [
            r
            for r in rows
            if str(r.get("origin") or "") == "runtime"
            or str(r.get("client_name") or "").startswith("runtime:")
        ]
        # operator 외에는 본인이 만든 실행만 보인다(다른 런타임 조회 경로와 동일).
        if scope.role != "operator":
            me = principal_id(scope)
            items = [r for r in items if str(r.get("created_by") or "") == me]
        return {"items": items[:limit], "next_cursor": None}

    @app.get("/api/v1/runtime/sessions/{session_id}/events")
    def list_runtime_session_events(request: Request, session_id: str) -> Any:
        """런타임 세션에 속한 실행들의 이벤트(노드·도구 단계) — 화면의 실행 경로 표시용.

        runs.session_id는 관제 세션 id라 런타임 세션 id와 다르다. 세션의 메시지에 적힌
        run_id로 실행을 찾는다. 소유 검사는 다른 세션 조회와 같다(operator 외에는 본인 것)."""
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        limit, err = _parse_limit(request, ctx, max_limit=_LIMIT_MAX)
        if err is not None:
            return err
        try:
            svc = _runtime_service()
            session = svc.get_session(store, scope.org_id, session_id)
            if session is None or (
                scope.role != "operator"
                and str(session.get("created_by") or "") != principal_id(scope)
            ):
                return ctx.err(404, "not_found", "session not found", request)
            messages = svc.list_session_messages(store, scope.org_id, session_id, limit=1000)
        except Exception as e:
            return _svc_error(request, ctx, e, None)
        run_ids: list[str] = []
        for m in messages:
            rid = str(m.get("run_id") or "")
            if rid and rid not in run_ids:
                run_ids.append(rid)
        items: list[dict[str, Any]] = []
        for rid in run_ids:
            page = store.list_events(scope.org_id, run_id=rid, limit=limit)
            raw = page if isinstance(page, list) else page.get("items", [])
            items.extend(_event_view(e) for e in raw)
            if len(items) >= limit:
                break
        return {"items": items[:limit], "next_cursor": None}

    @app.post("/api/v1/runtime/runs", status_code=202)
    async def create_run(request: Request) -> Any:
        store = request.app.state.store
        settings = request.app.state.settings
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        body = await request.body()
        guard = _begin_guard(request, store, scope, body)
        if isinstance(guard, JSONResponse):
            return guard
        if guard.replay_response is not None:
            return guard.replay_response
        payload, err = await _json_body(request, ctx, guard)
        if err is not None:
            return err
        assert payload is not None
        try:
            model = RunCreateIn.model_validate(payload)
        except ValidationError as e:
            return _model_error(request, ctx, e, guard)
        try:
            svc = _runtime_service()
            # SV08-3 — agent_id="auto"면 호출자가 시작할 수 있는 후보 중에서 서버가 고른다.
            route_info: dict[str, str] | None = None
            if model.agent_id == _router.ROUTE_AUTO:

                def _agents() -> list[dict[str, Any]]:
                    listed = svc.list_agent_definitions(store, scope.org_id, limit=200)
                    return [dict(a) for a in listed]

                agents = _agents()
                cands = _router.candidates_for(agents, role=scope.role, scope_kind=scope.kind)
                missing = _router.BUILTIN_AGENT_NAMES - {str(a.get("name")) for a in agents}
                if missing and (scope.kind == "session" or scope.role == "operator"):
                    # 첫 사용·새 영역 추가 — 기본 제공 에이전트가 조직에 없으면 서버가 한 번
                    # 준비한다(꺼 둔 에이전트는 있는 것으로 보고 다시 만들지 않는다).
                    # operator는 ensure 엔드포인트를 직접 호출할 수 있으므로(로그인 없는 로컬 개발
                    # 모드의 loopback 포함) 같은 권한 안이다.
                    # 고정 정의의 멱등 생성이라 권한을 넓히지 않으며, 감사 기록을 남긴다.
                    # 같은 이름의 다른 설정이 있으면 덮어쓰지 않고 기존 후보로 진행한다(없으면 409).
                    try:
                        await asyncio.to_thread(
                            ensure_builtin_agents,
                            store,
                            scope.org_id,
                            str(getattr(settings, "llm_model", "") or "").strip()
                            or DEFAULT_CONVERSATION_MODEL,
                        )
                        _audit(
                            request, ctx, "conversation_agents_auto_ensured", scope,
                            {"missing": sorted(missing)},
                        )  # fmt: skip
                        cands = _router.candidates_for(
                            _agents(), role=scope.role, scope_kind=scope.kind
                        )
                    except ValueError:
                        pass
                decision = await asyncio.to_thread(
                    _router.choose_route, settings, model.task, cands
                )
                if decision is None:
                    return guard.error(
                        request, ctx, 409, "no_routable_agent",
                        "no available conversation agent for this account",
                    )  # fmt: skip
                model = model.model_copy(update={"agent_id": decision.candidate.agent_id})
                route_info = {"route": decision.candidate.route.key, "method": decision.method}
            # agent 존재·조직 스코프 확인.
            agent = svc.get_agent_definition(store, scope.org_id, model.agent_id)
            if agent is None:
                return guard.error(request, ctx, 404, "not_found", "agent definition not found")
            # 도구별 최소 역할 정책(SV08-2)으로 시작 가능 여부를 판단한다. viewer는 기본 제공
            # 개인 에이전트만, 사용자 신원이 필요한 에이전트는 로그인 세션에서만 시작한다.
            # 도구의 실제 소유자 검사도 실행 시점에 다시 수행한다.
            if not may_start(agent, role=scope.role, scope_kind=scope.kind):
                if scope.role == "operator":
                    return guard.error(
                        request, ctx, 403, "forbidden", "personal agent requires user session"
                    )
                return guard.error(request, ctx, 403, "forbidden", "agent requires operator")
            # session_id가 오면 같은 조직의 runtime session이어야 한다.
            session_id = (model.session_id or "").strip() or None
            if session_id is not None:
                session = svc.get_session(store, scope.org_id, session_id)
                if session is None:
                    return guard.error(request, ctx, 404, "not_found", "session not found")
                if scope.role != "operator" and str(
                    session.get("created_by") or ""
                ) != principal_id(scope):
                    return guard.error(request, ctx, 404, "not_found", "session not found")
            run = svc.start_run(
                store,
                settings,
                org_id=scope.org_id,
                agent_id=model.agent_id,
                task=model.task,
                session_id=session_id,
                actor=principal_id(scope),
            )
        except Exception as e:
            return _svc_error(request, ctx, e, guard)
        run_d = dict(run) if isinstance(run, dict) else {}
        resp = {
            "run_id": run_d.get("run_id") or run_d.get("id") or "",
            "session_id": run_d.get("session_id") or session_id or "",
            "status": run_d.get("status") or "queued",
        }
        if route_info is not None:
            resp["route"] = route_info
        # SV08-4 / D32 — 질문에 인젝션 패턴이 있으면 막지 않고 표시만 한다.
        # 응답·감사에는 패턴 이름만 담고 질문 원문은 남기지 않는다.
        patterns = _injection.scan(model.task)
        injection_flag = _injection.flag(_injection.SOURCE_USER_INPUT, patterns)
        if injection_flag is not None:
            resp["injection"] = injection_flag
        _audit(
            request,
            ctx,
            "runtime_run_started",
            scope,
            {
                "run_id": resp["run_id"],
                "agent_id": model.agent_id,
                "session_id": resp["session_id"],
                **(route_info or {}),
            },
        )
        if injection_flag is not None:
            _audit(
                request,
                ctx,
                _injection.AUDIT_ACTION,
                scope,
                _injection.audit_details(
                    _injection.SOURCE_USER_INPUT,
                    patterns,
                    run_id=resp["run_id"],
                    session_id=resp["session_id"],
                    agent_id=model.agent_id,
                ),
            )
        guard.store_response(status=202, payload=resp, resource_id=resp["run_id"])
        return JSONResponse(status_code=202, content=resp)

    @app.get("/api/v1/runtime/runs/{run_id}")
    def get_run(request: Request, run_id: str) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        try:
            svc = _runtime_service()
            run = svc.get_run(store, scope.org_id, run_id)
        except Exception as e:
            return _svc_error(request, ctx, e, None)
        if run is None or (
            scope.role != "operator" and str(run.get("created_by") or "") != principal_id(scope)
        ):
            return ctx.err(404, "not_found", "run not found", request)
        return dict(run)

    @app.get("/api/v1/runtime/runs/{run_id}/checkpoints")
    def list_run_checkpoints(request: Request, run_id: str) -> Any:
        """어시스턴트 실행의 기록용 체크포인트 — 단계별 초안·검증 판정(오래된 순).

        AGENTCENTER_ASSISTANT_CHECKPOINT가 켜진 동안 실행한 것만 있다. 이벤트와 같은 범위:
        같은 조직, operator 또는 실행을 만든 본인. 대화 원문·도구 결과 전체는 내보내지 않는다."""
        from ....runtime.assistant_graph import checkpoint_thread
        from ....runtime.checkpoint import StoreCheckpointSaver

        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        run = store.get_run(run_id)
        if (
            run is None
            or str(run.get("organization_id") or "") != scope.org_id
            or (
                scope.role != "operator" and str(run.get("created_by") or "") != principal_id(scope)
            )
        ):
            return ctx.err(404, "not_found", "run not found", request)
        saver = StoreCheckpointSaver(store)
        items = []
        for tup in saver.list({"configurable": {"thread_id": checkpoint_thread(run_id)}}):
            values = (tup.checkpoint or {}).get("channel_values") or {}
            final = values.get("final") if isinstance(values.get("final"), dict) else None
            items.append(
                {
                    "checkpoint_id": tup.checkpoint.get("id"),
                    "step": (tup.metadata or {}).get("step"),
                    "source": (tup.metadata or {}).get("source"),
                    "status": values.get("status"),
                    "steps": values.get("steps"),
                    "corrections": values.get("corrections"),
                    "answer": str(values.get("answer") or "")[:_CHECKPOINT_TEXT_LIMIT],
                    "final_answer": str((final or {}).get("answer") or "")[
                        :_CHECKPOINT_TEXT_LIMIT
                    ],
                    "final_claims": (final or {}).get("claims") or [],
                    "last_category": values.get("last_category"),
                    "last_problem": str(values.get("last_problem") or "")[:_CHECKPOINT_TEXT_LIMIT],
                    "error": values.get("error"),
                }
            )
        items.reverse()  # saver는 최신순 — 단계 순서로 돌려준다
        return {"run_id": run_id, "items": items}

    @app.get("/api/v1/runtime/runs/{run_id}/events")
    def list_run_events(request: Request, run_id: str) -> Any:
        """run의 step events — 기존 observability events 테이블과 동일
        스키마·커서(receive_cursor DESC keyset)."""
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="viewer")
        if denied is not None:
            return denied
        assert scope is not None
        # runs 행은 org 스코프로 확인 — 다른 조직 run_id는 404.
        run = store.get_run(run_id)
        if (
            run is None
            or str(run.get("organization_id") or "") != scope.org_id
            or (
                scope.role != "operator" and str(run.get("created_by") or "") != principal_id(scope)
            )
        ):
            return ctx.err(404, "not_found", "run not found", request)
        limit, err = _parse_limit(request, ctx, max_limit=_LIMIT_MAX)
        if err is not None:
            return err
        raw_cursor = _q(request, "cursor", 64)
        before_cursor: int | None = None
        if raw_cursor:
            try:
                before_cursor = int(raw_cursor)
                if before_cursor < 0:
                    raise ValueError
            except ValueError:
                return ctx.err(
                    422,
                    "invalid_cursor",
                    "cursor must be a receive_cursor integer",
                    request,
                )
        rows = store.list_events(
            scope.org_id,
            resolved_run_id=run_id,
            before_cursor=before_cursor,
            limit=limit + 1,
        )
        page = rows[:limit]
        nc = None
        if len(rows) > limit and page:
            nc = str(page[-1].get("receive_cursor") or "")
        return {"items": [_event_view(r) for r in page], "next_cursor": nc}

    @app.post("/api/v1/runtime/runs/{run_id}/cancel")
    async def cancel_run(request: Request, run_id: str) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="operator")
        if denied is not None:
            return denied
        assert scope is not None
        body = await request.body()
        guard = _begin_guard(request, store, scope, body)
        if isinstance(guard, JSONResponse):
            return guard
        if guard.replay_response is not None:
            return guard.replay_response
        try:
            svc = _runtime_service()
            row = svc.cancel_run(store, scope.org_id, run_id, actor=principal_id(scope))
        except Exception as e:
            return _svc_error(request, ctx, e, guard)
        if row is None:
            return guard.error(request, ctx, 404, "not_found", "run not found")
        resp = dict(row)
        _audit(
            request,
            ctx,
            "runtime_run_cancelled",
            scope,
            {"run_id": run_id, "status": resp.get("status")},
        )
        guard.store_response(status=200, payload=resp, resource_id=run_id)
        return resp

    @app.post("/api/v1/runtime/runs/{run_id}/resume")
    async def resume_run(request: Request, run_id: str) -> Any:
        store = request.app.state.store
        scope, denied = require_org(request, ctx, store, min_role="operator")
        if denied is not None:
            return denied
        assert scope is not None
        body = await request.body()
        guard = _begin_guard(request, store, scope, body)
        if isinstance(guard, JSONResponse):
            return guard
        if guard.replay_response is not None:
            return guard.replay_response
        try:
            svc = _runtime_service()
            row = svc.resume_run(store, scope.org_id, run_id, actor=principal_id(scope))
        except Exception as e:
            return _svc_error(request, ctx, e, guard)
        if row is None:
            return guard.error(request, ctx, 404, "not_found", "run not found")
        resp = dict(row)
        _audit(
            request,
            ctx,
            "runtime_run_resumed",
            scope,
            {"run_id": run_id, "status": resp.get("status")},
        )
        guard.store_response(status=200, payload=resp, resource_id=run_id)
        return resp

    # ---- Faithfulness eval ----

    @app.post("/api/v1/runtime/runs/{run_id}/evaluate")
    async def evaluate_run(request: Request, run_id: str) -> Any:
        """run의 최종 답변 + retrieval context로 faithfulness 채점.

        context는 run 이벤트 payload의 retrieval 필드와 세션의 tool
        메시지에서 best-effort로 수집한다 — 런타임이 아직 context를
        기록하지 않으면 빈 문자열로 judge를 호출한다(신뢰도 낮음을
        reason이 아니라 score=None 경로로 정직하게 보고)."""
        store = request.app.state.store
        settings = request.app.state.settings
        scope, denied = require_org(request, ctx, store, min_role="operator")
        if denied is not None:
            return denied
        assert scope is not None
        body = await request.body()
        guard = _begin_guard(request, store, scope, body)
        if isinstance(guard, JSONResponse):
            return guard
        if guard.replay_response is not None:
            return guard.replay_response

        run = store.get_run(run_id)
        if run is None or str(run.get("organization_id") or "") != scope.org_id:
            return guard.error(request, ctx, 404, "not_found", "run not found")

        answer, context, task = _gather_eval_inputs(store, scope.org_id, run_id, run)
        if not answer:
            return guard.error(
                request,
                ctx,
                422,
                "validation_failed",
                "run has no final answer to evaluate",
            )

        judge_model = str(
            getattr(settings, "llm_judge_model", "") or getattr(settings, "llm_model", "") or ""
        )
        if not judge_model:
            return guard.error(
                request,
                ctx,
                503,
                "llm_not_configured",
                "no judge model configured (llm_judge_model/llm_model)",
            )
        try:
            provider = OpenAICompatProvider(settings, model=judge_model)
            result = await asyncio.to_thread(
                faithfulness_score, provider, context=context, claims=[answer]
            )
        except Exception as e:
            return guard.error(
                request, ctx, 502, "judge_failed", f"faithfulness judge failed: {type(e).__name__}"
            )
        if result.get("error") or result.get("score") is None:
            return guard.error(
                request,
                ctx,
                502,
                "judge_failed",
                str(result.get("error") or "faithfulness judge returned no score"),
            )
        verdict = result.get("verdict") or {}
        try:
            rubric = await asyncio.to_thread(
                rubric_score, provider, task=task, answer=answer, context=context
            )
        except Exception as e:
            rubric = {"error": type(e).__name__}
        resp = {
            "run_id": run_id,
            "score": result.get("score"),
            "supported_lines": verdict.get("supported_lines") or [],
            "unsupported_lines": verdict.get("unsupported_lines") or [],
            "reason": verdict.get("reason") or "",
            "rubric": rubric,
        }
        _audit(
            request,
            ctx,
            "runtime_run_evaluated",
            scope,
            {
                "run_id": run_id,
                "score": resp["score"],
                "rubric_score": rubric.get("weighted_score"),
                "rubric_passed": rubric.get("passed"),
            },
        )
        guard.store_response(status=200, payload=resp, resource_id=run_id)
        return resp
