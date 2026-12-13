"""SV08-3 — agent_id="auto" 라우팅: 후보는 호출자 권한 안에서만, 실패 시 좁은 범위."""

from __future__ import annotations

from fastapi.testclient import TestClient

from agentcenter.runtime import router
from agentcenter.runtime.assistant_graph import ASSISTANT_NAME
from agentcenter.runtime.assistant_graph import OWN_TOOLS as ASSISTANT_OWN_TOOLS
from agentcenter.runtime.router import Candidate, Route, candidates_for, choose_route

from ._helpers import RUNS_URL, _cookie, _create_agent, _idem, _seed

OWN_TOOLS = ["conversation_read_own", "conversation_search_own"]
ADMIN_TOOLS = ["conversation_read_admin", "conversation_search_admin"]
MONITOR_TOOLS = ["monitor_sessions_own", "monitor_runs_own", "monitor_usage_own"]
MONITOR_ADMIN_TOOLS = ["monitor_sessions_admin", "monitor_runs_admin", "monitor_usage_admin"]


def _prepare(c: TestClient, op: str) -> dict:
    """fake 서비스에 기본 제공 두 에이전트를 만든다(ensure 엔드포인트와 같은 이름·도구)."""
    own = _create_agent(c, op, name="Conversation Assistant", tools=OWN_TOOLS)
    admin = _create_agent(c, op, name="Conversation Administrator", tools=ADMIN_TOOLS)
    return {"own": own, "admin": admin}


def _auto(c: TestClient, who: str, task: str = "질문"):
    return c.post(
        RUNS_URL, json={"agent_id": "auto", "task": task}, headers={**_cookie(who), **_idem()}
    )


def test_viewer_is_routed_to_personal_agent_without_calling_the_model(api_env, monkeypatch) -> None:
    store, app, svc = api_env
    _oid, op, vw = _seed(store)
    calls: list[str] = []
    monkeypatch.setattr(router, "_llm_choice", lambda *a: calls.append("x") or "conversation_org")
    _no_auto_prepare(monkeypatch)  # 관제 도우미가 없는 조직 — 후보는 개인 도우미 하나
    with TestClient(app) as c:
        ids = _prepare(c, op)
        r = _auto(c, vw, "조직 전체 대화에서 찾아줘")  # 질문이 조직을 요구해도 viewer는 개인만
        assert r.status_code == 202, r.text
        body = r.json()
        assert body["route"] == {"route": "conversation_own", "method": "single"}
        assert calls == []  # 후보가 하나면 모델을 부르지 않는다
        assert svc.runs[body["run_id"]]["agent_id"] == ids["own"]["id"]


def test_operator_route_follows_classifier_and_falls_back_to_narrow(api_env, monkeypatch) -> None:
    store, app, svc = api_env
    _oid, op, _vw = _seed(store)
    _no_auto_prepare(monkeypatch)
    with TestClient(app) as c:
        ids = _prepare(c, op)
        monkeypatch.setattr(router, "_llm_choice", lambda *a: "conversation_org")
        org = _auto(c, op).json()
        assert org["route"] == {"route": "conversation_org", "method": "llm"}
        assert svc.runs[org["run_id"]]["agent_id"] == ids["admin"]["id"]

        monkeypatch.setattr(router, "_llm_choice", lambda *a: "conversation_own")
        assert _auto(c, op).json()["route"]["route"] == "conversation_own"

        for bad in (None, "nonsense", "skill_apply"):  # 실패·비정상 출력 → 가장 좁은 범위
            monkeypatch.setattr(router, "_llm_choice", lambda *a, _b=bad: _b)
            r = _auto(c, op).json()
            assert r["route"] == {"route": "conversation_own", "method": "fallback"}
            assert svc.runs[r["run_id"]]["agent_id"] == ids["own"]["id"]


def _no_auto_prepare(monkeypatch) -> None:
    """fake 서비스는 실제 ensure가 만든 행을 보지 못하므로 자동 준비를 끈다."""
    from agentcenter.api.routers.runtime import runs as runs_module

    monkeypatch.setattr(runs_module, "ensure_builtin_agents", lambda *a: {})


def _fake_ensure(svc, oid: str, calls: list[str]):
    """실제 ensure 대신 fake 서비스에 기본 에이전트를 만든다(호출 기록 포함) —
    실제 ensure_builtin_agents와 같이 레거시 네 종 + 단일 챗봇."""

    def ensure(store, org_id, model):
        calls.append(model)
        for name, tools in (
            ("Conversation Assistant", OWN_TOOLS),
            ("Conversation Administrator", ADMIN_TOOLS),
            ("Monitoring Assistant", MONITOR_TOOLS),
            ("Monitoring Administrator", MONITOR_ADMIN_TOOLS),
            (ASSISTANT_NAME, list(ASSISTANT_OWN_TOOLS)),
        ):
            svc.create_agent_definition(
                store,
                organization_id=org_id,
                actor="t",
                name=name,
                tools=tools,
                system_prompt="p",
                model=model,
            )
        return {}

    return ensure


