"""SV09-M1 관제 조회 도구 — 기간·필터·제외 규칙·본인/조직 범위·권한·등록."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentcenter.runtime import router
from agentcenter.runtime.conversation.setup import (
    MONITOR_ADMIN_AGENT_NAME,
    MONITOR_AGENT_NAME,
    MONITOR_TOOLS_ADMIN,
    MONITOR_TOOLS_OWN,
    ensure_builtin_agents,
    ensure_monitoring_agents,
)
from agentcenter.runtime.monitoring import queries as mq
from agentcenter.runtime.tool_policy import may_start, min_role_of
from agentcenter.runtime.tools import ToolRegistry
from agentcenter.store.db import Store

KST = timezone(timedelta(hours=9))


@pytest.fixture()
def store(tmp_path: Path):
    s = Store(tmp_path / "monitor.db")
    yield s
    s.close()


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def _seed(store: Store) -> dict:
    """조직 2개. org A: viewer 소유 머신(claude·codex), operator 소유 머신(claude),
    챗봇 자신의 runtime 실행(제외 대상). org B: 다른 조직 세션(제외 대상)."""
    now = datetime.now(UTC)
    oid = str(store.create_organization("MonOrg")["id"])
    other = str(store.create_organization("OtherOrg")["id"])
    uid = str(store.upsert_oidc_user("https://idp.test", "mon-u", display_name="u")["id"])
    opid = str(store.upsert_oidc_user("https://idp.test", "mon-op", display_name="op")["id"])
    store.ensure_membership(oid, uid, role="viewer")
    store.ensure_membership(oid, opid, role="operator")
    m = store.create_machine(oid, "dev-pc", owner_user_id=uid)
    ops_m = store.create_machine(oid, "ops-pc", owner_user_id=opid)
    claude = store.create_agent(oid, machine_id=str(m["id"]), client_name="claude-code")
    codex = store.create_agent(oid, machine_id=str(m["id"]), client_name="codex")
    ops = store.create_agent(oid, machine_id=str(ops_m["id"]), client_name="claude-desktop")
    runtime_mirror = store.create_agent(oid, client_name="runtime:abc", registration_mode="manual")
    foreign = store.create_agent(other, client_name="claude-code")

    def session(agent, title, started, ended=None):
        s = store.create_agent_session(
            str(agent["organization_id"]),
            agent_id=str(agent["id"]),
            external_session_id=title,
            title=title,
            started_at=_iso(started),
        )
        if ended is not None:
            store.touch_agent_session(str(s["id"]), ended_at=_iso(ended))
        return str(s["id"])

    old = session(claude, "오래된 작업", now - timedelta(days=10), now - timedelta(days=10))
    recent = session(claude, "로그인 버그 수정 " + "가" * 200, now - timedelta(hours=2))
    cx = session(codex, "결제 모듈 리팩터링", now - timedelta(hours=3), now - timedelta(hours=1))
    op_s = session(ops, "운영자 배포 점검", now - timedelta(hours=1))
    rt = session(runtime_mirror, "챗봇 질문", now - timedelta(minutes=5))
    fs = session(foreign, "다른 조직 작업", now - timedelta(hours=1))

    def run(org, sid, status, minutes_ago, origin=""):
        r = store.create_run(
            org,
            session_id=sid,
            external_run_id=f"{sid}-{status}-{minutes_ago}",
            status=status,
            response_model="claude-sonnet-5-5",
            last_observed_at=_iso(now - timedelta(minutes=minutes_ago)),
        )
        if origin:
            with store.tx() as c:
                c.execute("UPDATE runs SET origin=? WHERE id=?", (origin, r["id"]))
        return str(r["id"])

    own_run = run(oid, recent, "failed", 30)
    run(oid, recent, "completed", 60)
    run(oid, cx, "running", 10)
    run(oid, old, "completed", 60 * 24 * 10)
    op_run = run(oid, op_s, "completed", 15)
    rt_run = run(oid, rt, "completed", 5, origin="runtime")
    run(other, fs, "failed", 20)
    store.insert_usage_record(
        organization_id=oid, run_id=rt_run, event_id="e0", input_tokens=10, output_tokens=5
    )
    store.insert_usage_record(
        organization_id=oid, run_id=op_run, event_id="e3", input_tokens=100, output_tokens=50
    )
    return {
        "oid": oid,
        "uid": uid,
        "viewer": f"user:{uid}",
        "operator": f"user:{opid}",
        "own_run": own_run,
    }


def test_period_day_offset_and_last_days_use_local_calendar() -> None:
    now = datetime(2026, 12, 10, 1, 30, tzinfo=UTC)  # KST 10:30
    y = mq.period({"day_offset": 1}, default_days=7, now=now, tz=KST)
    assert y["label"] == "2026-12-09"
    assert y["from"] == "2026-12-08T15:00:00+00:00" and y["to"] == "2026-12-09T15:00:00+00:00"
    w = mq.period({"last_days": 3}, default_days=7, now=now, tz=KST)
    assert w["label"] == "최근 3일" and w["to"] == now.isoformat()
    assert mq.period({}, default_days=7, now=now, tz=KST)["label"] == "최근 7일"
    with pytest.raises(ValueError):
        mq.period({"day_offset": 31}, default_days=7, now=now, tz=KST)
    # '최근 N일'은 지금 시각을 포함한다 — 조회 직전 기록이 시계 해상도로 같은 시각이어도 센다.
    assert mq._upper({"last_days": 1}) == "<=" and mq._upper({}) == "<="
    assert mq._upper({"day_offset": 1}) == "<"  # 하루 단위는 다음 날 0시 미포함


def test_own_sessions_are_limited_to_owned_machines(store) -> None:
    d = _seed(store)
    out = mq.list_sessions(store, d["oid"], d["viewer"], {"last_days": 1}, scope="own")
    titles = [s["title"] for s in out["sessions"]]
    assert out["scope"] == "own" and out["owned_machines"] == 1
    assert out["total"] == 2 and len(titles) == 2  # 운영자 머신·챗봇·타 조직·10일 전 제외
    assert all("운영자" not in t and "챗봇" not in t and "다른 조직" not in t for t in titles)
    assert any(t.startswith("로그인 버그 수정") and t.endswith("…") for t in titles)
    assert all(len(t) <= mq.TITLE_LIMIT for t in titles)

    args = {"last_days": 2, "client": "claude"}
    claude = mq.list_sessions(store, d["oid"], d["viewer"], args, scope="own")
    assert [s["client"] for s in claude["sessions"]] == ["claude-code"]
    found = mq.list_sessions(store, d["oid"], d["viewer"], {"title_contains": "결제"}, scope="own")
    assert [s["status"] for s in found["sessions"]] == ["ended"]
    month = mq.list_sessions(store, d["oid"], d["viewer"], {"last_days": 30}, scope="own")
    assert month["total"] == 3


def test_admin_sessions_cover_the_organization(store) -> None:
    d = _seed(store)
    org = mq.list_sessions(store, d["oid"], d["operator"], {"last_days": 1}, scope="admin")
    assert org["scope"] == "organization" and "owned_machines" not in org
    assert org["total"] == 3  # 두 사용자 머신 모두, 챗봇·타 조직은 제외
    mine = mq.list_sessions(store, d["oid"], d["operator"], {"last_days": 1}, scope="own")
    assert [s["title"] for s in mine["sessions"]] == ["운영자 배포 점검"]


def test_runs_count_statuses_without_chatbot_runs(store) -> None:
    d = _seed(store)
    out = mq.list_runs(store, d["oid"], d["viewer"], {"last_days": 1}, scope="own")
    assert out["status_counts"] == {"failed": 1, "completed": 1, "running": 1}
    assert out["total"] == 3
    args = {"last_days": 1, "status": "failed"}
    failed = mq.list_runs(store, d["oid"], d["viewer"], args, scope="own")
    assert failed["shown"] == 1 and failed["runs"][0]["session_title"].startswith("로그인")
    assert failed["status_counts"]["completed"] == 1  # 건수는 상태 필터와 무관한 전체
    with pytest.raises(ValueError):
        mq.list_runs(store, d["oid"], d["viewer"], {"status": "exploded"}, scope="own")
    org = mq.list_runs(store, d["oid"], d["operator"], {"last_days": 1}, scope="admin")
    assert org["status_counts"] == {"failed": 1, "completed": 2, "running": 1}


def test_runs_states_follow_dashboard_and_stale_rules(store) -> None:
    """대시보드 '작업 중·대기·종료'와 정체 큐 기준, 대시보드가 숨기는 행 제외."""
    d = _seed(store)
    now = datetime.now(UTC)
    dev = next(m for m in store.list_machines(d["oid"]) if m["name"] == "dev-pc")
    claude = next(
        a for a in store.list_agents(d["oid"])
        if a["client_name"] == "claude-code" and a["machine_id"] == dev["id"]
    )  # fmt: skip
    host = store.create_agent(d["oid"], machine_id=str(dev["id"]), client_name="local-agent")

    def session(agent, key):
        return str(
            store.create_agent_session(
                d["oid"], agent_id=str(agent["id"]), external_session_id=key, title=key,
                started_at=_iso(now - timedelta(hours=1)),
            )["id"]
        )  # fmt: skip

    live = session(claude, "진행 중 작업")
    host_s = session(host, "host:dev-pc")

    def run(sid, status, minutes_ago, model="claude-sonnet-5-5"):
        store.create_run(
            d["oid"], session_id=sid, external_run_id=f"{sid}-{status}-{minutes_ago}-{model}",
            status=status, response_model=model,
            last_observed_at=_iso(now - timedelta(minutes=minutes_ago)),
        )  # fmt: skip

    run(live, "running", 5)  # 작업 중
    run(live, "idle", 120)  # 대기 + 정체(30분 넘게 활동 없음)
    run(live, "running", 60 * 24 * 3)  # 작업 중 + 정체, '최근 1일' 밖
    run(live, "running", 5, model="codex-auto-review")  # Codex 내부 자동 리뷰 — 제외
    run(host_s, "idle", 5)  # 호스트 수집기 — 제외

    out = mq.list_runs(store, d["oid"], d["viewer"], {"last_days": 1}, scope="own")
    # 시드의 결제 모듈 세션은 끝났으므로 그 running run은 대시보드처럼 '종료'로 센다.
    assert out["status_counts"] == {"failed": 1, "completed": 1, "running": 2, "idle": 1}
    assert out["state_counts"] == {"working": 1, "waiting": 1, "ended": 3}
    assert out["stale_count"] == 1
    ended_running = [r for r in out["runs"] if r["status"] == "running" and r["state"] == "ended"]
    assert [r["session_title"] for r in ended_running] == ["결제 모듈 리팩터링"]

    # 기간 없이 '작업 중'을 물으면 현재 상태로 본다(대시보드와 같은 범위, 오래된 정체 포함).
    cur = mq.list_runs(store, d["oid"], d["viewer"], {"state": "working"}, scope="own")
    assert cur["period"]["label"].startswith("현재 상태")
    assert [(r["state"], r["stale"]) for r in cur["runs"]] == [
        ("working", False),
        ("working", True),
    ]
    assert cur["state_counts"]["working"] == 2 and cur["stale_count"] == 2
    stale = mq.list_runs(store, d["oid"], d["viewer"], {"state": "stale"}, scope="own")
    assert sorted(r["status"] for r in stale["runs"]) == ["idle", "running"]
    args = {"state": "working", "last_days": 1}  # 기간을 주면 기간 안에서만
    assert mq.list_runs(store, d["oid"], d["viewer"], args, scope="own")["shown"] == 1
    args = {"state": "ended", "last_days": 1}
    assert mq.list_runs(store, d["oid"], d["viewer"], args, scope="own")["shown"] == 3
    with pytest.raises(ValueError):
        mq.list_runs(store, d["oid"], d["viewer"], {"state": "bogus"}, scope="own")

    # 세션 목록도 대시보드 세션 내역처럼 호스트 수집기 세션을 뺀다.
    sessions = mq.list_sessions(store, d["oid"], d["viewer"], {"last_days": 1}, scope="own")
    assert "host:dev-pc" not in [s["title"] for s in sessions["sessions"]]
    assert sessions["total"] == 3  # 시드 2개 + 진행 중 작업


def test_usage_totals_cached_subset_cost_and_scope(store) -> None:
    d = _seed(store)
    store.insert_usage_record(
        organization_id=d["oid"], run_id=d["own_run"], event_id="e1", input_tokens=1000,
        output_tokens=200, cached_tokens=600, estimated_cost="0.0100", currency="USD",
    )  # fmt: skip
    store.insert_usage_record(
        organization_id=d["oid"], run_id=d["own_run"], event_id="e2", input_tokens=None,
        output_tokens=None,
    )  # fmt: skip
    own = mq.usage_summary(store, d["oid"], d["viewer"], {"last_days": 1}, scope="own")
    t = own["totals"]
    assert own["scope"] == "own"
    assert t["records"] == 2  # 본인 머신 run의 기록만(운영자 머신·챗봇 기록 제외)
    assert t["total_tokens"] == 1200  # cached는 입력의 부분집합 — 더하지 않는다
    assert t["estimated_cost"]["USD"].startswith("0.0100")
    assert own["records_without_cost"] >= 1  # 미수집 토큰 행은 비용 없음으로 센다
    assert own["by_model"][0]["name"] == "claude-sonnet-5-5"
    org = mq.usage_summary(store, d["oid"], d["operator"], {"last_days": 1}, scope="admin")
    assert org["totals"]["records"] == 4 and org["totals"]["total_tokens"] == 1365


def test_scope_rechecks_identity_role_and_membership(store) -> None:
    d = _seed(store)
    with pytest.raises(PermissionError):  # viewer는 조직 범위를 쓸 수 없다
        mq.list_runs(store, d["oid"], d["viewer"], {}, scope="admin")
    with pytest.raises(PermissionError):  # 본인 범위는 로그인 신원이 필요하다
        mq.list_runs(store, d["oid"], "apikey:ops", {}, scope="own")
    assert mq.list_runs(store, d["oid"], "apikey:ops", {}, scope="admin")["total"] >= 0
    with pytest.raises(ValueError):
        mq.list_runs(store, d["oid"], d["viewer"], {}, scope="everything")
    with store.tx() as c:
        c.execute("UPDATE memberships SET status='removed' WHERE user_id=?", (d["uid"],))
    with pytest.raises(PermissionError):
        mq.list_sessions(store, d["oid"], d["viewer"], {}, scope="own")


def test_policy_follows_tool_grades() -> None:
    own = {"name": MONITOR_AGENT_NAME, "tools": json.dumps(MONITOR_TOOLS_OWN)}
    admin = {"name": MONITOR_ADMIN_AGENT_NAME, "tools": json.dumps(MONITOR_TOOLS_ADMIN)}
    assert all(min_role_of(t) == "viewer" for t in MONITOR_TOOLS_OWN)
    assert all(min_role_of(t) == "operator" for t in MONITOR_TOOLS_ADMIN)
    # 본인용: 로그인 세션이면 viewer도, 신원 없는 API 키는 operator라도 불가.
    assert may_start(own, role="viewer", scope_kind="session")
    assert may_start(own, role="operator", scope_kind="session")
    assert not may_start(own, role="operator", scope_kind="api_key")
    # 조직용: operator만. 신원이 필요 없으므로 API 키 operator(로컬 loopback 포함)도 가능.
    assert not may_start(admin, role="viewer", scope_kind="session")
    assert may_start(admin, role="operator", scope_kind="session")
    assert may_start(admin, role="operator", scope_kind="api_key")
    # 같은 도구를 붙인 임의 이름 에이전트는 viewer에게 열지 않는다.
    custom = {"name": "My Monitor", "tools": json.dumps(MONITOR_TOOLS_OWN)}
    assert not may_start(custom, role="viewer", scope_kind="session")


def test_router_orders_own_routes_before_org_routes() -> None:
    def agent(name, tools):
        return {"id": f"id-{name}", "name": name, "tools": json.dumps(tools)}

    agents = [
        agent("Conversation Assistant", ["conversation_read_own", "conversation_search_own"]),
        agent(MONITOR_AGENT_NAME, MONITOR_TOOLS_OWN),
        agent(MONITOR_ADMIN_AGENT_NAME, MONITOR_TOOLS_ADMIN),
        agent("Conversation Administrator", ["conversation_read_admin"]),
    ]
    viewer = router.candidates_for(agents, role="viewer", scope_kind="session")
    assert [c.route.key for c in viewer] == ["conversation_own", "monitoring_own"]
    op = router.candidates_for(agents, role="operator", scope_kind="session")
    assert [c.route.key for c in op] == [
        "conversation_own",
        "monitoring_own",
        "monitoring_org",
        "conversation_org",
    ]
    key = router.candidates_for(agents, role="operator", scope_kind="api_key")
    assert [c.route.key for c in key] == ["monitoring_org", "conversation_org"]
    pick = router.choose_route(
        None, "어제 세션 제목", viewer, llm_choice=lambda *a: "monitoring_own"
    )
    assert pick.candidate.route.key == "monitoring_own" and pick.method == "llm"
    bad = router.choose_route(None, "q", viewer, llm_choice=lambda *a: "monitoring_org")
    assert bad.candidate.route.key == "conversation_own" and bad.method == "fallback"
    assert {MONITOR_AGENT_NAME, MONITOR_ADMIN_AGENT_NAME} <= router.BUILTIN_AGENT_NAMES


def test_ensure_is_idempotent_and_registry_runs_monitor_tools(store) -> None:
    d = _seed(store)
    first = ensure_builtin_agents(store, d["oid"], "m")
    again = ensure_builtin_agents(store, d["oid"], "m")
    assert first == again and first["agent_monitor"] and first["agent_monitor_admin"]
    defs = {a["name"]: dict(a) for a in store.list_agent_definitions(d["oid"])}

    own = ToolRegistry(store, organization_id=d["oid"], agent_def=defs[MONITOR_AGENT_NAME])
    assert own.names() == sorted(MONITOR_TOOLS_OWN)
    out = own.execute("monitor_runs_own", {"last_days": 1}, run_ctx={"actor": d["viewer"]})
    assert out.ok, out.error
    assert json.loads(out.content)["total"] == 3
    denied = own.execute("monitor_runs_own", {"day_offset": 99}, run_ctx={"actor": d["viewer"]})
    assert not denied.ok  # 스키마 범위 밖 인자는 실행하지 않는다
    assert not own.execute("monitor_runs_admin", {}, run_ctx={"actor": d["viewer"]}).ok

    admin = ToolRegistry(store, organization_id=d["oid"], agent_def=defs[MONITOR_ADMIN_AGENT_NAME])
    org = admin.execute("monitor_runs_admin", {"last_days": 1}, run_ctx={"actor": "apikey:ops"})
    assert org.ok, org.error
    assert json.loads(org.content)["total"] == 4


def test_ensure_syncs_builtin_tool_schema_and_upgrades_untouched_prompts(store) -> None:
    from agentcenter.runtime.conversation import setup

    d = _seed(store)
    ids = ensure_monitoring_agents(store, d["oid"], "m")
    # 새 인자(state)가 생기기 전 형식으로 저장된 도구 행 → 다음 준비 때 코드 정의로 맞춘다.
    tool = store.get_runtime_tool(ids["tool_monitor_runs_own"])
    old_schema = json.loads(tool["input_schema"])
    old_schema["properties"].pop("state")
    store.update_runtime_tool(
        str(tool["id"]), fields={"input_schema": old_schema, "description": "old"}
    )
    # 프롬프트: 첫 기본값 그대로면 새 기본값으로, 운영자가 고친 값은 그대로 둔다.
    store.update_agent_definition(
        ids["agent_monitor"], fields={"system_prompt": setup._PROMPT_MONITOR_V1[MONITOR_AGENT_NAME]}
    )
    store.update_agent_definition(ids["agent_monitor_admin"], fields={"system_prompt": "custom"})

    assert ensure_monitoring_agents(store, d["oid"], "m") == ids
    synced = store.get_runtime_tool(ids["tool_monitor_runs_own"])
    assert "state" in json.loads(synced["input_schema"])["properties"]
    assert synced["description"] == setup._TOOL_DEFS["monitor_runs_own"][0]
    own = store.get_agent_definition(ids["agent_monitor"])["system_prompt"]
    assert own == setup._PROMPT_MONITOR_OWN and "state_counts" in own
    assert store.get_agent_definition(ids["agent_monitor_admin"])["system_prompt"] == "custom"

    defs = {a["name"]: dict(a) for a in store.list_agent_definitions(d["oid"])}
    reg = ToolRegistry(store, organization_id=d["oid"], agent_def=defs[MONITOR_AGENT_NAME])
    out = reg.execute("monitor_runs_own", {"state": "working"}, run_ctx={"actor": d["viewer"]})
    assert out.ok, out.error


def test_ensure_refuses_to_overwrite_a_different_monitor_agent(store) -> None:
    d = _seed(store)
    store.create_agent_definition(
        d["oid"], name=MONITOR_AGENT_NAME, description="", system_prompt="custom",
        model="m", tools=["monitor_runs_own"], step_budget=3,
    )  # fmt: skip
    with pytest.raises(ValueError):
        ensure_monitoring_agents(store, d["oid"], "m")


# ---- 2026-12-11 관리자 사용자별 조회(조직 안 사용자 아이디 기준) ----


def test_admin_can_filter_by_member_id_and_sees_owner_per_row(store) -> None:
    d = _seed(store)
    uid = d["uid"]
    store.insert_usage_record(
        organization_id=d["oid"], run_id=d["own_run"], event_id="e1", input_tokens=1000,
        output_tokens=200, estimated_cost="0.0100", currency="USD",
    )  # fmt: skip
    one = mq.list_sessions(store, d["oid"], d["operator"], {"owner": uid}, scope="admin")
    assert one["filtered_owner"] == {"user_id": uid, "name": "u", "owned_machines": 1}
    assert one["total"] == 2  # viewer 머신 세션만(7일 안: 로그인 버그·결제 모듈)
    assert {s["owner"]["user_id"] for s in one["sessions"]} == {uid}
    org = mq.list_runs(store, d["oid"], d["operator"], {"last_days": 1}, scope="admin")
    names = {r["owner"]["name"] for r in org["runs"]}
    assert {"u", "op"} <= names  # 조직 결과는 행마다 소유자가 붙는다
    usage = mq.usage_summary(store, d["oid"], d["operator"], {"last_days": 1}, scope="admin")
    by = {o["name"]: o for o in usage["by_owner"]}
    assert by["u"]["user_id"] == uid and by["u"]["total_tokens"] == 1200
    assert by["op"]["total_tokens"] == 150
    assert by["(소유자 미지정)"]["total_tokens"] == 15  # 소유자 없는 머신(챗봇 미러)
    only_u = mq.usage_summary(
        store, d["oid"], d["operator"], {"last_days": 1, "owner": uid}, scope="admin"
    )
    assert only_u["totals"]["total_tokens"] == 1200 and only_u["by_owner"][0]["user_id"] == uid
    # 본인 범위 결과에는 소유자 필드를 붙이지 않는다(항상 본인).
    own = mq.list_sessions(store, d["oid"], d["viewer"], {}, scope="own")
    assert all("owner" not in s for s in own["sessions"]) and "by_owner" not in mq.usage_summary(
        store, d["oid"], d["viewer"], {}, scope="own"
    )


def test_owner_filter_rejects_non_members_and_own_scope_ignores_it(store) -> None:
    d = _seed(store)
    outsider = str(store.upsert_oidc_user("https://idp.test", "outsider")["id"])
    with pytest.raises(ValueError):
        mq.list_runs(store, d["oid"], d["operator"], {"owner": outsider}, scope="admin")
    # 본인 범위는 owner를 주어도 질문한 사용자 본인으로 고정된다.
    own = mq.list_sessions(store, d["oid"], d["viewer"], {"owner": "x"}, scope="own")
    assert own["scope"] == "own" and own["total"] == 2


def test_list_members_is_operator_only_and_searchable(store) -> None:
    d = _seed(store)
    with pytest.raises(PermissionError):
        mq.list_members(store, d["oid"], d["viewer"], {}, scope="admin")
    with pytest.raises(ValueError):
        mq.list_members(store, d["oid"], d["viewer"], {}, scope="own")
    every = mq.list_members(store, d["oid"], d["operator"], {}, scope="admin")
    assert every["total"] == 2
    u = next(m for m in every["members"] if m["user_id"] == d["uid"])
    assert u == {
        "user_id": d["uid"], "name": "u", "email": "", "role": "viewer", "status": "active",
        "owned_machines": 1,
    }  # fmt: skip
    ops = mq.list_members(store, d["oid"], d["operator"], {"role": "operator"}, scope="admin")
    assert [m["name"] for m in ops["members"]] == ["op"]
    assert (
        mq.list_members(store, d["oid"], d["operator"], {"query": "O"}, scope="admin")["total"] == 1
    )  # 대소문자 무시, "op"만


def test_members_tool_is_declared_registered_and_runs(store) -> None:
    from agentcenter.runtime import progress
    from agentcenter.runtime.conversation.setup import _ensure_tool

    d = _seed(store)
    assert min_role_of("org_members_admin") == "operator"
    _ensure_tool(store, d["oid"], "org_members_admin")
    for name in MONITOR_TOOLS_ADMIN:
        _ensure_tool(store, d["oid"], name)
    tools = {t["name"]: dict(t) for t in store.list_runtime_tools(d["oid"])}
    usage_schema = json.loads(tools["monitor_usage_admin"]["input_schema"])
    assert "owner" in usage_schema["properties"]
    agent = store.create_agent_definition(
        d["oid"], name="t", description="", system_prompt="p", model="m",
        tools=["org_members_admin", "monitor_usage_admin"], step_budget=4,
    )  # fmt: skip
    reg = ToolRegistry(store, organization_id=d["oid"], agent_def=dict(agent))
    out = reg.execute("org_members_admin", {"query": "u"}, run_ctx={"actor": d["operator"]})
    assert out.ok, out.error
    assert json.loads(out.content)["members"][0]["user_id"] == d["uid"]
    bad = reg.execute("monitor_usage_admin", {"owner": 3}, run_ctx={"actor": d["operator"]})
    assert not bad.ok  # 스키마상 owner는 문자열(아이디)
    assert progress.tool_label("org_members_admin") == "조직 구성원을 조회하는 중"
    assert progress.tool_label("monitor_usage_own") == "사용량을 조회하는 중"


# ---- 2026-12-11 세션 상세 ----


def _step(store, d, run_id, key, name, status, *, ms=None, error=None, n=0):
    now = datetime.now(UTC).isoformat()
    payload = {"step_key": key, "name": name, "kind": "tool", "status": status,
               "duration_ms": ms, "error": error, "result_summary": "비밀-요약-7731",
               "doing": "모델 출력 요약 비밀-7731"}  # fmt: skip
    store.insert_event(
        organization_id=d["oid"], connector_id="", event_id=f"{run_id}-{key}-{n}",
        resolved_run_id=run_id, type="run_step", occurred_at=now, received_at=now,
        payload=json.dumps(payload, ensure_ascii=False),
    )  # fmt: skip


def test_session_detail_collects_runs_steps_and_usage(store) -> None:
    d = _seed(store)
    sid = str(store.get_run(d["own_run"])["session_id"])
    _step(store, d, d["own_run"], "a", "exec", "running", n=0)
    _step(store, d, d["own_run"], "a", "exec", "completed", ms=1000, n=1)  # 같은 단계 갱신
    _step(store, d, d["own_run"], "b", "read", "failed", ms=200, error="boom: file missing")
    store.insert_usage_record(
        organization_id=d["oid"], run_id=d["own_run"], event_id="u1",
        input_tokens=300, output_tokens=40,
    )  # fmt: skip
    out = mq.session_detail(store, d["oid"], d["viewer"], {"session_id": sid}, scope="own")
    assert out["scope"] == "own" and "owner" not in out["session"]
    assert out["session"]["title"].startswith("로그인 버그 수정")
    assert out["runs"]["total"] == 2
    assert out["runs"]["status_counts"] == {"failed": 1, "completed": 1}
    assert out["tool_steps"]["total"] == 2 and out["tool_steps"]["failed"] == 1
    exec_ = next(t for t in out["tool_steps"]["by_tool"] if t["name"] == "exec")
    assert exec_ == {"name": "exec", "calls": 1, "failed": 0, "avg_duration_ms": 1000}
    assert out["tool_steps"]["recent_failures"][0]["tool"] == "read"
    assert out["tool_steps"]["recent_failures"][0]["error"] == "boom: file missing"
    assert out["usage"]["total_tokens"] == 340 and out["usage"]["records"] == 1
    failed = next(r for r in out["recent_runs"] if r["run_id"] == d["own_run"])
    assert failed["tool_steps"] == 2 and failed["failed_steps"] == 1 and failed["tokens"] == 340
    assert "비밀-" not in json.dumps(out, ensure_ascii=False)  # 출력 요약·결과 요약은 내보내지 않음


def test_session_detail_respects_scope_and_hides_other_sessions(store) -> None:
    d = _seed(store)
    ops = mq.list_sessions(store, d["oid"], d["operator"], {"last_days": 1}, scope="admin")
    op_sid = next(s["session_id"] for s in ops["sessions"] if s["title"] == "운영자 배포 점검")
    with pytest.raises(ValueError, match="session not found"):  # 다른 사람 세션은 없는 것과 같게
        mq.session_detail(store, d["oid"], d["viewer"], {"session_id": op_sid}, scope="own")
    with pytest.raises(ValueError, match="session not found"):  # 없는 세션
        mq.session_detail(store, d["oid"], d["viewer"], {"session_id": "nope"}, scope="own")
    with pytest.raises(PermissionError):  # viewer는 조직 범위 불가
        mq.session_detail(store, d["oid"], d["viewer"], {"session_id": op_sid}, scope="admin")
    out = mq.session_detail(store, d["oid"], d["operator"], {"session_id": op_sid}, scope="admin")
    assert out["scope"] == "organization" and out["session"]["owner"]["name"] == "op"
    assert out["usage"]["total_tokens"] == 150


def test_session_detail_excludes_chatbot_sessions(store) -> None:
    d = _seed(store)
    with store.tx() as c:
        rt = dict(c.execute(
            "SELECT s.id FROM agent_sessions s JOIN agents a ON a.id=s.agent_id"
            " WHERE a.client_name LIKE 'runtime:%'"
        ).fetchone())["id"]  # fmt: skip
    with pytest.raises(ValueError, match="session not found"):
        mq.session_detail(store, d["oid"], d["operator"], {"session_id": rt}, scope="admin")


def test_session_detail_tool_is_declared_and_runs(store) -> None:
    from agentcenter.runtime import assistant_spec as spec
    from agentcenter.runtime import progress
    from agentcenter.runtime.assistant_graph import ensure_assistant_agent
    from agentcenter.runtime.tool_policy import USER_BOUND_TOOLS

    d = _seed(store)
    assert "monitor_session_detail_own" in spec.tools_for_role("viewer")
    assert "monitor_session_detail_admin" not in spec.tools_for_role("viewer")
    assert "monitor_session_detail_admin" in spec.tools_for_role("operator")
    assert min_role_of("monitor_session_detail_own") == "viewer"
    assert min_role_of("monitor_session_detail_admin") == "operator"
    assert "monitor_session_detail_own" in USER_BOUND_TOOLS
    assert progress.tool_label("monitor_session_detail_own") == "세션 상세를 조회하는 중"
    ensure_assistant_agent(store, d["oid"], "fake-model")
    sid = str(store.get_run(d["own_run"])["session_id"])
    reg = ToolRegistry(
        store, organization_id=d["oid"],
        agent_def={"tools": ["monitor_session_detail_own", "monitor_runs_own"]},
    )  # fmt: skip
    res = reg.execute(
        "monitor_session_detail_own", {"session_id": sid},
        run_ctx={"organization_id": d["oid"], "actor": d["viewer"]},
    )  # fmt: skip
    assert res.ok, res.error
    assert json.loads(res.content)["session"]["session_id"] == sid
    missing = reg.execute(
        "monitor_session_detail_own", {}, run_ctx={"actor": d["viewer"]}
    )  # session_id는 필수
    assert not missing.ok
    runs = reg.execute("monitor_runs_own", {"last_days": 1}, run_ctx={"actor": d["viewer"]})
    listed = {r["session_id"] for r in json.loads(runs.content)["runs"]}
    assert sid in listed  # 실행 목록에서 세션 상세로 이어 갈 수 있음


def test_title_filter_keeps_underscore_as_a_literal(store) -> None:
    d = _seed(store)
    with store.tx() as c:
        agent_id = dict(
            c.execute("SELECT id FROM agents WHERE client_name='claude-code' AND organization_id=?",
                      (d["oid"],)).fetchone()
        )["id"]  # fmt: skip
    now = _iso(datetime.now(UTC))
    for title in ("261210_데모수행", "261210X데모수행"):
        store.create_agent_session(
            d["oid"], agent_id=agent_id, external_session_id=title, title=title, started_at=now
        )
    out = mq.list_sessions(
        store, d["oid"], d["viewer"], {"title_contains": "261210_데모"}, scope="own"
    )
    assert [s["title"] for s in out["sessions"]] == ["261210_데모수행"]
    pct = mq.list_sessions(store, d["oid"], d["viewer"], {"title_contains": "%"}, scope="own")
    assert pct["total"] == 0  # '%'도 글자 그대로


# ---- 2026-12-12 날짜 범위(date_from·date_to) ----


def test_date_range_uses_local_calendar_and_inclusive_days() -> None:
    now = datetime(2026, 12, 12, 3, 0, tzinfo=UTC)  # KST 12:00(토)
    month = mq.period({"date_from": "2026-12-01", "date_to": "2026-12-12"},
                      default_days=7, now=now, tz=KST)  # fmt: skip
    assert month["label"] == "2026-12-01 ~ 2026-12-12"
    assert month["from"] == "2026-11-30T15:00:00+00:00" and month["to"] == now.isoformat()
    assert mq._upper({"date_to": "2026-12-12"}, now=now, tz=KST) == "<="  # 오늘까지면 지금 포함
    last = mq.period({"date_from": "2026-11-01", "date_to": "2026-11-30"},
                     default_days=7, now=now, tz=KST)  # fmt: skip
    assert last["from"] == "2026-10-31T15:00:00+00:00" and last["to"] == "2026-11-30T15:00:00+00:00"
    assert mq._upper({"date_to": "2026-11-30"}, now=now, tz=KST) == "<"  # 다음 날 0시 미포함
    one = mq.period({"date_from": "2026-12-09"}, default_days=7, now=now, tz=KST)
    assert one["label"] == "2026-12-09" and one["to"] == "2026-12-09T15:00:00+00:00"
    assert "upper" not in month  # 결과로 나가는 period에는 내부 연산자를 싣지 않는다


@pytest.mark.parametrize(
    ("args", "msg"),
    [
        ({"date_from": "2026/12/01"}, "YYYY-MM-DD"),
        ({"date_from": "2026-12-05", "date_to": "2026-12-01"}, "after"),
        ({"date_from": "2026-12-13"}, "future"),
        ({"date_from": "2026-08-01", "date_to": "2026-08-02"}, "within 90"),
        ({"date_from": "2026-10-01", "date_to": "2026-11-30"}, "at most 31"),
        ({"date_from": "2026-12-01", "day_offset": 1}, "combined"),
        ({"date_to": "2026-12-01", "last_days": 3}, "combined"),
    ],
)
def test_date_range_rejects_bad_input(args, msg) -> None:
    now = datetime(2026, 12, 12, 3, 0, tzinfo=UTC)
    with pytest.raises(ValueError, match=msg):
        mq.period(args, default_days=7, now=now, tz=KST)


def test_usage_accepts_longer_range_than_sessions() -> None:
    now = datetime(2026, 12, 12, 3, 0, tzinfo=UTC)
    args = {"date_from": "2026-10-01", "date_to": "2026-11-30"}  # 61일
    out = mq.period(args, default_days=1, max_days=mq.MAX_USAGE_DAYS, now=now, tz=KST)
    assert out["label"] == "2026-10-01 ~ 2026-11-30"


def test_date_range_filters_real_queries(store) -> None:
    d = _seed(store)
    today = datetime.now(UTC).astimezone().date()
    args = {"date_from": (today - timedelta(days=1)).isoformat(), "date_to": today.isoformat()}
    runs = mq.list_runs(store, d["oid"], d["viewer"], args, scope="own")
    assert runs["total"] == 3 and " ~ " in runs["period"]["label"]  # 10일 전 실행 제외
    old = (today - timedelta(days=10)).isoformat()
    past = mq.list_runs(store, d["oid"], d["viewer"], {"date_from": old}, scope="own")
    assert past["total"] == 1 and past["period"]["label"] == old
    usage = mq.usage_summary(store, d["oid"], d["operator"], args, scope="admin")
    same = mq.usage_summary(store, d["oid"], d["operator"], {"last_days": 2}, scope="admin")
    assert usage["totals"] == same["totals"]  # 시드 기록은 모두 최근 이틀 안
    # 기간을 준 working 조회는 현재 상태가 아니라 기간 조회
    w = mq.list_runs(store, d["oid"], d["viewer"], {**args, "state": "working"}, scope="own")
    assert w["period"]["label"] != "현재 상태(기간 미적용)"


def test_period_schema_offers_date_range_on_all_monitor_tools() -> None:
    from agentcenter.runtime.conversation.setup import _TOOL_DEFS

    for name in ("monitor_sessions_own", "monitor_runs_admin", "monitor_usage_own"):
        props = _TOOL_DEFS[name][1]["properties"]
        assert {"date_from", "date_to"} <= set(props), name


# ---- 1212-LG11 DB 전용 조회 도구의 쿼리 시간 제한 ----

_SLOW_SQL = (
    "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n WHERE x < 50000000) "
    "SELECT count(*) FROM n"
)


def test_query_time_limit_cancels_slow_sqlite_query_and_clears_handler(store) -> None:
    from agentcenter.runtime.tools import ToolQueryTimeout, query_time_limit

    with pytest.raises(ToolQueryTimeout, match="db_query_timeout"):
        with query_time_limit(store, 0.05):
            store._conn.execute(_SLOW_SQL).fetchone()
    # 진행 처리기가 풀려 있어야 다음 조회가 정상이다.
    assert store._conn.execute("SELECT 1").fetchone()[0] == 1
    with query_time_limit(store, 5):
        assert store._conn.execute("SELECT 2").fetchone()[0] == 2


def test_query_time_limit_skips_when_disabled_or_fake_store() -> None:
    from agentcenter.runtime.tools import query_time_limit

    class Fake:
        _pg = None

    with query_time_limit(Fake(), 1):
        pass
    with query_time_limit(object(), 1):
        pass


def test_query_time_limit_pg_sets_local_timeout_inside_transaction() -> None:
    from contextlib import contextmanager

    import psycopg

    from agentcenter.runtime.tools import ToolQueryTimeout, query_time_limit

    calls: list[str] = []

    class Conn:
        def execute(self, sql: str, params: tuple = ()):
            calls.append(sql)
            if sql == "slow":
                raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")

    class PgStore:
        _pg = True
        _conn = Conn()

        @contextmanager
        def tx(self):
            calls.append("BEGIN")
            try:
                yield self._conn
            except BaseException:
                calls.append("ROLLBACK")
                raise
            calls.append("COMMIT")

    s = PgStore()
    with query_time_limit(s, 2.5):
        s._conn.execute("fast")
    assert calls == ["BEGIN", "SET LOCAL statement_timeout = 2500", "fast", "COMMIT"]
    calls.clear()
    with pytest.raises(ToolQueryTimeout, match="2.5s"):
        with query_time_limit(s, 2.5):
            s._conn.execute("slow")
    assert calls[-1] == "ROLLBACK"


def test_monitor_tool_returns_timeout_error_without_killing_run(store, monkeypatch) -> None:
    from agentcenter.runtime import tools as tools_mod

    d = _seed(store)
    ensure_builtin_agents(store, d["oid"], "m")
    defs = {a["name"]: dict(a) for a in store.list_agent_definitions(d["oid"])}
    own = ToolRegistry(store, organization_id=d["oid"], agent_def=defs[MONITOR_AGENT_NAME])

    def slow(store_, *a, **k):
        store_._conn.execute(_SLOW_SQL).fetchone()

    monkeypatch.setattr(mq, "list_runs", slow)
    monkeypatch.setattr(tools_mod, "_tool_query_timeout", lambda: 0.05)
    out = own.execute("monitor_runs_own", {"last_days": 1}, run_ctx={"actor": d["viewer"]})
    assert not out.ok
    assert "db_query_timeout" in out.error
    # 같은 레지스트리로 다음 조회는 정상(시간 제한 기본값 복원 후).
    monkeypatch.undo()
    ok = own.execute("monitor_runs_own", {"last_days": 1}, run_ctx={"actor": d["viewer"]})
    assert ok.ok, ok.error


def test_ensure_syncs_saved_model_of_builtin_agents_to_setting(store) -> None:
    """1212-LG14 — 예전 저장 모델이 남은 기본 에이전트를 지금 설정 모델로 맞춘다."""
    d = _seed(store)
    ids = ensure_builtin_agents(store, d["oid"], "claude-haiku-5-5")
    again = ensure_builtin_agents(store, d["oid"], "gpt-4.1-mini")
    assert ids == again
    models = {str(a["name"]): str(a["model"]) for a in store.list_agent_definitions(d["oid"])}
    assert set(models.values()) == {"gpt-4.1-mini"}, models


# ---- 2026-12-13 1213-LG18 도구 추가(P1·A6·P3·A4·P5·A2·관리자 감사) ----


def _turns(store, d, n_per=2):
    """viewer 머신에 대화 턴 3개(30분 간격), operator 머신에 1개.

    기준 시각은 오늘 정오(서버 현지) — 자정 직후 실행해면 전날로 넘어가
    day_offset=0 창 밖에 놓이는 시간 의존 플레이크를 제거한다."""
    now = datetime.now(UTC).astimezone().replace(hour=12, minute=0, second=0, microsecond=0)
    with store.tx() as c:
        rows = c.execute(
            "SELECT s.id AS sid, m.id AS mid, m.owner_user_id AS owner FROM agent_sessions s "
            "JOIN agents a ON a.id=s.agent_id JOIN machines m ON m.id=a.machine_id "
            "WHERE s.organization_id=? ORDER BY s.title",
            (d["oid"],),
        ).fetchall()
    sess = {r["owner"]: (r["sid"], r["mid"]) for r in rows}
    out = []
    for owner, count in ((d["uid"], 3), (d["opid"], 1)):
        sid, mid = sess[owner]
        conn = store.create_connector(d["oid"], mid, f"hash-{owner}")
        for i in range(count):
            store.upsert_conversation_turn(
                organization_id=d["oid"], agent_id="a", agent_session_id=sid,
                connector_id=str(conn["id"]), turn_key=f"{owner}-{i}", retention_days=30,
                fields={"turn_no": i + 1, "user_text": f"질문 {owner[:4]} {i}",
                        "commentary_text": "", "final_answer_text": f"답 {i}",
                        "status": "complete", "content_hash": f"h{owner}{i}",
                        "extractor_version": "t",
                        "occurred_at": _iso(now - timedelta(minutes=30 * (count - i))),
                        "parent_external_session_id": "", "branch_turn_no": None},
            )  # fmt: skip
        out.append(sid)
    return out


def test_list_turns_orders_by_time_scopes_and_audits_admin(store) -> None:
    from agentcenter.runtime.conversation.listing import list_turns

    d = _seed(store)
    d["opid"] = d["operator"][5:]
    _turns(store, d)
    own = list_turns(store, d["oid"], d["viewer"], {"day_offset": 0}, scope="own")
    assert own["total"] == 3 and [t["turn_no"] for t in own["turns"]] == [3, 2, 1]  # 최근부터
    assert own["turns"][0]["session_title"]  # 세션 정보가 붙는다
    last = list_turns(store, d["oid"], d["viewer"], {"day_offset": 0, "order": "desc", "limit": 1},
                      scope="own")  # fmt: skip
    assert last["shown"] == 1 and last["turns"][0]["turn_no"] == 3
    noon = datetime.now(UTC).astimezone().replace(hour=12, minute=0, second=0, microsecond=0)
    window = {
        "since": _iso(noon - timedelta(minutes=75)),
        "until": _iso(noon - timedelta(minutes=45)),
    }
    timed = list_turns(store, d["oid"], d["viewer"], window, scope="own")
    assert [t["turn_no"] for t in timed["turns"]] == [2]  # 시각 구간
    with pytest.raises(ValueError):
        list_turns(store, d["oid"], d["viewer"], {**window, "day_offset": 0}, scope="own")
    org = list_turns(store, d["oid"], d["operator"], {"day_offset": 0}, scope="admin")
    assert org["total"] == 4 and all("owner" in t for t in org["turns"])
    with store.tx() as c:
        n = c.execute("SELECT COUNT(*) AS n FROM audit_logs WHERE action='conversation_list'"
                      ).fetchone()["n"]  # fmt: skip
    assert n == 1  # 관리자 조회만 기록


def test_usage_group_by_and_compare_previous(store) -> None:
    d = _seed(store)
    day = mq.usage_summary(store, d["oid"], d["operator"], {"last_days": 2, "group_by": "day"},
                           scope="admin")  # fmt: skip
    assert sum(b["records"] for b in day["by_day"]) == day["totals"]["records"]
    sess = mq.usage_summary(store, d["oid"], d["operator"],
                            {"last_days": 1, "group_by": "session"}, scope="admin")  # fmt: skip
    assert sess["by_session"][0]["session_id"] and sess["by_session"][0]["name"]
    cmp = mq.usage_summary(store, d["oid"], d["operator"],
                           {"day_offset": 0, "compare_previous": True}, scope="admin")  # fmt: skip
    assert cmp["previous_totals"]["records"] == 0
    assert cmp["change"]["total_tokens"] == (cmp["totals"]["total_tokens"] or 0)
    with pytest.raises(ValueError):
        mq.usage_summary(store, d["oid"], d["operator"], {"group_by": "x"}, scope="admin")


def test_runs_show_reasoning_effort_and_overview_is_admin_only(store) -> None:
    d = _seed(store)
    with store.tx() as c:
        c.execute("UPDATE runs SET reasoning_effort='high' WHERE id=?", (d["own_run"],))
    runs = mq.list_runs(store, d["oid"], d["viewer"], {"last_days": 1}, scope="own")
    assert any(r["reasoning_effort"] == "high" for r in runs["runs"])
    ov = mq.org_overview(store, d["oid"], d["operator"], {}, scope="admin")
    assert ov["today"]["sessions"] >= 1 and "state_counts" in ov["runs_now"]
    assert ov["collectors"]["silent_minutes"] == 30
    with pytest.raises(PermissionError):
        mq.org_overview(store, d["oid"], d["viewer"], {}, scope="admin")


def test_new_tools_are_declared_and_admin_monitor_queries_are_audited(store) -> None:
    d = _seed(store)
    ensure_builtin_agents(store, d["oid"], "m")
    names = {t["name"] for t in store.list_runtime_tools(d["oid"])}
    assert {"conversation_list_turns_own", "conversation_list_turns_admin",
            "monitor_overview_admin"} <= names  # fmt: skip
    assert min_role_of("conversation_list_turns_own") == "viewer"
    assert min_role_of("monitor_overview_admin") == "operator"
    reg = ToolRegistry(
        store,
        organization_id=d["oid"],
        agent_def={"tools": ["monitor_overview_admin", "monitor_usage_own"]},
    )
    assert reg.execute("monitor_overview_admin", {}, run_ctx={"actor": d["operator"]}).ok
    assert reg.execute("monitor_usage_own", {}, run_ctx={"actor": d["viewer"]}).ok
    with store.tx() as c:
        rows = c.execute(
            "SELECT redacted_details AS details FROM audit_logs WHERE action='monitor_admin_query'"
        ).fetchall()
    assert len(rows) == 1 and "monitor_overview_admin" in str(rows[0]["details"])
