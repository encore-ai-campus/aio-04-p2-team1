"""runtime tools API 계약 테스트."""

from __future__ import annotations

from fastapi.testclient import TestClient

from ._helpers import (  # noqa: F401
    TOOLS_URL,
    _cookie,
    _idem,
    _seed,
)


def _tool_body(**over) -> dict:
    body = {
        "name": "search_docs",
        "description": "코퍼스 검색",
        "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}},
        "executor": "builtin:echo",
        "permission_scope": "corpus:read",
        "requires_approval": False,
        "side_effect": "read",
    }
    body.update(over)
    return body


def test_tool_create_write_forces_approval(api_env) -> None:
    store, app, svc = api_env
    _oid, op, vw = _seed(store)
    with TestClient(app) as c:
        r = c.post(
            TOOLS_URL,
            json=_tool_body(side_effect="write"),
            headers={**_cookie(op), **_idem()},
        )
        assert r.status_code == 201, r.text
        assert r.json()["requires_approval"] is True
        # PATCH로도 write 유지 시 approval 강제.
        tid = r.json()["id"]
        r2 = c.patch(
            f"{TOOLS_URL}/{tid}",
            json={"side_effect": "write", "requires_approval": False},
            headers={**_cookie(op), **_idem("k-t2")},
        )
        assert r2.status_code == 200
        assert r2.json()["requires_approval"] is True
        # 목록 viewer 조회.
        r3 = c.get(TOOLS_URL, headers=_cookie(vw))
        assert [i["id"] for i in r3.json()["items"]] == [tid]
