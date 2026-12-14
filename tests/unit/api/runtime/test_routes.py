"""runtime 라우터 표면(엔드포인트 계약) 테스트."""

from __future__ import annotations


def test_runtime_route_surface(api_env) -> None:
    """분할 후에도 20개 엔드포인트의 (method, path) 계약이 그대로인지 확인한다."""
    _store, app, _svc = api_env
    found: set[tuple[str, str]] = set()
    for route in app.routes:
        path = getattr(route, "path", "")
        if not path.startswith("/api/v1/runtime"):
            continue
        for method in getattr(route, "methods", None) or ():
            found.add((method, path))
    expected = {
        ("POST", "/api/v1/runtime/agents"),
        ("GET", "/api/v1/runtime/agents"),
        ("GET", "/api/v1/runtime/agents/{agent_id}"),
        ("PATCH", "/api/v1/runtime/agents/{agent_id}"),
        ("DELETE", "/api/v1/runtime/agents/{agent_id}"),
        ("POST", "/api/v1/runtime/tools"),
        ("GET", "/api/v1/runtime/tools"),
        ("PATCH", "/api/v1/runtime/tools/{tool_id}"),
        ("POST", "/api/v1/runtime/sessions"),
        ("GET", "/api/v1/runtime/sessions"),
        ("GET", "/api/v1/runtime/sessions/{session_id}/messages"),
        ("GET", "/api/v1/runtime/sessions/{session_id}/events"),
        ("GET", "/api/v1/runtime/runs"),
        ("POST", "/api/v1/runtime/runs"),
        ("GET", "/api/v1/runtime/runs/{run_id}"),
        ("GET", "/api/v1/runtime/runs/{run_id}/events"),
        ("GET", "/api/v1/runtime/runs/{run_id}/checkpoints"),
        ("GET", "/api/v1/runtime/runs/{run_id}/stream"),
        # 2026-12-13 assistant-skill-cards-v1 읽기 경로
        ("GET", "/api/v1/runtime/runs/{run_id}/skill-cards"),
        ("GET", "/api/v1/runtime/skill-cards/install-status/{consent_id}"),
        ("GET", "/api/v1/runtime/conversation-agents"),
        ("POST", "/api/v1/runtime/conversation-agents/ensure"),
        ("POST", "/api/v1/runtime/runs/{run_id}/cancel"),
        ("POST", "/api/v1/runtime/runs/{run_id}/resume"),
        ("POST", "/api/v1/runtime/runs/{run_id}/evaluate"),
        ("POST", "/api/v1/runtime/corpus/documents"),
        ("GET", "/api/v1/runtime/corpus/documents"),
        ("DELETE", "/api/v1/runtime/corpus/documents/{document_id}"),
        ("POST", "/api/v1/runtime/runs/{run_id}/feedback"),
        ("GET", "/api/v1/runtime/feedback"),
    }
    assert found == expected
