"""요청 스코프 해결 — request.state.principal → OrgScope.

security_middleware(app.py)가 /api/* 요청에 심는
request.state.principal({"kind","user","connector"})을 도메인 라우터가
쓰는 OrgScope로 변환한다. 조직 컨텍스트를 해석할 수 없으면 None을 반환하고
require_org가 403으로 매핑한다 — 미들웨어가 이미 인증을 보장하므로
None은 "인증 실패"가 아니라 "조직 없음/부적합 principal"이다.

역할 순위: viewer < approver < operator. api_key principal은 조직
소유자가 없으므로 operator로 취급한다(06_API §1 권한 표).
services/tenancy.py의 ROLE_RANK와 중복 — 순환 import 회피를 위해
여기에도 정의한다(한쪽을 바꾸면 다른 쪽도 맞출 것).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import Request
from fastapi.responses import JSONResponse

if TYPE_CHECKING:
    from ..store.db import Store

# services/tenancy.py의 ROLE_RANK와 동일 값 — 여기서 독립 정의(중복 허용).
ROLE_RANK = {"viewer": 0, "approver": 1, "operator": 2}

# 전역 사용자 역할(users.role) → 멤버십 RBAC 역할.
USER_ROLE_TO_RBAC = {"admin": "operator", "lead": "approver", "member": "viewer"}


@dataclass
class OrgScope:
    """요청의 조직·역할 컨텍스트 — 라우터의 권한 검사 입력."""

    org_id: str
    kind: str  # "session" | "connector" | "api_key"
    role: str  # session→membership role; api_key→"operator"; connector→""
    user_id: str = ""
    connector_id: str = ""
    machine_id: str = ""


def _org_active(store: Store, org_id: str) -> bool:
    org = store.get_organization(org_id)
    return org is not None and str(org.get("status") or "active") == "active"


def resolve_scope(request: Request, ctx: Any, store: Store) -> OrgScope | None:
    """request.state.principal → OrgScope. 조직 컨텍스트 해석 불가 시 None.

    - session: current_org_id의 활성 멤버십이 있으면 그 조직·역할,
      없으면 첫 번째 활성 멤버십으로 복귀(appctx._request_org_id와 동일 규칙).
      멤버십이 하나도 없으면 None.
    - connector: credential에 결합된 조직 — 웹 조직 엔드포인트는
      require_org가 거부한다(kind="connector", role="").
    - api_key: 첫 번째 active 조직에 귀속, role="operator".
      active 조직이 없으면 None."""
    principal = getattr(request.state, "principal", None)
    if not isinstance(principal, dict):
        return None
    kind = str(principal.get("kind") or "")

    if kind == "session":
        user = principal.get("user") or {}
        uid = str(user.get("id") or "")
        if not uid:
            return None
        memberships = store.list_user_memberships(uid)
        org_id = ""
        role = ""
        current = str(user.get("current_org_id") or "")
        if current:
            m = store.get_membership(current, uid)
            if (
                m is not None
                and m.get("status") == "active"
                and _org_active(store, current)
            ):
                org_id = current
                role = str(m.get("role") or "viewer")
        if not org_id:
            for m in memberships:
                candidate = str(m.get("organization_id") or "")
                if candidate and _org_active(store, candidate):
                    org_id = candidate
                    role = str(m.get("role") or "viewer")
                    break
        if not org_id:
            return None
        user_role = str((store.get_user_by_id(uid) or {}).get("role") or "")
        # 전역 역할은 승격에만 쓴다 — admin/lead는 operator/approver로 올리지만,
        # 기본값 'member'가 기존 membership(operator/approver)을 강등하면 안 된다.
        promoted = USER_ROLE_TO_RBAC.get(user_role)
        if promoted and ROLE_RANK.get(promoted, -1) > ROLE_RANK.get(role, -1):
            role = promoted
        return OrgScope(org_id=org_id, kind="session", role=role, user_id=uid)

    if kind == "connector":
        conn = principal.get("connector") or {}
        org_id = str(conn.get("organization_id") or "")
        if not org_id or not _org_active(store, org_id):
            return None
        return OrgScope(
            org_id=org_id,
            kind="connector",
            role="",
            connector_id=str(conn.get("id") or ""),
            machine_id=str(conn.get("machine_id") or ""),
        )

    if kind == "api_key":
        for org in store.list_organizations():
            if str(org.get("status") or "active") == "active":
                return OrgScope(org_id=str(org["id"]), kind="api_key", role="operator")
        return None

    return None


def resolve_explicit_org_target(
    request: Request,
    ctx: Any,
    store: Store,
    scope: OrgScope,
    raw_organization_id: Any,
    *,
    min_role: str = "operator",
) -> tuple[str | None, JSONResponse | None]:
    """명시 enrollment 대상 조직 검증 → (organization_id, 오류).

    organization_id가 None(생략/null)이면 기존 scope 규칙을 그대로 적용한다.
    명시된 경우에는 current session org가 아니라 대상 org의 active 멤버십
    역할을 직접 본다 — 전역 users.role 승격은 대체하지 않는다. API 키는
    멤버십이 없으므로 명시 선택을 허용하지 않는다(권한 범위 확장 방지)."""
    if raw_organization_id is None:
        need = ROLE_RANK.get(min_role)
        if need is None or ROLE_RANK.get(scope.role, -1) < need:
            return None, ctx.err(
                403,
                "forbidden",
                f"requires {min_role} role or higher",
                request,
            )
        return scope.org_id, None
    if not isinstance(raw_organization_id, str) or not raw_organization_id.strip():
        return None, ctx.err(
            422,
            "validation_failed",
            "organization_id must be a non-empty string or null",
            request,
            details={"field": "organization_id"},
        )
    target = raw_organization_id.strip()
    if scope.kind != "session":
        return None, ctx.err(
            403,
            "forbidden",
            f"requires active {min_role} membership in the target organization",
            request,
        )
    member = store.get_membership(target, scope.user_id)
    need = ROLE_RANK.get(min_role)
    member_rank = ROLE_RANK.get(str((member or {}).get("role") or ""), -1)
    if (
        need is not None
        and _org_active(store, target)
        and store.get_user_by_id(scope.user_id)
        and member is not None
        and member.get("status") == "active"
        and member_rank >= need
    ):
        return target, None
    return None, ctx.err(
        403,
        "forbidden",
        f"requires active {min_role} membership in the target organization",
        request,
    )


def require_org(
    request: Request,
    ctx: Any,
    store: Store,
    *,
    min_role: str = "viewer",
) -> tuple[OrgScope | None, JSONResponse | None]:
    """조직 스코프 + 최소 역할 검사.

    반환: (scope, None) 성공 / (None, JSONResponse) 실패.
    - 스코프 해석 실패 → 403 forbidden "no organization context"
    - kind=="connector" → 403 (커넥터는 전용 API를 쓴다 — 웹 조직
      엔드포인트에서 machine principal을 받지 않는다)
    - role 순위 부족 → 403 forbidden. min_role=""이면 역할 검사 생략
      (읽기 엔드포인트도 조직 컨텍스트는 필요)."""
    scope = resolve_scope(request, ctx, store)
    if scope is None:
        return None, ctx.err(403, "forbidden", "no organization context", request)
    if scope.kind == "connector":
        return None, ctx.err(
            403,
            "forbidden",
            "connector credentials cannot access organization endpoints",
            request,
        )
    if min_role:
        need = ROLE_RANK.get(min_role)
        if need is None:
            # 등록되지 않은 min_role — viewer 수준으로 강등하지 않고 거부
            # (fail-closed: 역할 문자열 오타가 권한 검사를 무력화하지 못하게).
            return None, ctx.err(
                403,
                "forbidden",
                f"unknown required role: {min_role}",
                request,
            )
        have = ROLE_RANK.get(scope.role, -1)
        # 알 수 없는 역할은 viewer보다 낮게 취급하지 않고 명시적으로 거부 —
        # fail-closed: ROLE_RANK에 없는 role 문자열은 have=-1로 막힌다.
        if have < need:
            return None, ctx.err(
                403,
                "forbidden",
                f"requires {min_role} role or higher",
                request,
            )
    return scope, None


def machine_scope_denied_ids(
    store: Store,
    scope: OrgScope,
    machine_ids: list[str] | tuple[str, ...] | set[str],
    *,
    include_retired: bool = False,
) -> list[str]:
    """membership-scoped mutation 계약에서 거부되는 machine_id 목록.

    skill-ops-authz-v2: 조직 멤버(viewer+)는 역할·소유권과 무관하게 조직 내
    모든 머신을 변경할 수 있다 — 팀 신뢰 모델(2026-12-14 제품 결정).
    machines.owner_user_id는 표시·필터·감사 메타데이터로만 쓰인다. 거부는
    머신이 없거나 다른 조직 소속일 때뿐이며 두 경우를 구분하지 않는다 —
    존재 여부 oracle을 만들지 않기 위해서다. 세션이 아닌 principal(connector
    credential 등)은 operator+가 아니면 여전히 전면 거부다."""
    unique = list(dict.fromkeys(str(mid or "") for mid in machine_ids if str(mid or "")))
    # operator+는 머신 조회를 생략한다(기존 동작) — 교차 조직 차단의 최종 책임은
    # 각 호출부의 2차 검증(머신/대상 조직 일치 확인)에 있다. 이 가드를 신규
    # 경로에 재사용할 때는 그 규율이 필요하다.
    if not unique or ROLE_RANK.get(scope.role, -1) >= ROLE_RANK["operator"]:
        return []
    if scope.kind != "session" or not scope.user_id:
        return unique
    if ROLE_RANK.get(scope.role, -1) < ROLE_RANK["viewer"]:
        return unique
    denied: list[str] = []
    for machine_id in unique:
        if include_retired:
            machine = store.get_machine_including_retired(machine_id)
        else:
            machine = store.get_machine(machine_id)
        if machine is None or str(machine.get("organization_id") or "") != scope.org_id:
            denied.append(machine_id)
    return denied


def require_machine_in_org_scope(
    request: Request,
    ctx: Any,
    store: Store,
    scope: OrgScope,
    machine_ids: list[str] | tuple[str, ...] | set[str],
    *,
    operation_id: str = "",
    audit: bool = True,
    include_retired: bool = False,
) -> JSONResponse | None:
    """조직 멤버십 스코프 밖 머신 mutation을 403으로 거부.

    skill-ops-authz-v2(membership 모델): 조직 멤버는 역할 무관하게 조직 내
    머신을 변경할 수 있으므로 거부는 비존재·타 조직 머신뿐이다. 거부된
    mutation 시도는 단일 machine_scope_denied 감사 행으로 남긴다 —
    스코프 우회 시도가 조용히 실패만 하지 않게 한다. 읽기 경로는
    audit=False로 호출해 조회 자체를 쓰기 시도처럼 기록하지 않는다."""
    denied = machine_scope_denied_ids(store, scope, machine_ids, include_retired=include_retired)
    if not denied:
        return None
    details: dict[str, Any] = {
        "route": f"{request.method} {request.url.path}",
        "machine_ids": denied,
    }
    if audit:
        ctx._audit(
            request,
            "machine_scope_denied",
            organization_id=scope.org_id,
            actor_type=scope.kind,
            actor_id=principal_id(scope),
            decision="denied",
            reason="machine_out_of_scope",
            details=details,
            operation_id=operation_id or None,
        )
    return ctx.err(
        403,
        "machine_out_of_scope",
        "machine is outside the organization scope",
        request,
        details={"machine_ids": denied},
    )


def org_resource(
    store: Store, org_id: str, resource: str, resource_id: str
) -> dict[str, Any] | None:
    """조직 스코프 내 리소스 조회 — 다른 조직의 행은 None(라우터가 404 매핑).

    resource: "project"→store.get_project, "machine"→store.get_machine.
    미지원 resource는 ValueError."""
    row: dict[str, Any] | None
    if resource == "project":
        row = store.get_project(resource_id)
    elif resource == "machine":
        row = store.get_machine(resource_id)
    else:
        raise ValueError(f"unsupported org resource: {resource}")
    if row is None or str(row.get("organization_id") or "") != org_id:
        return None
    return row


def principal_id(scope: OrgScope) -> str:
    """멱등성·감사 로그용 안정적 principal 식별자.

    session→"user:<id>", connector→"connector:<id>", api_key→"api_key"."""
    if scope.kind == "session":
        return f"user:{scope.user_id}"
    if scope.kind == "connector":
        return f"connector:{scope.connector_id}"
    return "api_key"
