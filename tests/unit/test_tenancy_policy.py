"""UT-001/UT-002 — 조직·프로젝트·머신 scope 판정 단위 테스트.

services.tenancy의 순수 정책 함수와 Store fixture를 결합해 검증한다:
- UT-001: 교차 조직 접근 차단(org_scope_allows_org, resolve_org_context)
- UT-002: 프로젝트·머신 범위 불일치 거부(machine_scope_covers)
"""

from __future__ import annotations

import pytest

from agentcenter.services import tenancy
from agentcenter.store.db import Store


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "t.db")
    yield s
    s.close()


# ---------- role_allows ----------


def test_role_allows_ordering() -> None:
    assert tenancy.ROLE_RANK == {"viewer": 0, "approver": 1, "operator": 2}
    # 상위 역할은 하위 요구를 만족
    assert tenancy.role_allows("operator", "viewer")
    assert tenancy.role_allows("operator", "approver")
    assert tenancy.role_allows("approver", "viewer")
    # 동일 역할은 허용
    assert tenancy.role_allows("viewer", "viewer")
    # 하위 역할은 상위 요구를 못 채움
    assert not tenancy.role_allows("viewer", "operator")
    assert not tenancy.role_allows("viewer", "approver")
    assert not tenancy.role_allows("approver", "operator")


def test_role_allows_unknown_roles_fail_closed() -> None:
    # 알 수 없는 역할/요구 역할은 항상 거부 — 권한이 열리지 않는다
    assert not tenancy.role_allows("admin", "viewer")
    assert not tenancy.role_allows("", "viewer")
    assert not tenancy.role_allows("operator", "superuser")
    assert not tenancy.role_allows("operator", "")


# ---------- org_scope_allows_org (UT-001) ----------


def test_org_scope_allows_org_active_membership() -> None:
    memberships = [
        {"organization_id": "org-a", "role": "viewer", "status": "active"},
        {"organization_id": "org-b", "role": "operator", "status": "active"},
    ]
    assert tenancy.org_scope_allows_org(memberships, "org-a")
    assert tenancy.org_scope_allows_org(memberships, "org-b")


def test_org_scope_denies_cross_org_and_inactive() -> None:
    # UT-001: org-c 멤버십이 없는 사용자는 org-c 접근 불가
    memberships = [
        {"organization_id": "org-a", "role": "operator", "status": "active"},
    ]
    assert not tenancy.org_scope_allows_org(memberships, "org-c")
    # 비활성 멤버십은 조직이 일치해도 거부
    suspended = [{"organization_id": "org-a", "role": "operator", "status": "suspended"}]
    assert not tenancy.org_scope_allows_org(suspended, "org-a")
    # 빈 조직 id는 항상 거부
    assert not tenancy.org_scope_allows_org(memberships, "")
    assert not tenancy.org_scope_allows_org([], "org-a")


# ---------- resolve_org_context ----------


def _user_with_memberships(store: Store, roles: dict[str, str]) -> tuple[str, dict[str, str]]:
    """조직·사용자·멤버십 fixture — roles: {org_name: role}."""
    user = store.upsert_oidc_user("iss", "sub-" + "-".join(sorted(roles)))
    org_ids: dict[str, str] = {}
    for name, role in roles.items():
        org = store.create_organization(name)
        org_ids[name] = org["id"]
        store.ensure_membership(org["id"], user["id"], role=role)
    return user["id"], org_ids


def test_resolve_org_context_preferred_active_membership(store: Store) -> None:
    uid, orgs = _user_with_memberships(store, {"OrgA": "viewer", "OrgB": "operator"})
    # 선호 조직에 활성 멤버십이 있으면 그 조직·역할 반환
    assert tenancy.resolve_org_context(store, uid, orgs["OrgB"]) == (orgs["OrgB"], "operator")


