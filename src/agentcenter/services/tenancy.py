"""테넌시 정책 — 멤버십·프로젝트·머신 scope의 순수 판정 함수.

06_API §1/§2, 07_DB §3 기준. 이 모듈은 request를 모르는 순수 함수만
두어 단위 테스트(UT-001/UT-002/UT-003)로 정책을 검증한다. 라우터/deps는
store 조회 결과(멤버십 행·머신 행·커넥터 행)를 이 함수들에 넘겨 판정만
받는다 — 본문의 organization_id/machine_id 주장은 절대 신뢰하지 않는다.
"""

from __future__ import annotations

import json
from typing import Any

# 멤버십 역할 서열 — store.identity.MEMBER_ROLES와 동일 집합.
# viewer(조회) < approver(승인) < operator(운영).
ROLE_RANK = {"viewer": 0, "approver": 1, "operator": 2}


def role_allows(role: str, min_role: str) -> bool:
    """role이 min_role 이상 권한을 가지는지 판정.

    알 수 없는 역할 문자열은 rank -1로 취급해 항상 거부(fail-closed).
    알 수 없는 min_role도 거부 — 정책 실수로 권한이 열리지 않게 한다."""
    r = ROLE_RANK.get(role, -1)
    m = ROLE_RANK.get(min_role, -1)
    if m < 0:
        return False
    return r >= m


def resolve_org_context(store: Any, user_id: str, preferred_org_id: str = "") -> tuple[str, str]:
    """사용자의 조직 컨텍스트 (org_id, role) 해석.

    우선순위:
    1. preferred_org_id에 ACTIVE 멤버십이 있으면 그 조직·역할.
    2. 없거나 비활성이면 list_user_memberships(활성만, 생성순) 첫 행.
    3. 멤버십이 하나도 없으면 ("", "") — 어떤 조직 데이터도 보이지 않는다.

    반환 role은 멤버십 역할 문자열이다. 세션의 current_org_id가 stale해도
    여기서 재검증하므로 강등·탈퇴 직후 in-flight 요청이 캐시된 scope로
    통과하지 않는다(spec Edge Cases)."""
    if preferred_org_id:
        m = store.get_membership(preferred_org_id, user_id)
        if m is not None and m.get("status") == "active":
            return preferred_org_id, str(m.get("role") or "")
    memberships = store.list_user_memberships(user_id)
    if memberships:
        first = memberships[0]
        return str(first.get("organization_id") or ""), str(first.get("role") or "")
    return "", ""


def org_scope_allows_org(memberships: list[dict[str, Any]], org_id: str) -> bool:
    """멤버십 목록이 org_id 조직 접근을 허용하는지 — UT-001 교차 조직 차단.

    해당 조직에 status=="active" 멤버십이 하나라도 있어야 True.
    비활성·정지 멤버십, 다른 조직 멤버십만으로는 절대 True가 되지 않는다."""
    if not org_id:
        return False
    return any(
        str(m.get("organization_id") or "") == org_id and m.get("status") == "active"
        for m in memberships
    )


def _scope_list(raw: Any) -> list[str]:
    """machine.project_scope 정규화 — store는 이미 list로 디코드하지만
    raw row(dict(row))나 JSON 문자열이 들어와도 안전하게 list[str]로 만든다."""
    if raw is None:
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return []
    if not isinstance(raw, list):
        return []
    return [str(x) for x in raw]


def machine_scope_covers(
    machine: dict[str, Any],
    project_ids: list[str],
    org_project_ids: set[str],
) -> bool:
    """머신 M이 요청된 project_ids 집합을 커버하는지 — UT-002 범위 판정.

    규칙(서버 측 강제):
    1. 요청된 모든 project_id가 org_project_ids(해당 조직 소유 프로젝트
       집합)에 포함돼야 한다. 조직 밖 프로젝트는 머신 scope와 무관하게
       항상 거부 — 조직 경계를 머신 설정으로 우회할 수 없다.
    2. machine.project_scope가 비어 있지 않으면(머신이 담당하는 프로젝트
       목록이 지정된 경우) 요청된 모든 project_id가 그 목록에도 있어야
       한다. 비어 있으면 조직 내 전체 프로젝트를 담당하는 것으로 본다
       (등록 시 project_ids 생략 = 조직 전체 허용이라는 기존 계약과
       일치시키기 위한 결정 — 좁히려면 등록/수정 시 명시 목록을 둔다).

    project_ids가 비어 있으면 두 조건 모두 vacuous truth로 True —
    프로젝트 미지정 요청은 조직·머신 범위 추가 검사가 없다."""
    for pid in project_ids:
        if pid not in org_project_ids:
            return False
    scope = _scope_list(machine.get("project_scope"))
    if scope:
        allowed = set(scope)
        return all(pid in allowed for pid in project_ids)
    return True


def connector_binding_allows(
    connector: dict[str, Any],
    claimed_org_id: str,
    claimed_machine_id: str,
) -> bool:
    """커넥터 행의 서버 측 바인딩과 주장(claim) 값의 일치 여부 — UT-003/UT-032.

    connectors 행의 organization_id/machine_id는 자격증명 발급 시 서버가
    기록한 값이다. 요청 본문·쿼리·헤더가 주장하는 org/machine은 절대
    권한 근거가 되지 않으며, 주장값이 있으면 서버 측 값과 정확히
    일치해야 한다. 주장이 비어 있어도 서버 측 값과의 비교는 동일하게
    수행한다 — connector 행에 바인딩이 없는("" 조직/머신) 비정상 행만
    빈 주장과 일치할 수 있다(fail-closed: 실운영 행은 항상 바인딩을 가진다).

    불일치(위조·재사용 시도)는 False — 호출부는 403/404로 변환한다."""
    if not isinstance(connector, dict):
        return False
    return str(connector.get("organization_id") or "") == str(claimed_org_id or "") and str(
        connector.get("machine_id") or ""
    ) == str(claimed_machine_id or "")
