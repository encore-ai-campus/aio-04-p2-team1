"""runtime 라우터 — spec 012 Agent Runtime Module API surface.

contracts/runtime-api.md 기준:

- Agent definitions: POST/GET /api/v1/runtime/agents,
  GET/PATCH/DELETE /api/v1/runtime/agents/{id} — PATCH는 version 증가,
  DELETE는 soft delete(enabled=false).
- Tools: POST/GET /api/v1/runtime/tools, PATCH /api/v1/runtime/tools/{id}.
  side_effect=write이면 requires_approval을 강제 true로 올린다.
- Sessions & runs: POST/GET /api/v1/runtime/sessions,
  GET /api/v1/runtime/sessions/{id}/messages,
  POST /api/v1/runtime/runs(202 + Idempotency-Key),
  GET /api/v1/runtime/runs/{id}, GET /api/v1/runtime/runs/{id}/events,
  GET /api/v1/runtime/runs/{id}/stream(진행 안내 SSE, SV06-S1-a),
  GET /api/v1/runtime/conversation-agents, POST .../conversation-agents/ensure(SV07-U1),
  POST /api/v1/runtime/runs/{id}/cancel, POST /api/v1/runtime/runs/{id}/resume.
- Corpus: POST/GET /api/v1/runtime/corpus/documents,
  DELETE /api/v1/runtime/corpus/documents/{id}.
- Faithfulness eval: POST /api/v1/runtime/runs/{id}/evaluate — run의 최종
  답변을 claims=[answer]로, run 이벤트 payload의 retrieval context를
  context로 eval/judge.fauthfulness_score에 전달한다.

권한: GET은 viewer+, 변경은 operator+ (require_org min_role).
모든 조직 데이터는 scope.org_id로 스코프 — 본문의 org_id는 신뢰하지 않는다
(constitution II). 변경 POST/PATCH/DELETE는 Idempotency-Key 필수.

런타임 서비스 경계: 데이터 접근은 전부 agentcenter.runtime.service에
위임한다(엔진·스토어 구현은 spec 012 병렬 작업). 이 모듈은 service를
핸들러 안에서 지연 임포트한다 — 패키지가 아직 없는 통합 중간 상태에서도
앱 기동·비런타임 경로가 깨지지 않게 하기 위함.

가정하는 service API(통합 시 service 구현이 이 시그니처에 맞춘다 —
모두 store를 첫 인자로 받고 조직 스코프는 organization_id/org_id 키워드):

- create_agent_definition(store, *, organization_id, actor, **fields) -> dict
- list_agent_definitions(store, organization_id, *, enabled=None,
  limit, cursor) -> list[dict]
- get_agent_definition(store, organization_id, agent_id) -> dict | None
- update_agent_definition(store, organization_id, agent_id, *, actor,
  **fields) -> dict | None          (version 증가·충돌 시 예외)
- delete_agent_definition(store, organization_id, agent_id, *, actor)
  -> dict | None                    (soft delete)
- create_tool / list_tools / get_tool / update_tool — 동일 패턴.
- create_session(store, *, organization_id, agent_id, title, actor) -> dict
- list_sessions(store, organization_id, *, agent_id=None, limit, cursor)
- get_session(store, organization_id, session_id) -> dict | None
- list_session_messages(store, organization_id, session_id, *,
  limit, cursor) -> list[dict]
- start_run(store, settings, *, org_id, agent_id, task, session_id=None,
  actor) -> dict                    (run_id/session_id/status 포함)
- get_run(store, organization_id, run_id) -> dict | None
- cancel_run / resume_run(store, organization_id, run_id, *, actor)
  -> dict                            (상태 충돌 시 예외)
- create_corpus_document(store, *, organization_id, actor, title,
  source_ref, content) -> dict      (id/chunk_count 포함)
- list_corpus_documents(store, organization_id, *, limit, cursor)
- delete_corpus_document(store, organization_id, document_id, *, actor)
  -> bool

service 예외 규약: 상태 충돌·미존재는 status(HTTP int)·code(str) 속성을
가진 예외로 던진다(예: RuntimeConflict(status=409, code="conflict")).
속성이 없으면 예외 클래스명 휴리스틱으로 매핑하고, 판별 불가면 재발생시켜
500 internal_error로 둔다(임의 상태를 지어내지 않는다).

구현은 리소스별 모듈로 분리되어 있고 이 패키지의 register()가 각 모듈의
register()를 순서대로 호출해 URL 계약을 그대로 유지한다.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI

from . import agents as _agents
from . import conversation_agents as _conversation_agents
from . import corpus as _corpus
from . import feedback as _feedback
from . import runs as _runs
from . import sessions as _sessions
from . import skill_cards as _skill_cards
from . import stream as _stream
from . import tools as _tools


def register(app: FastAPI, ctx: Any) -> None:
    _agents.register(app, ctx)
    _tools.register(app, ctx)
    _sessions.register(app, ctx)
    _runs.register(app, ctx)
    _stream.register(app, ctx)
    _skill_cards.register(app, ctx)
    _conversation_agents.register(app, ctx)
    _corpus.register(app, ctx)
    _feedback.register(app, ctx)


# 분할 전 모듈 표면 호환 — 비공개 헬퍼까지 동일하게 re-export
from ._common import (  # noqa: F401,E402
    _ANSWER_KEYS,
    _ANSWER_TYPES,
    _CONTEXT_KEYS,
    _audit,
    _begin_guard,
    _gather_eval_inputs,
    _json_body,
    _list_params,
    _model_error,
    _page_cursor,
    _payload_text,
    _runtime_service,
    _svc_error,
)
