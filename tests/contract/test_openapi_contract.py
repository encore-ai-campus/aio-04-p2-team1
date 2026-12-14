"""T047 — OpenAPI 계약 테스트 (06_API §6).

create_app()이 노출하는 OpenAPI 스키마의 경로·메서드가 06_API 설계서의
foundation 엔드포인트 집합과 일치하는지 검증한다. 스키마 자동 생성
(`/openapi.json`)과 라우트 등록이 어긋나면 여기서 걸린다.
"""

from __future__ import annotations

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.store.db import Store

# 06_API §2/§3 foundation 경로 — method → path
EXPECTED: dict[str, set[str]] = {
    "/api/v1/projects": {"get", "post"},
    "/api/v1/machines": {"get", "post"},
    "/api/v1/machines/{machine_id}": {"get", "patch"},
    "/api/v1/jobs/{job_id}": {"get"},
    "/api/v1/connector-enrollments": {"post"},
    "/api/v1/connectors/enroll": {"post"},
    "/api/v1/connectors/{connector_id}/revoke": {"post"},
    "/api/v1/artifacts/{artifact_id}": {"get"},
    "/api/v1/artifacts/{artifact_id}/content": {"get"},
    "/api/v1/auth/oidc/login": {"get"},
    "/api/v1/auth/oidc/callback": {"get"},
    "/api/v1/auth/logout": {"post"},
    "/api/v1/me": {"get"},
    "/api/v1/radar/status": {"get"},
    "/api/v1/radar/trending": {"get"},
    "/api/v1/radar/dates": {"get"},
    "/api/v1/radar/topics": {"get"},
    "/api/v1/radar/topic-repos": {"get"},
    "/api/v1/radar/related-topics": {"get"},
    "/api/v1/radar/ranking": {"get"},
    "/api/v1/radar/repo/{full_name}": {"get"},
    "/api/v1/radar/run": {"post"},
}


def test_openapi_exposes_foundation_routes(tmp_path) -> None:
    store = Store(tmp_path / "oa.db")
    try:
        app = create_app(
            settings=Settings(mode="debug", db_path=tmp_path / "oa.db"),
            store=store,
        )
        schema = app.openapi()
        paths = schema.get("paths", {})
        missing: list[str] = []
        for path, methods in EXPECTED.items():
            if path not in paths:
                missing.append(path)
                continue
            for method in methods:
                if method not in paths[path]:
                    missing.append(f"{method.upper()} {path}")
        assert not missing, f"OpenAPI에 누락된 foundation 경로: {missing}"
        # 모든 경로가 /api/v1/ 하위 — 스키마에 내부/디버그 경로가 새지 않는다.
        stray = [p for p in paths if not p.startswith("/api/v1/") and not p.startswith("/health")]
        assert not stray, f"계약 외 경로 노출: {stray}"
    finally:
        store.close()
