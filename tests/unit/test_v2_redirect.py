"""v2 정적 UI는 web SPA로 흡수됐다 — 기존 링크는 인프라 화면으로 307."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import app


def _resolve_browser(base_path: str, location: str) -> str:
    """WHATWG URL과 같은 방식으로 상대 경로를 해석한다.

    urllib.parse.urljoin은 '//'를 접어 버려 브라우저와 결과가 다르다 —
    빈 세그먼트도 한 단계로 유지한다."""
    # 브라우저는 마지막 세그먼트(파일명 또는 빈 세그먼트)를 기준에서 제거한다.
    parts = base_path.split("/")[:-1]
    for _ in range(location.count("../")):
        if parts:
            parts.pop()
    rest = location.replace("../", "")
    parts.append(rest)
    return "/".join(parts)


@pytest.mark.parametrize("prefix", ["", "/agentcenter"])
@pytest.mark.parametrize(
    "path",
    [
        "/v2", "/v2/", "/v2/js/app.js", "/v2/a/b/", "/v2/a/b",
        "/v2/a%2Fb", "/v2/a%2Fb/", "/v2/a//b", "/v2/a//b/",
    ],
)
def test_v2_paths_resolve_to_app_with_or_without_prefix(prefix: str, path: str) -> None:
    with TestClient(app) as c:
        r = c.get(path, follow_redirects=False)
        assert r.status_code == 307
        target = _resolve_browser(f"{prefix}{path}", r.headers["location"])
        assert target == f"{prefix}/app/#infra", (path, r.headers["location"], target)
