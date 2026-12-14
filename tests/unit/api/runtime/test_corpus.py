"""runtime corpus API 계약 테스트."""

from __future__ import annotations

from fastapi.testclient import TestClient

from ._helpers import (  # noqa: F401
    CORPUS_URL,
    _cookie,
    _idem,
    _seed,
)


def test_corpus_document_crud(api_env) -> None:
    store, app, svc = api_env
    _oid, op, vw = _seed(store)
    with TestClient(app) as c:
        r = c.post(
            CORPUS_URL,
            json={"title": "doc1", "source_ref": "s3://a", "content": "본문 " * 100},
            headers={**_cookie(op), **_idem("corpus-1")},
        )
        assert r.status_code == 201, r.text
        did = r.json()["id"]
        assert r.json()["chunk_count"] == 3
        r = c.get(CORPUS_URL, headers=_cookie(vw))
        assert [i["id"] for i in r.json()["items"]] == [did]
        # viewer DELETE → 403.
        r_deny = c.delete(
            f"{CORPUS_URL}/{did}",
            headers={**_cookie(vw), **_idem("corpus-d")},
        )
        assert r_deny.status_code == 403
        r = c.delete(f"{CORPUS_URL}/{did}", headers={**_cookie(op), **_idem("corpus-d")})
        assert r.status_code == 200
        assert c.get(CORPUS_URL, headers=_cookie(vw)).json()["items"] == []
        # 재삭제 → 404.
        r_again = c.delete(
            f"{CORPUS_URL}/{did}",
            headers={**_cookie(op), **_idem("corpus-d2")},
        )
        assert r_again.status_code == 404
