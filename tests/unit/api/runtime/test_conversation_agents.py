"""SV07-U1 — 대화 도우미 에이전트 조회·준비 엔드포인트 시험."""

from __future__ import annotations

from fastapi.testclient import TestClient

from ._helpers import _cookie, _seed

URL = "/api/v1/runtime/conversation-agents"


def test_viewer_cannot_prepare_and_sees_nothing_before_setup(api_env) -> None:
    store, app, _svc = api_env
    _oid, op, vw = _seed(store)
    with TestClient(app) as c:
        r = c.get(URL, headers=_cookie(vw))
        assert r.status_code == 200
        assert r.json() == {
            "own": None, "admin": None, "monitor": None, "monitor_admin": None,
            "assistant": None,
            "can_prepare": False,
            "personal_available": True,
        }  # fmt: skip
        assert c.post(f"{URL}/ensure", headers=_cookie(vw)).status_code == 403
        op_view = c.get(URL, headers=_cookie(op)).json()
        assert op_view["can_prepare"] is True and op_view["own"] is None


def test_operator_ensure_is_idempotent_and_viewer_gets_only_own(api_env) -> None:
    store, app, _svc = api_env
    _oid, op, vw = _seed(store)
    with TestClient(app) as c:
        first = c.post(f"{URL}/ensure", headers=_cookie(op))
        assert first.status_code == 200, first.text
        body = first.json()
        assert body["own"]["name"] == "Conversation Assistant"
        again = c.post(f"{URL}/ensure", headers=_cookie(op)).json()
        assert again == body  # 같은 id — 중복 생성 없음
        viewer = c.get(URL, headers=_cookie(vw)).json()
        assert viewer["own"] == body["own"]
        assert viewer["admin"] is None  # 관리자 도우미 id는 viewer에게 내리지 않는다
        # 관제 도우미(SV09-M1)는 viewer도 쓰므로 id를 내린다.
        assert body["monitor"]["name"] == "Monitoring Assistant"
        assert viewer["monitor"] == body["monitor"]
        operator = c.get(URL, headers=_cookie(op)).json()
        assert operator["admin"] == body["admin"]


def test_ensure_conflict_does_not_leak_details(api_env) -> None:
    store, app, _svc = api_env
    oid, op, _vw = _seed(store)
    store.create_agent_definition(
        oid, name="Conversation Assistant", description="x", system_prompt="p",
        model="m", tools=["something_else"], step_budget=3,
    )  # fmt: skip
    with TestClient(app) as c:
        r = c.post(f"{URL}/ensure", headers=_cookie(op))
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "agent_conflict"
    assert "something_else" not in r.text


def test_api_key_is_not_a_personal_user(api_env) -> None:
    store, app, _svc = api_env
    _seed(store)
    with TestClient(app) as c:
        r = c.get(URL, headers={"X-API-Key": "test-machine-key"})
    assert r.status_code == 200 and r.json()["personal_available"] is False


def test_other_org_agents_are_not_listed(api_env) -> None:
    store, app, _svc = api_env
    _oid, op, vw = _seed(store)
    other = str(store.create_organization("OtherOrg")["id"])
    store.create_agent_definition(
        other, name="Conversation Assistant", description="x", system_prompt="p",
        model="m", tools=["conversation_read_own", "conversation_search_own"], step_budget=3,
    )  # fmt: skip
    with TestClient(app) as c:
        assert c.get(URL, headers=_cookie(vw)).json()["own"] is None