def test_auto_prepares_builtin_agents_on_first_use(api_env, monkeypatch) -> None:
    from agentcenter.api.routers.runtime import runs as runs_module

    store, app, svc = api_env
    oid, op, vw = _seed(store)
    calls: list[str] = []
    monkeypatch.setattr(runs_module, "ensure_builtin_agents", _fake_ensure(svc, oid, calls))
    monkeypatch.setattr(router, "_llm_choice", lambda *a: "monitoring_own")
    with TestClient(app) as c:
        r = _auto(c, vw, "어제 클로드가 한 세션 제목")  # 첫 질문 — 서버가 도우미를 준비한다
        assert r.status_code == 202, r.text
        # 준비된 단일 챗봇이 있으면 영역 분류 없이 그 하나로 간다(레거시 분류는 후순위).
        assert r.json()["route"] == {"route": "assistant", "method": "single"}
        assistant = next(a for a in svc.agents.values() if a["name"] == ASSISTANT_NAME)
        assert svc.runs[r.json()["run_id"]]["agent_id"] == assistant["id"]
        assert len(calls) == 1
        assert _auto(c, vw).status_code == 202
        assert len(calls) == 1  # 이미 있으면 다시 준비하지 않는다


def test_auto_conflict_stays_409(api_env, monkeypatch) -> None:
    from agentcenter.api.routers.runtime import runs as runs_module

    store, app, svc = api_env
    _oid, _op, vw = _seed(store)

    def conflict(store, org_id, model):
        raise ValueError("differs")

    monkeypatch.setattr(runs_module, "ensure_builtin_agents", conflict)
    with TestClient(app) as c:
        r = _auto(c, vw)
        assert r.status_code == 409 and r.json()["error"]["code"] == "no_routable_agent"


def test_explicit_agent_has_no_route(api_env) -> None:
    store, app, svc = api_env
    _oid, op, vw = _seed(store)
    with TestClient(app) as c:
        ids = _prepare(c, op)
        explicit = c.post(
            RUNS_URL,
            json={"agent_id": ids["own"]["id"], "task": "q"},
            headers={**_cookie(vw), **_idem()},
        )
        assert explicit.status_code == 202 and "route" not in explicit.json()


def test_choose_route_unit_rules() -> None:
    own = Candidate(Route("a", "A", "d"), "id-a")
    org = Candidate(Route("b", "B", "d"), "id-b")
    assert choose_route(None, "q", []) is None
    assert choose_route(None, "q", [own]).method == "single"
    assert choose_route(None, "q", [own, org], llm_choice=lambda *a: "b").candidate is org
    assert choose_route(None, "q", [own, org], llm_choice=lambda *a: None).candidate is own


def test_candidates_exclude_disabled_unprepared_and_unauthorized_agents() -> None:
    import json

    def agent(name: str, tools: list[str], **over) -> dict:
        return {"id": f"id-{name}", "name": name, "tools": json.dumps(tools), **over}

    own = agent("Conversation Assistant", ["conversation_read_own", "conversation_search_own"])
    adm = agent("Conversation Administrator", ADMIN_TOOLS)
    keys = lambda cs: [c.route.key for c in cs]  # noqa: E731
    assert keys(candidates_for([own, adm], role="operator", scope_kind="session")) == [
        "conversation_own", "conversation_org",
    ]  # fmt: skip
    assert keys(candidates_for([own, adm], role="viewer", scope_kind="session")) == [
        "conversation_own"
    ]
    # API 키는 사용자 신원이 없어 개인 에이전트를 후보에서 뺀다.
    assert keys(candidates_for([own, adm], role="operator", scope_kind="api_key")) == [
        "conversation_org"
    ]
    assert candidates_for([{**own, "enabled": 0}], role="viewer", scope_kind="session") == []
    assert candidates_for([], role="operator", scope_kind="session") == []


def test_auto_prefers_single_assistant_without_calling_the_model(api_env, monkeypatch) -> None:
    """단일 챗봇 에이전트가 있으면 레거시 도우미가 함께 있어도 분류 없이 그 하나로 간다."""
    store, app, svc = api_env
    _oid, op, vw = _seed(store)
    calls: list[str] = []
    monkeypatch.setattr(router, "_llm_choice", lambda *a: calls.append("x") or "conversation_org")
    _no_auto_prepare(monkeypatch)
    with TestClient(app) as c:
        ids = _prepare(c, op)
        assistant = _create_agent(c, op, name=ASSISTANT_NAME, tools=list(ASSISTANT_OWN_TOOLS))
        for who in (vw, op):
            r = _auto(c, who, "조직 전체 대화에서 찾아줘")
            assert r.status_code == 202, r.text
            body = r.json()
            assert body["route"] == {"route": "assistant", "method": "single"}
            assert svc.runs[body["run_id"]]["agent_id"] == assistant["id"]
        assert calls == []  # 후보가 하나라 영역 분류 모델을 부르지 않는다
        assert svc.runs[body["run_id"]]["agent_id"] != ids["own"]["id"]


