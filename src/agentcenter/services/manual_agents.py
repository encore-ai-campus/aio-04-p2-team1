"""수동 에이전트 등록 서비스 — POST/PATCH /manual-agents (spec 005 US4).

규칙 (FR-OBS-014~016, 06_API §4):
- 서버가 registration_mode=manual, evidence=manual, confirmed_by(인증 사용자),
  last_confirmed_at(서버 시각), response_model=null을 강제한다 — 클라이언트가
  observed·configured 등 다른 provenance를 요청해도 거부하거나 무시하지 않고
  필드 자체를 받지 않는다.
- machine_id는 조직 내 실제 머신이어야 한다(유효 machine_id 요구).
- PATCH는 expected_version CAS — 불일치·미존재는 409/404. 성공 시
  confirmed_by·last_confirmed_at을 서버 시각으로 재확인한다.
- 수동 등록·수정은 Run·이벤트를 자동 생성하지 않는다.
- 같은 머신·클라이언트에 connector 실측 agent가 있어도 병합하지 않는다 —
  manual 행은 별도 행으로 공존한다.
"""

from __future__ import annotations

from typing import Any

from ..store.util import _iso, _now

# PATCH로 허용되는 agent 필드 — registration_mode/evidence/response_model/
# confirmed_*는 서버 소유라 클라이언트가 바꿀 수 없다.
PATCHABLE_AGENT_FIELDS = {
    "display_name",
    "model_label",
    "reported_work_status",
    "surface",
    "provider_family",
    "client_name",
}


class ManualAgentError(Exception):
    """수동 등록 도메인 오류 — code는 라우터가 HTTP로 매핑한다."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def create_manual_agent(
    store: Any,
    *,
    organization_id: str,
    user_id: str,
    machine_id: str,
    client_name: str,
    client_version: str = "",
    provider_family: str = "",
    surface: str = "",
    model_label: str | None = None,
    reported_work_status: str | None = None,
) -> dict[str, Any]:
    """manual agent + client_installation 생성. 호출부가 machine scope를
    이미 검증했다고 가정한다(라우터에서 org_resource 확인)."""
    now = _iso(_now())
    agent = store.create_agent(
        organization_id,
        machine_id=machine_id,
        client_name=client_name,
        provider_family=provider_family,
        surface=surface,
        display_name=client_name,
        registration_mode="manual",
        model_label=model_label,
        reported_work_status=reported_work_status or "unknown",
        evidence="manual",
        confirmed_by=user_id,
        last_confirmed_at=now,
        response_model=None,
    )
    # client_installations — 같은 (org,machine,client_name)이 있으면 재사용.
    installation = store.find_client_installation(
        organization_id, machine_id, client_name
    )
    if installation is None:
        installation = store.create_client_installation(
            organization_id,
            machine_id=machine_id,
            client_name=client_name,
            client_version=client_version,
            provider_family=provider_family,
            surface=surface,
        )
    agent["client_installation_id"] = installation.get("id")
    agent["client_version"] = installation.get("client_version")
    return agent


def update_manual_agent(
    store: Any,
    *,
    organization_id: str,
    agent_id: str,
    user_id: str,
    expected_version: int,
    fields: dict[str, Any],
    client_version: str | None = None,
) -> dict[str, Any]:
    """manual agent CAS 갱신 — 재확인 의미로 confirmed_*를 서버 시각으로 갱신.

    fields는 PATCHABLE_AGENT_FIELDS 부분집합만 허용한다.
    client_version은 해당 agent의 client_installation 행에 반영한다."""
    agent = store.get_agent(agent_id)
    if agent is None or agent.get("organization_id") != organization_id:
        raise ManualAgentError("not_found", "agent not found")
    if str(agent.get("registration_mode") or "") != "manual":
        # connector 실측 행은 PATCH /manual-agents 대상이 아니다 — 수동
        # 확인 기록을 실측 행에 얹으면 provenance가 오염된다.
        raise ManualAgentError(
            "not_manual_agent",
            "only manually registered agents can be updated here",
        )
    bad = set(fields) - PATCHABLE_AGENT_FIELDS
    if bad:
        raise ManualAgentError(
            "validation_failed", f"fields not updatable: {sorted(bad)}"
        )

    now = _iso(_now())
    update_fields = dict(fields)
    update_fields["confirmed_by"] = user_id
    update_fields["last_confirmed_at"] = now
    # evidence·response_model·registration_mode는 절대 변경하지 않는다.
    updated = store.update_agent_cas(
        agent_id, expected_version=expected_version, fields=update_fields
    )
    if updated is None:
        # 행은 존재 — version 불일치 = 동시 수정 충돌.
        raise ManualAgentError("version_conflict", "agent version mismatch")

    if client_version is not None:
        installation = store.find_client_installation(
            organization_id, str(agent.get("machine_id") or ""),
            str(updated.get("client_name") or ""),
        )
        if installation is not None:
            store.update_client_installation_version(
                str(installation["id"]), client_version=client_version
            )
    return updated