def test_resolve_org_context_fallback_to_first_membership(store: Store) -> None:
    uid, orgs = _user_with_memberships(store, {"OrgA": "viewer", "OrgB": "approver"})
    # 선호 조직에 멤버십이 없으면(타 조직 id 위조 포함) 첫 활성 멤버십으로 복귀
    assert tenancy.resolve_org_context(store, uid, "org-foreign") == (
        store.list_user_memberships(uid)[0]["organization_id"],
        store.list_user_memberships(uid)[0]["role"],
    )
    # 선호 미지정 시에도 첫 멤버십
    first = store.list_user_memberships(uid)[0]
    assert tenancy.resolve_org_context(store, uid) == (
        first["organization_id"],
        first["role"],
    )
    assert orgs  # fixture 조직이 실제로 생성됐음을 명시


def test_resolve_org_context_no_membership(store: Store) -> None:
    user = store.upsert_oidc_user("iss", "sub-lonely")
    assert tenancy.resolve_org_context(store, user["id"], "org-x") == ("", "")
    assert tenancy.resolve_org_context(store, user["id"]) == ("", "")


def test_resolve_org_context_inactive_preferred_falls_back(store: Store) -> None:
    uid, orgs = _user_with_memberships(store, {"OrgA": "viewer", "OrgB": "operator"})
    # OrgB 멤버십을 비활성화 — 선호 지정해도 복귀 대상이 아니다
    with store.tx() as c:
        c.execute(
            "UPDATE memberships SET status='suspended' WHERE organization_id=? AND user_id=?",
            (orgs["OrgB"], uid),
        )
    got_org, got_role = tenancy.resolve_org_context(store, uid, orgs["OrgB"])
    assert got_org == orgs["OrgA"]
    assert got_role == "viewer"


# ---------- machine_scope_covers (UT-002) ----------


def test_machine_scope_covers_within_org() -> None:
    machine = {"project_scope": []}  # 빈 scope = 조직 전체 담당
    org_projects = {"p1", "p2"}
    assert tenancy.machine_scope_covers(machine, ["p1"], org_projects)
    assert tenancy.machine_scope_covers(machine, ["p1", "p2"], org_projects)
    # 프로젝트 미지정 요청은 통과
    assert tenancy.machine_scope_covers(machine, [], org_projects)


def test_machine_scope_denies_foreign_project() -> None:
    # UT-002: 조직 밖 프로젝트 id는 머신 scope와 무관하게 거부
    machine = {"project_scope": ["p-x-foreign"]}
    org_projects = {"p1", "p2"}
    assert not tenancy.machine_scope_covers(machine, ["p-x-foreign"], org_projects)
    # scope가 비어 있어도 조직 경계는 우회 불가
    assert not tenancy.machine_scope_covers({"project_scope": []}, ["p-x-foreign"], org_projects)


def test_machine_scope_restricts_to_listed_projects() -> None:
    # project_scope가 지정되면 요청 프로젝트가 그 안에 있어야 한다
    machine = {"project_scope": ["p1"]}
    org_projects = {"p1", "p2"}
    assert tenancy.machine_scope_covers(machine, ["p1"], org_projects)
    assert not tenancy.machine_scope_covers(machine, ["p2"], org_projects)
    assert not tenancy.machine_scope_covers(machine, ["p1", "p2"], org_projects)


def test_machine_scope_handles_json_string_and_store_row(store: Store) -> None:
    # store.get_machine이 돌려주는 형태(list)와 raw JSON 문자열 모두 허용
    org = store.create_organization("Org")
    p1 = store.create_project(org["id"], "P1")
    machine = store.create_machine(org["id"], "m1", project_scope=[p1["id"]])
    assert isinstance(machine["project_scope"], list)
    org_projects = {p1["id"]}
    assert tenancy.machine_scope_covers(machine, [p1["id"]], org_projects)
    # JSON 문자열 형태도 동일하게 판정
    raw = dict(machine)
    import json

    raw["project_scope"] = json.dumps([p1["id"]])
    assert tenancy.machine_scope_covers(raw, [p1["id"]], org_projects)
