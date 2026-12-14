"""에이전트 조회 서비스 — agents 목록/상세 응답 조립 (spec 005 US3, T029).

정규화 필드: 서비스(client_name)·실제 제공자(provider_family)·요청/응답
모델(model_label/requested·response는 run 측)·실행 형태(surface)·장치
(machine_id)를 분리해 반환한다. evidence 등급(observed/configured/manual/
inferred/unknown)과 confirmed_by/last_confirmed_at(수동 확인 provenance),
connection_state(연결 — services/connection.py 계산값)를 함께 노출한다.

응답 모델(response_model)은 커넥터 실측 또는 수동 확인 없이는 null이다 —
model_label(별칭/표기)과 절대 혼동하지 않는다(UT-028).
"""

from __future__ import annotations

from typing import Any


def agent_response(agent: dict[str, Any], connection_state: str) -> dict[str, Any]:
    """agents 행 + 계산된 연결 상태 → API 응답 dict.

    connection_state는 호출부(라우터)가 services/connection.py로 계산해
    주입한다 — 저장 컬럼을 그대로 믿지 않는다(읽기 경로의 단일 진실은
    connectors.last_seen_at)."""
    return {
        "id": agent.get("id"),
        "organization_id": agent.get("organization_id"),
        "machine_id": agent.get("machine_id"),
        "client_id": agent.get("client_id"),
        "client_name": agent.get("client_name"),
        "provider_family": agent.get("provider_family"),
        "surface": agent.get("surface"),
        "display_name": agent.get("display_name"),
        "registration_mode": agent.get("registration_mode"),
        "model_label": agent.get("model_label"),
        "reported_work_status": agent.get("reported_work_status"),
        "evidence": agent.get("evidence"),
        "confirmed_by": agent.get("confirmed_by"),
        "last_confirmed_at": agent.get("last_confirmed_at"),
        "response_model": agent.get("response_model"),
        "connection_state": connection_state,
        "last_seen_at": agent.get("last_seen_at"),
        "version": agent.get("version"),
        "created_at": agent.get("created_at"),
        "updated_at": agent.get("updated_at"),
    }
