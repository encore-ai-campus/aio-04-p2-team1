"""runtime agents API 계약 테스트."""

from __future__ import annotations

from fastapi.testclient import TestClient

from ._helpers import (  # noqa: F401
    AGENTS_URL,
    _agent_body,
    _cookie,
    _create_agent,
    _idem,
    _seed,
)


def test_agent_crud_happy_path(api_env) -> None:
    store, app, svc = api_env
    _oid, op, vw = _seed(store)
    with TestClient(app) as c:
        created = _create_agent(c, op)
        aid = created["id"]
        assert created["version"] == 1
        assert created["name"] == "support-agent"

        # viewer GET 가능.
        r = c.get(AGENTS_URL, headers=_cookie(vw))
        assert r.status_code == 200
        assert [i["id"] for i in r.json()["items"]] == [aid]

        r = c.get(f"{AGENTS_URL}/{aid}", headers=_cookie(vw))
        assert r.status_code == 200
        assert r.json()["id"] == aid

        # PATCH — operator, version 증가.
        r = c.patch(
            f"{AGENTS_URL}/{aid}",
            json={"step_budget": 20},
            headers={**_cookie(op), **_idem("k-2")},
        )
        assert r.status_code == 200, r.text
        assert r.json()["version"] == 2
        assert r.json()["step_budget"] == 20

        # DELETE — soft delete.
        r = c.delete(f"{AGENTS_URL}/{aid}", headers={**_cookie(op), **_idem("k-3")})
        assert r.status_code == 200
        assert svc.agents[aid]["enabled"] is False

        # enabled=false 필터로는 안 보인다.
        r = c.get(AGENTS_URL, params={"enabled": "false"}, headers=_cookie(vw))
        assert [i["id"] for i in r.json()["items"]] == [aid]
        r = c.get(AGENTS_URL, params={"enabled": "true"}, headers=_cookie(vw))
        assert r.json()["items"] == []


def test_agent_write_requires_operator(api_env) -> None:
    store, app, _svc = api_env
    _oid, op, vw = _seed(store)
    with TestClient(app) as c:
        created = _create_agent(c, op)
        aid = created["id"]
        # viewer의 POST/PATCH/DELETE → 403.
        assert (
            c.post(AGENTS_URL, json=_agent_body(), headers={**_cookie(vw), **_idem()}).status_code
            == 403
        )
        assert (
            c.patch(
                f"{AGENTS_URL}/{aid}", json={"name": "x"}, headers={**_cookie(vw), **_idem()}
            ).status_code
            == 403
        )
        assert (
            c.delete(f"{AGENTS_URL}/{aid}", headers={**_cookie(vw), **_idem()}).status_code == 403
        )
        # viewer GET 단건은 허용.
        assert c.get(f"{AGENTS_URL}/{aid}", headers=_cookie(vw)).status_code == 200
        # 미인증 → 401.
        assert c.get(AGENTS_URL).status_code == 401


def test_agent_mutation_requires_idempotency_key(api_env) -> None:
    store, app, _svc = api_env
    _oid, op, _vw = _seed(store)
    with TestClient(app) as c:
        r = c.post(AGENTS_URL, json=_agent_body(), headers=_cookie(op))
        assert r.status_code == 422
        assert r.json()["error"]["code"] == "idempotency_key_required"


def test_agent_validation_and_not_found(api_env) -> None:
    store, app, _svc = api_env
    _oid, op, vw = _seed(store)
    with TestClient(app) as c:
        # 필수 필드 누락 → 422.
        r = c.post(
            AGENTS_URL,
            json={"name": "x"},
            headers={**_cookie(op), **_idem("k-v1")},
        )
        assert r.status_code == 422
        # 존재하지 않는 id → 404 (다른 조직도 동일).
        assert c.get(f"{AGENTS_URL}/nope", headers=_cookie(vw)).status_code == 404
        assert (
            c.patch(
                f"{AGENTS_URL}/nope",
                json={"name": "y"},
                headers={**_cookie(op), **_idem("k-v2")},
            ).status_code
            == 404
        )
        assert (
            c.delete(f"{AGENTS_URL}/nope", headers={**_cookie(op), **_idem("k-v3")}).status_code
            == 404
        )


def test_list_pagination_params(api_env) -> None:
    store, app, svc = api_env
    _oid, op, vw = _seed(store)
    with TestClient(app) as c:
        for i in range(3):
            _create_agent(c, op, name=f"agent-{i}")
        r = c.get(AGENTS_URL, params={"limit": 2}, headers=_cookie(vw))
        assert r.status_code == 200
        body = r.json()
        assert len(body["items"]) == 2
        assert body["next_cursor"]
        # 잘못된 limit → 422.
        assert c.get(AGENTS_URL, params={"limit": "abc"}, headers=_cookie(vw)).status_code == 422
        assert c.get(AGENTS_URL, params={"limit": "0"}, headers=_cookie(vw)).status_code == 422
        # 잘못된 cursor → 422.
        assert c.get(AGENTS_URL, params={"cursor": "!!!"}, headers=_cookie(vw)).status_code == 422
