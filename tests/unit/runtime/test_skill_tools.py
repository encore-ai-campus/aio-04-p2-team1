"""Assistant 스킬레이더 도구 (2026-12-13) — 본인 범위·조직 경계·조회 전용 확인.

임시 SQLite DB·자체 제작 Skill 행만 사용한다. 설치 실행·동의 생성·운영 설정 변경은 하지 않는다.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from agentcenter.runtime import assistant_graph as ag
from agentcenter.runtime import assistant_spec as spec
from agentcenter.runtime import skill_tools as st
from agentcenter.runtime.tools import ToolRegistry
from agentcenter.services import radar_access, radar_skill_cards
from agentcenter.store.db import Store

SYNCED = "2026-12-13T00:00:00+00:00"


@pytest.fixture()
def store(tmp_path: Path):
    s = Store(tmp_path / "skill_tools.db")
    yield s
    s.close()


def _row(name: str, *, enabled: bool = True, package: str = "") -> dict:
    return {
        "name": name,
        "relpath": f"{name}/SKILL.md",
        "enabled": enabled,
        "description": f"{name} 설명 입니다",
        "version": "1.0",
        "allowed_tools": ["Read"],
        "frontmatter": {},
        "file_count": 2,
        "size_bytes": 100,
        "mtime": SYNCED,
        "has_skill_md": True,
        "parse_error": "",
        "package_sha256": package,
        "license": "MIT",
    }


def _user(store: Store, org: str, subject: str, role: str) -> str:
    uid = str(store.upsert_oidc_user("https://idp.test", subject, display_name=subject)["id"])
    store.ensure_membership(org, uid, role=role)
    return f"user:{uid}"


@pytest.fixture()
def world(store: Store) -> dict:
    """같은 조직 A(viewer)·B(operator)·C(viewer, 기기 없음), 다른 조직 X, 소유자 없는 기기."""
    org = str(store.create_organization("SkillOrg")["id"])
    other = str(store.create_organization("OtherOrg")["id"])
    a = _user(store, org, "alice", "viewer")
    b = _user(store, org, "bob", "operator")
    c = _user(store, org, "carol", "viewer")
    x = _user(store, other, "xavier", "viewer")
    m_a = store.create_machine(org, "alice-pc", owner_user_id=a[5:])
    m_b = store.create_machine(org, "bob-pc", owner_user_id=b[5:])
    m_u = store.create_machine(org, "unowned-pc")
    m_x = store.create_machine(other, "xavier-pc", owner_user_id=x[5:])
    seeds = {
        m_a["id"]: ["doc-helper", "alice-only"],
        m_b["id"]: ["doc-helper", "bob-only"],
        m_u["id"]: ["doc-helper", "unowned-only"],
    }
    for machine_id, names in seeds.items():
        store.replace_source_skills(
            org if machine_id in (m_a["id"], m_b["id"], m_u["id"]) else other,
            machine_id=str(machine_id),
            connector_id="",
            source_id="codex",
            path="/skills",
            reachable=True,
            skills_rows=[_row(n) for n in names],
            synced_at=SYNCED,
        )
    store.replace_source_skills(
        other, machine_id=str(m_x["id"]), connector_id="", source_id="codex", path="/s",
        reachable=True, skills_rows=[_row("xavier-only")], synced_at=SYNCED,
    )  # fmt: skip
    return {
        "org": org, "other": other, "a": a, "b": b, "c": c, "x": x,
        "m_a": str(m_a["id"]), "m_b": str(m_b["id"]), "m_u": str(m_u["id"]), "m_x": str(m_x["id"]),
    }  # fmt: skip


def _names(out: dict) -> set[str]:
    return {i["name"] for i in out["items"]}


# ---- 1단계: 본인 Skill 목록·상세 ----


def test_list_returns_only_own_machines(store: Store, world: dict) -> None:
    out = st.run(store, world["org"], world["a"], "builtin:skill_list_own", {})
    assert _names(out) == {"doc-helper", "alice-only"}
    assert {i["machine_id"] for i in out["items"]} == {world["m_a"]}
    assert out["total"] == 2


def test_list_ignores_foreign_unowned_and_other_org_machines(store: Store, world: dict) -> None:
    for machine in (world["m_b"], world["m_u"], world["m_x"]):
        out = st.run(
            store, world["org"], world["a"], "builtin:skill_list_own", {"machine_id": machine}
        )
        assert out["items"] == [] and out["machine_found"] is False


def test_operator_still_sees_only_own_machines(store: Store, world: dict) -> None:
    out = st.run(store, world["org"], world["b"], "builtin:skill_list_own", {})
    assert _names(out) == {"doc-helper", "bob-only"}
    assert "unowned-only" not in _names(out)


def test_same_name_is_distinguished_by_machine(store: Store, world: dict) -> None:
    out = st.run(store, world["org"], world["a"], "builtin:skill_list_own", {"query": "doc-helper"})
    assert len(out["items"]) == 1 and out["items"][0]["machine_id"] == world["m_a"]


def test_detail_own_and_refused_for_others(store: Store, world: dict) -> None:
    ok = st.run(
        store, world["org"], world["a"], "builtin:skill_detail_own",
        {"machine_id": world["m_a"], "source_id": "codex", "name": "doc-helper"},
    )  # fmt: skip
    assert ok["found"] is True and ok["license"] == "MIT" and ok["allowed_tools"] == ["Read"]
    for machine in (world["m_b"], world["m_u"], world["m_x"]):
        miss = st.run(
            store, world["org"], world["a"], "builtin:skill_detail_own",
            {"machine_id": machine, "source_id": "codex", "name": "doc-helper"},
        )  # fmt: skip
        assert miss == {"found": False, "reason": "not_found_in_own_machines"}


def test_non_member_cannot_call_tools(store: Store, world: dict) -> None:
    with pytest.raises(PermissionError):
        st.run(store, world["org"], world["x"], "builtin:skill_list_own", {})


def test_bad_input_is_rejected_before_any_lookup(store: Store, world: dict) -> None:
    with pytest.raises(st.ToolInputError):
        st.run(store, world["org"], world["a"], "builtin:skill_detail_own", {"name": "x"})
    with pytest.raises(st.ToolInputError):
        st.run(store, world["org"], world["a"], "builtin:skill_list_own", {"limit": True})


def test_unknown_executor_is_refused(store: Store, world: dict) -> None:
    with pytest.raises(ValueError):
        st.run(store, world["org"], world["a"], "builtin:skill_delete_own", {})


# ---- 2단계: 레이더 검색·비교 ----


def _radar(store: Store, repo: str, description: str, topics: list[str]) -> None:
    today = datetime.now(ZoneInfo("Asia/Seoul")).date().isoformat()
    snap = store.save_radar_snapshot("claude", today, {})
    store.add_radar_item(
        snap,
        {"rank": 1, "repo_full_name": repo, "repo_url": f"https://github.com/{repo}",
         "description": description, "stars": 42, "topics": topics, "license": "MIT"},
    )  # fmt: skip


def test_radar_search_needs_collector_connection(store: Store, world: dict) -> None:
    _radar(store, "acme/doc-helper", "document helper skill", ["docs"])
    out = st.run(store, world["org"], world["a"], "builtin:radar_search", {"query": "document"})
    assert out["status"] == "collector_required" and out["radar"] == []


def test_radar_search_reports_sources_and_keyword_basis(
    store: Store, world: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    _radar(store, "acme/doc-helper", "document helper skill", ["docs"])
    _radar(store, "acme/other", "unrelated tool", [])
    monkeypatch.setattr(
        radar_access, "safe_evaluate", lambda *a, **k: {"allowed": True, "reason": "connected"}
    )
    monkeypatch.setattr(st, "get_settings", lambda: SimpleNamespace())
    out = st.run(
        store, world["org"], world["a"], "builtin:radar_search", {"query": "document docs"}
    )
    repos = [i["repo"] for i in out["radar"]["items"]]
    assert repos == ["acme/doc-helper"]
    assert set(out["radar"]["items"][0]["matched_fields"]) >= {"description", "topics"}
    assert out["semantic_search"] == "not_connected"
    assert "의미 검색" in out["note"]
    assert out["radar"]["method"] == "keyword_contains"


def test_radar_search_requires_query(store: Store, world: dict) -> None:
    with pytest.raises(st.ToolInputError):
        st.run(store, world["org"], world["a"], "builtin:radar_search", {"query": "  "})


def _candidate(**overrides) -> dict:
    base = {
        "skill_path": "skills/doc-helper",
        "folder_name": "doc-helper",
        "version_id": None,
        "package_sha256": None,
        "installed": [],
        "conflicts": [],
    }
    return {**base, **overrides}


def test_compare_classifies_same_package_similar_and_undetermined(
    store: Store, world: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    items = [
        _candidate(
            skill_path="skills/a",
            package_sha256="a" * 64,
            installed=[{"name": "doc-helper", "source_id": "codex", "enabled": True}],
        ),
        _candidate(skill_path="skills/b", package_sha256="b" * 64, conflicts=["claude"]),
        _candidate(skill_path="skills/c"),
        _candidate(skill_path="skills/d", package_sha256="d" * 64),
    ]
    monkeypatch.setattr(
        radar_skill_cards,
        "candidate_cards",
        lambda *a, **k: {
            "discovery": {"status": "completed", "commit_sha": "f" * 40},
            "items": items,
        },
    )
    out = st.run(
        store,
        world["org"],
        world["a"],
        "builtin:skill_compare_own",
        {"machine_id": world["m_a"], "repo": "acme/doc-helper"},
    )
    labels = {c["skill_path"]: c["classification"] for c in out["candidates"]}
    assert labels == {
        "skills/a": "same_package",
        "skills/b": "possible_similar",
        "skills/c": "undetermined",
        "skills/d": "not_installed",
    }
    assert out["candidates"][0]["matched_local"][0]["name"] == "doc-helper"
    assert out["candidates"][1]["same_name_different_package"] == ["claude"]


def test_compare_refuses_machine_not_owned(store: Store, world: dict) -> None:
    out = st.run(
        store,
        world["org"],
        world["a"],
        "builtin:skill_compare_own",
        {"machine_id": world["m_b"], "repo": "acme/doc-helper"},
    )
    assert out == {"status": "machine_not_found"}


def test_compare_resolves_unique_owned_display_name(
    store: Store, world: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = []
    def cards(_store, org, repo, machine_id):
        seen.append(machine_id)
        return {"discovery": {"status": "completed", "commit_sha": "f" * 40}, "items": []}
    monkeypatch.setattr(radar_skill_cards, "candidate_cards", cards)
    out = st.run(store, world["org"], world["a"], "builtin:skill_compare_own",
                 {"machine_id": "alice-pc", "repo": "acme/doc-helper"})
    assert out["status"] == "completed"
    assert out["machine_id"] == world["m_a"]
    assert seen == [world["m_a"]]


def test_compare_rejects_duplicate_or_other_users_display_names(
    store: Store, world: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected(*args, **kwargs):
        pytest.fail("ambiguous or unauthorized machine must not be compared")
    monkeypatch.setattr(radar_skill_cards, "candidate_cards", unexpected)
    for name in ("bob-pc", "unowned-pc", "xavier-pc", world["m_b"]):
        out = st.run(store, world["org"], world["a"], "builtin:skill_compare_own",
                     {"machine_id": name, "repo": "acme/doc-helper"})
        assert out == {"status": "machine_not_found"}
    store.create_machine(world["org"], "alice-pc", owner_user_id=world["a"][5:])
    out = st.run(store, world["org"], world["a"], "builtin:skill_compare_own",
                 {"machine_id": "alice-pc", "repo": "acme/doc-helper"})
    assert out["status"] == "machine_required"


def test_compare_reports_when_candidates_were_not_requested(
    store: Store, world: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        radar_skill_cards,
        "candidate_cards",
        lambda *a, **k: {"discovery": {"status": "not_requested"}, "items": []},
    )
    out = st.run(
        store,
        world["org"],
        world["a"],
        "builtin:skill_compare_own",
        {"machine_id": world["m_a"], "repo": "acme/doc-helper"},
    )
    assert out["status"] == "candidates_not_requested"


# ---- 3단계: 설치 확인 정보 (실행 없음) ----


def test_install_target_refuses_foreign_machine(store: Store, world: dict) -> None:
    out = st.run(
        store, world["org"], world["a"], "builtin:skill_install_target_own",
        {"repo": "acme/doc-helper", "skill_path": "skills/a", "machine_id": world["m_b"],
         "source_id": "codex"},
    )  # fmt: skip
    assert out == {"status": "machine_not_found"}


def test_install_target_is_blocked_and_never_installs(
    store: Store, world: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = _candidate(skill_path="skills/a", version_id=None, package_sha256="a" * 64)
    monkeypatch.setattr(
        radar_skill_cards,
        "candidate_cards",
        lambda *a, **k: {
            "discovery": {"status": "completed", "commit_sha": "f" * 40},
            "items": [item],
        },
    )
    monkeypatch.setattr(st, "get_settings", lambda: SimpleNamespace(personal_skill_install=False))
    out = st.run(
        store, world["org"], world["a"], "builtin:skill_install_target_own",
        {"repo": "acme/doc-helper", "skill_path": "skills/a", "machine_id": world["m_a"],
         "source_id": "codex"},
    )  # fmt: skip
    codes = {b["code"] for b in out["blockers"]}
    assert out["status"] == "blocked"
    assert {"personal_install_disabled", "unsupported_capability", "not_imported"} <= codes
    assert out["checks"]["collector_install_executor"] == "not_checked_by_server"
    assert out["handoff"]["ui_target"] == "personal_install"
    assert "설치 실행이 아니다" in out["note"]


def test_install_target_requires_operator_role(
    store: Store, world: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = _candidate(skill_path="skills/a", version_id=None, package_sha256="a" * 64)
    monkeypatch.setattr(
        radar_skill_cards,
        "candidate_cards",
        lambda *a, **k: {
            "discovery": {"status": "completed", "commit_sha": "f" * 40},
            "items": [item],
        },
    )
    monkeypatch.setattr(st, "get_settings", lambda: SimpleNamespace(personal_skill_install=True))
    codes = {}
    for who, machine in (("a", "m_a"), ("b", "m_b")):  # a=viewer, b=operator
        out = st.run(
            store, world["org"], world[who], "builtin:skill_install_target_own",
            {"repo": "acme/doc-helper", "skill_path": "skills/a", "machine_id": world[machine],
             "source_id": "codex"},
        )  # fmt: skip
        codes[who] = {blocker["code"] for blocker in out["blockers"]}
    assert "operator_required" in codes["a"]
    assert "operator_required" not in codes["b"]


def test_install_target_unknown_candidate(
    store: Store, world: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        radar_skill_cards,
        "candidate_cards",
        lambda *a, **k: {"discovery": {"status": "completed"}, "items": []},
    )
    out = st.run(
        store, world["org"], world["a"], "builtin:skill_install_target_own",
        {"repo": "acme/doc-helper", "skill_path": "skills/zzz", "machine_id": world["m_a"],
         "source_id": "codex"},
    )  # fmt: skip
    assert out == {"status": "candidate_not_found"}


# ---- 4단계: 본인 설치 요청 읽기 전용 상태 ----


def _consent(store: Store, org: str, user_id: str, machine_id: str) -> str:
    now = datetime.now(UTC)
    row = store.create_personal_install_consent(
        organization_id=org,
        user_id=user_id,
        machine_id=machine_id,
        skill_source_id="codex",
        planned_folder_name="doc-helper",
        asset_version_id="ver-1",
        package_sha256="a" * 64,
        scan_report_id="rep-1",
        risk="low",
        completeness="complete",
        license_state="declared",
        acknowledged_at=now.isoformat(),
        expires_at=(now + timedelta(hours=24)).isoformat(),
    )
    return str(row["id"])


def test_install_status_is_owner_only_and_read_only(store: Store, world: dict) -> None:
    consent_id = _consent(store, world["org"], world["b"][5:], world["m_b"])
    before = store.get_personal_install_consent(consent_id)
    # 같은 조직의 다른 사용자(A)는 B의 동의를 볼 수 없다.
    other_member = st.run(
        store,
        world["org"],
        world["a"],
        "builtin:skill_install_status_own",
        {"consent_id": consent_id},
    )
    assert other_member == {"found": False, "reason": "not_found_for_requester"}
    # 다른 조직 사용자도 같은 응답이다.
    other_org = st.run(
        store,
        world["other"],
        world["x"],
        "builtin:skill_install_status_own",
        {"consent_id": consent_id},
    )
    assert other_org == {"found": False, "reason": "not_found_for_requester"}
    mine = st.run(
        store,
        world["org"],
        world["b"],
        "builtin:skill_install_status_own",
        {"consent_id": consent_id},
    )
    assert mine["found"] is True and mine["install"]["state"] == "not_started"
    assert mine["read_only"] is True
    listed = st.run(store, world["org"], world["b"], "builtin:skill_install_status_own", {})
    assert [i["id"] for i in listed["items"]] == [consent_id]
    assert (
        st.run(store, world["org"], world["a"], "builtin:skill_install_status_own", {})["items"]
        == []
    )
    # 조회만으로 동의 행이 바뀌지 않는다(설치 작업·재시도 없음).
    after = store.get_personal_install_consent(consent_id)
    assert after == before and after["operation_id"] in (None, "")


# ---- 등록·정책 ----


def test_assistant_registers_skill_tools_and_binds_them_by_role(store: Store) -> None:
    oid = str(store.create_organization("RegOrg")["id"])
    agent_id = ag.ensure_assistant_agent(store, oid, "fake-model")
    agent = store.get_agent_definition(agent_id)
    rows = {r["name"]: r for r in store.list_runtime_tools(oid)}
    for name in spec.SKILL_TOOLS_OWN:
        assert rows[name]["executor"] == f"builtin:{name}"
        assert rows[name]["side_effect"] == "read"
        assert rows[name]["permission_scope"] == "runtime:read"
        assert name in agent["tools"]
    viewer = ToolRegistry(
        store, organization_id=oid, agent_def={**agent, "tools": spec.tools_for_role("viewer")}
    )
    names = viewer.names()
    assert set(spec.SKILL_TOOLS_OWN) <= set(names)
    assert all(not n.endswith("_admin") for n in names if n in spec.SKILL_TOOLS_OWN)
    schemas = {s["function"]["name"]: s["function"]["parameters"] for s in viewer.schemas()}
    assert schemas["skill_detail_own"]["required"] == ["machine_id", "source_id", "name"]
    # 설치 확인은 본인 기기 1대·소스 1개면 서버가 채우므로 기기·소스는 선택 인자다(배포 #9).
    assert schemas["skill_install_target_own"]["required"] == ["repo", "skill_path"]
    assert schemas["skill_install_status_own"]["additionalProperties"] is False


def test_registry_does_not_expose_skill_tools_when_not_allowed(store: Store) -> None:
    oid = str(store.create_organization("DenyOrg")["id"])
    ag.ensure_assistant_agent(store, oid, "fake-model")
    agent = {"id": "x", "tools": list(spec.MONITOR_TOOLS_OWN)}
    registry = ToolRegistry(store, organization_id=oid, agent_def=agent)
    assert not set(spec.SKILL_TOOLS_OWN) & set(registry.names())


def test_radar_access_helper_is_reused_for_scope(store: Store, world: dict) -> None:
    scope = st._scope(world["org"], world["a"][5:])
    assert scope.kind == "session" and scope.user_id == world["a"][5:]
    access = radar_access.safe_evaluate(store, SimpleNamespace(conn_stale_after_seconds=90), scope)
    assert access["allowed"] is False


def test_compare_does_not_call_failed_discovery_empty(
    store: Store, world: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        radar_skill_cards,
        "candidate_cards",
        lambda *a, **k: {"discovery": {"status": "failed"}, "items": []},
    )
    out = st.run(
        store,
        world["org"],
        world["a"],
        "builtin:skill_compare_own",
        {"machine_id": world["m_a"], "repo": "acme/doc-helper"},
    )
    assert out == {
        "status": "candidates_not_ready",
        "repo": "acme/doc-helper",
        "discovery_status": "failed",
    }


def test_radar_search_matches_ascii_terms_as_words(
    store: Store, world: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """영문 검색어는 단어 단위로 맞춘다 — "ui"가 build·guide에 걸려 무관한 저장소가 섞였다
    (2026-12-13 배포 확인). 복수형과 저장소 이름의 구분자(-, /)는 같은 단어로 본다."""
    _radar(store, "acme/ui-kit", "UI component skill", ["design"])
    _radar(store, "acme/builder", "build a quick guide", [])
    _radar(store, "acme/kit-skills", "디자인 시스템 도구", ["skills"])
    monkeypatch.setattr(
        radar_access, "safe_evaluate", lambda *a, **k: {"allowed": True, "reason": "connected"}
    )
    monkeypatch.setattr(st, "get_settings", lambda: SimpleNamespace())

    def repos(query: str) -> list[str]:
        out = st.run(store, world["org"], world["a"], "builtin:radar_search", {"query": query})
        return [i["repo"] for i in out["radar"]["items"]]

    assert repos("ui") == ["acme/ui-kit"]
    assert set(repos("kit")) == {"acme/ui-kit", "acme/kit-skills"}
    assert repos("디자인") == ["acme/kit-skills"]


def test_term_in_word_boundaries() -> None:
    assert st._term_in("ui", "nextlevelbuilder/ui-ux-pro-max-skill")
    assert not st._term_in("ui", "build a quick guide")
    assert st._term_in("skill", "agent skills")
    assert st._term_in("c#", "c# tools")
    assert st._term_in("디자인", "ui디자인도구")


def test_term_in_ignores_case() -> None:
    """원문을 그대로 넘겨도 대소문자와 상관없이 같은 단어 규칙으로 맞춘다."""
    assert st._term_in("ui", "Switch the UI theme")
    assert st._term_in("UI", "switch the ui theme")
    assert not st._term_in("UI", "build a quick guide")
    assert st._term_in("Skill", "Agent SKILLS")
    assert st._term_in("C#", "c# tools")


def _blocked_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    item = _candidate(skill_path="skills/a", version_id=None, package_sha256="a" * 64)
    monkeypatch.setattr(
        radar_skill_cards,
        "candidate_cards",
        lambda *a, **k: {
            "discovery": {"status": "completed", "commit_sha": "f" * 40},
            "items": [item],
        },
    )
    monkeypatch.setattr(st, "get_settings", lambda: SimpleNamespace(personal_skill_install=False))


def test_install_target_fills_the_only_own_machine_and_source(
    store: Store, world: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """본인 기기 1대·설치 가능 소스 1개면 기기·소스를 묻지 않고 서버가 채운다(배포 #9)."""
    _blocked_candidate(monkeypatch)
    out = st.run(
        store, world["org"], world["a"], "builtin:skill_install_target_own",
        {"repo": "acme/doc-helper", "skill_path": "skills/a"},
    )  # fmt: skip
    assert out["status"] in {"blocked", "ready_for_consent_screen"}
    assert out["handoff"]["machine_id"] == world["m_a"]
    assert out["handoff"]["source_id"] == "codex"
    assert "설치 실행이 아니다" in out["note"]


def test_install_target_asks_when_machines_or_sources_are_ambiguous(
    store: Store, world: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """기기가 없거나 여럿, 소스가 여럿이면 되묻는다. 후보에는 본인 기기만 들어간다."""
    _blocked_candidate(monkeypatch)
    args = {"repo": "acme/doc-helper", "skill_path": "skills/a"}

    def run(who: str) -> dict:
        return st.run(store, world["org"], world[who], "builtin:skill_install_target_own", args)

    none_out = run("c")  # carol: 본인 기기 없음
    assert none_out["status"] == "machine_required" and none_out["machines"] == []

    store.replace_source_skills(
        world["org"], machine_id=world["m_a"], connector_id="", source_id="agents",
        path="/agents", reachable=True, skills_rows=[], synced_at=SYNCED,
    )  # fmt: skip
    two_sources = run("a")
    assert two_sources["status"] == "source_required"
    assert sorted(two_sources["sources"]) == ["agents", "codex"]

    second = store.create_machine(world["org"], "alice-laptop", owner_user_id=world["a"][5:])
    two_machines = run("a")
    assert two_machines["status"] == "machine_required"
    assert {m["machine_id"] for m in two_machines["machines"]} == {world["m_a"], second["id"]}


def test_install_target_checks_a_given_machine_before_filling_the_source(
    store: Store, world: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """기기만 넘기고 소스를 비워도 남의 기기·다른 조직·소유자 없는 기기는 machine_not_found다."""
    _blocked_candidate(monkeypatch)
    for machine in ("m_b", "m_x", "m_u"):
        out = st.run(
            store, world["org"], world["a"], "builtin:skill_install_target_own",
            {"repo": "acme/doc-helper", "skill_path": "skills/a", "machine_id": world[machine]},
        )  # fmt: skip
        assert out == {"status": "machine_not_found"}
    own = st.run(
        store, world["org"], world["a"], "builtin:skill_install_target_own",
        {"repo": "acme/doc-helper", "skill_path": "skills/a", "machine_id": world["m_a"]},
    )  # fmt: skip
    assert own["handoff"]["machine_id"] == world["m_a"] and own["handoff"]["source_id"] == "codex"


def test_machine_display_name_resolves_consistently_for_list_detail_and_install(
    store: Store, world: dict
) -> None:
    base = {"machine_id": "alice-pc"}
    listed = st.run(store, world["org"], world["a"], "builtin:skill_list_own", base)
    assert listed["total"] == 2
    assert {row["machine_id"] for row in listed["items"]} == {world["m_a"]}
    detail = st.run(store, world["org"], world["a"], "builtin:skill_detail_own",
                    {**base, "source_id": "codex", "name": "doc-helper"})
    assert detail["found"] and detail["machine_id"] == world["m_a"]
    mid, source, pending = st._default_target(store, world["org"], world["a"][5:], "alice-pc", "")
    assert (mid, source, pending) == (world["m_a"], "codex", None)


def test_machine_display_names_are_scoped_and_ambiguous_names_require_selection(
    store: Store, world: dict
) -> None:
    for name in ("bob-pc", "unowned-pc", "xavier-pc"):
        out = st.run(store, world["org"], world["a"], "builtin:skill_list_own",
                     {"machine_id": name})
        assert out["machine_found"] is False
        assert st._default_target(store, world["org"], world["a"][5:], name, "")[2] == {
            "status": "machine_not_found"}
    store.create_machine(world["org"], "alice-pc", owner_user_id=world["a"][5:])
    out = st.run(store, world["org"], world["a"], "builtin:skill_list_own",
                 {"machine_id": "alice-pc"})
    assert out["status"] == "machine_required" and out["items"] == []
    assert st._default_target(store, world["org"], world["a"][5:], "alice-pc", "")[2][
        "status"] == "machine_required"
