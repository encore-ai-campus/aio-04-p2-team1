"""observability 라우터 — 관제·이력 조회 + 수동 등록 (spec 005 US3/US4/US5).

- GET  /api/v1/agents — viewer+, machine/client/provider/registration_mode/
  connection_state 필터, (created_at,id) ASC 커서 페이지.
  connection_state는 저장값이 아니라 connectors.last_seen_at으로 매 요청
  재계산한다(읽기 경로의 단일 진실 — 30/90/300초 경계는 서버 수신 시각).
- GET  /api/v1/runs — viewer+, session/project/machine/status/model/시간 필터,
  (last_observed_at,id) DESC 커서 페이지.
- GET  /api/v1/runs/{run_id} — run + session + agent + usage + 이벤트 이력.
  다른 조직 리소스는 404(존재 비공개).
- GET  /api/v1/sessions — viewer+, agent/project/client_name/status
  (active|ended — ended_at 파생) 필터, (updated_at,id) DESC 커서 페이지.
  agents 조인 + run_count 포함.
- GET  /api/v1/events — viewer+, run/machine/type/session 필터,
  receive_cursor DESC 커서 페이지.
- GET  /api/v1/events/stream — 권한 필터된 SSE. Last-Event-ID(또는 ?cursor=)
  이후 receive_cursor ASC로 스트리밍. 보존 기간 밖 커서는 410 cursor_expired.
- POST /api/v1/manual-agents — operator+, 수동 등록(201).
- PATCH /api/v1/manual-agents/{agent_id} — operator+, expected_version CAS.

모든 조회는 require_org로 조직 스코프를 강제하고, 대상 리소스의
organization_id가 다르면 404를 반환한다(교차 조직 존재 비공개).

구현은 리소스별 모듈로 분리되어 있고 이 패키지의 register()가
각 모듈의 register()를 순서대로 호출해 URL 계약을 그대로 유지한다.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI

from . import agents as _agents
from . import events as _events
from . import manual_agents as _manual_agents
from . import runs as _runs
from . import sessions as _sessions
from . import usage as _usage


def register(app: FastAPI, ctx: Any) -> None:
    _agents.register(app, ctx)
    _runs.register(app, ctx)
    _sessions.register(app, ctx)
    _events.register(app, ctx)
    _usage.register(app, ctx)
    _manual_agents.register(app, ctx)

# 분할 전 모듈 표면 호환 — 비공개 헬퍼까지 동일하게 re-export
from ._common import (  # noqa: F401,E402
    _FIELD_MAX,
    _agent_view,
    _event_view,
    _field_err,
    _machine_connector,
    _run_view,
    _session_view,
    _str_field,
)