def test_auto_prepares_assistant_when_only_legacy_agents_exist(api_env, monkeypatch) -> None:
    """레거시 도우미만 있는 조직 — 첫 auto 요청이 단일 챗봇까지 준비하고 그쪽으로 라우팅한다."""
    from agentcenter.api.routers.runtime import runs as runs_module

    store, app, svc = api_env
    oid, op, vw = _seed(store)

    def ensure(store_, org_id, model):
        # 실제 ensure는 멱등이라 없는 것만 만든다 — 여기서는 빠진 단일 챗봇만 추가한다.
        svc.create_agent_definition(
            store_,
            organization_id=org_id,
            actor="t",
            name=ASSISTANT_NAME,
            tools=list(ASSISTANT_OWN_TOOLS),
            system_prompt="p",
            model=model,
        )
        return {}

    with TestClient(app) as c:
        _prepare(c, op)
        # 레거시 관제 도우미도 있는 상태 — 단일 챗봇만 없는 조직이라도 자동 준비가 돌아야 한다.
        _create_agent(c, op, name="Monitoring Assistant", tools=MONITOR_TOOLS)
        _create_agent(c, op, name="Monitoring Administrator", tools=MONITOR_ADMIN_TOOLS)
        monkeypatch.setattr(runs_module, "ensure_builtin_agents", ensure)
        monkeypatch.setattr(router, "_llm_choice", lambda *a: "conversation_own")
        r = _auto(c, vw, "어제 클로드가 한 세션 제목")
        assert r.status_code == 202, r.text
        assert r.json()["route"] == {"route": "assistant", "method": "single"}
        assistant = next(a for a in svc.agents.values() if a["name"] == ASSISTANT_NAME)
        assert svc.runs[r.json()["run_id"]]["agent_id"] == assistant["id"]


def test_candidates_for_prefers_assistant_and_falls_back_to_legacy() -> None:
    import json

    def agent(name: str, tools: list[str], **over) -> dict:
        return {"id": f"id-{name}", "name": name, "tools": json.dumps(tools), **over}

    own = agent("Conversation Assistant", ["conversation_read_own", "conversation_search_own"])
    adm = agent("Conversation Administrator", ADMIN_TOOLS)
    assistant = agent(ASSISTANT_NAME, list(ASSISTANT_OWN_TOOLS))
    keys = lambda cs: [c.route.key for c in cs]  # noqa: E731
    # 단일 챗봇이 시작 가능하면 후보는 그 하나 — viewer·operator 모두 분류 없이 그래프가 처리한다.
    for role in ("viewer", "operator"):
        cs = candidates_for([own, adm, assistant], role=role, scope_kind="session")
        assert keys(cs) == ["assistant"]
        assert cs[0].agent_id == f"id-{ASSISTANT_NAME}"
    # 신원 없는 API 키는 단일 챗봇(본인 범위 도구)을 시작할 수 없어 레거시 후보로 떨어진다.
    assert keys(
        candidates_for([own, adm, assistant], role="operator", scope_kind="api_key")
    ) == ["conversation_org"]
    # 꺼 둔 단일 챗봇은 없는 것으로 본다 — 레거시 라우팅을 유지한다.
    assert keys(
        candidates_for([own, adm, {**assistant, "enabled": 0}], role="viewer", scope_kind="session")
    ) == ["conversation_own"]
    # 자동 준비 트리거가 단일 챗봇을 포함해야 레거시만 있는 조직도 첫 요청에서 마련한다.
    assert ASSISTANT_NAME in router.BUILTIN_AGENT_NAMES


def test_classifier_model_falls_back_to_candidate_agent_model(monkeypatch) -> None:
    """공용 LLM 모델이 비어 있어도 후보 에이전트의 모델로 분류한다."""
    from types import SimpleNamespace

    seen: dict[str, str] = {}

    class _Client:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        def complete(self, *, model, system, user, schema=None):
            seen["model"] = model.model
            seen["max_tokens"] = model.max_tokens
            return schema(route="conversation_org"), {}

    monkeypatch.setattr("agentcenter.llm.client.OpenAICompatClient", _Client)
    cands = [
        Candidate(Route("conversation_own", "A", "d"), "i1", "haiku-x"),
        Candidate(Route("conversation_org", "B", "d"), "i2", "haiku-x"),
    ]
    settings = SimpleNamespace(llm_model="", llm_base_url="", llm_api_key="")
    assert router._llm_choice(settings, "팀 문서", cands) == "conversation_org"
    assert seen["model"] == "haiku-x"
    # 추론형 모델의 보이지 않는 추론 토큰까지 담을 상한, 같은 결과를 반복하는 재시도는 1회로.
    assert seen["max_tokens"] >= 1024 and seen["max_retries"] == 1
    # 모델을 알 수 없으면 호출하지 않는다.
    no_model = [Candidate(c.route, c.agent_id) for c in cands]
    assert router._llm_choice(settings, "q", no_model) is None
