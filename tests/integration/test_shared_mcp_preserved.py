"""US3/T040 — IT-020 공유 MCP 보존·disconnect 의미 계약 테스트.

fake-adapter 계약 수준:
- 공유 MCP·플러그인 하위 자산을 참조하는 remove 계획은 공유 의존성과
  다른 인증의 동일 endpoint 연결을 preserved로 표시하고
  ``shared_dependency``로 무단 삭제를 차단한다.
- MCP disconnect 결과는 연결 해제만 의미함을 명시한다 — 원격 서버 삭제·
  프로세스 종료·토큰 폐기를 암시하지 않는다.
- capability 기록 훅이 §8 형식으로 capability_records에 연결된다.
"""

from __future__ import annotations

import pytest

from agentcenter.adapters.mcp_plugin import (
    DISCONNECT_SEMANTICS,
    MCPPluginAdapter,
    SharedDependency,
    SharedDependencyError,
    classify_removal_plan,
    preserved_for_other_auth,
)
from agentcenter.services.capability_exp import (
    evaluate_capability,
    record_capability_experiment,
)
from agentcenter.store.db import Store


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "mcp.db")
    yield s
    s.close()


SHARED_MCP = SharedDependency(
    asset_id="mcp-shared-db",
    kind="mcp",
    endpoint="https://mcp.example.com/db",
    consumers=("auth:p1", "auth:p2"),
    other_auth_connections=("conn-p2",),
)

PRIVATE_MCP = SharedDependency(
    asset_id="mcp-private",
    kind="mcp",
    endpoint="https://mcp.example.com/private",
    consumers=("auth:p1",),
    other_auth_connections=(),
)


# ---------- 공유 의존성 보존 (US3 AC-2, IT-020) ----------


def test_shared_mcp_remove_blocked_with_preserved():
    """P1/P2가 공유하는 MCP 제거 요청 — shared_dependency 차단 +
    다른 인증의 동일 endpoint 연결이 preserved로 표시된다."""
    deps = {d.asset_id: d for d in (SHARED_MCP, PRIVATE_MCP)}
    plan = classify_removal_plan(
        ["mcp-shared-db", "mcp-private"],
        deps,
        requester_identity="auth:p1",
    )
    # 공유 MCP는 차단, 전용 MCP는 제거 가능
    assert plan.removals == ["mcp-private"]
    assert len(plan.blocked) == 1
    blocked = plan.blocked[0]
    assert blocked["asset_id"] == "mcp-shared-db"
    assert blocked["reason"] == "shared_dependency"
    # preserved: 다른 소비자 참조 + 다른 인증의 동일 endpoint 연결
    kinds = {p["kind"] for p in blocked["preserved"]}
    assert "shared_sub_asset" in kinds
    assert "connection" in kinds
    conn = next(p for p in blocked["preserved"] if p["kind"] == "connection")
    assert conn["connection"] == "conn-p2"
    assert conn["endpoint"] == "https://mcp.example.com/db"


def test_shared_removal_permitted_still_preserves_others():
    """승인된 공유 제거여도 다른 인증 연결은 preserved로 남는다 —
    P2 연결·프로세스·파일 무단 삭제 없음(IT-020 기대)."""
    plan = classify_removal_plan(
        ["mcp-shared-db"],
        [SHARED_MCP],
        requester_identity="auth:p1",
        permit_shared_removal=True,
    )
    assert plan.blocked == []
    assert plan.removals == ["mcp-shared-db"]
    assert any(p["reason"] == "other_auth_same_endpoint" for p in plan.preserved)


def test_unshared_asset_removal_clean():
    plan = classify_removal_plan(
        ["mcp-private"],
        [PRIVATE_MCP],
        requester_identity="auth:p1",
    )
    assert plan.removals == ["mcp-private"]
    assert plan.preserved == []
    assert plan.blocked == []


def test_preserved_for_other_auth_lists_cross_identity():
    preserved = preserved_for_other_auth([SHARED_MCP, PRIVATE_MCP], identity="auth:p1")
    # PRIVATE_MCP는 consumers가 요청자뿐 → 보존 항목 없음
    assert all(p["asset_id"] == "mcp-shared-db" for p in preserved)
    assert len(preserved) == 2  # shared_sub_asset + connection


def test_shared_dependency_error_carries_preserved():
    err = SharedDependencyError("mcp-shared-db", [{"kind": "connection"}])
    assert err.code == "shared_dependency"
    assert err.preserved == [{"kind": "connection"}]


# ---------- disconnect 의미 (US3 AC-3) ----------


def test_disconnect_semantics_detach_only():
    adapter = MCPPluginAdapter()
    result = adapter.disconnect(
        connection_id="conn-p1",
        identity="auth:p1",
        endpoint="https://mcp.example.com/db",
    )
    assert result.detached is True
    sem = result.semantics
    assert sem["performs"] == "connection_detach_only"
    # 원격 부작용을 명시적으로 부정한다
    assert sem["remote_server_deleted"] is False
    assert sem["remote_process_terminated"] is False
    assert sem["token_revoked"] is False
    assert "연결 설정 해제" in sem["note"] or "detach" in sem["note"]
    # 직렬화 결과에도 의미가 유지된다
    payload = result.to_dict()
    assert payload["semantics"]["token_revoked"] is False
    # 모듈 상수와 동일 의미
    assert payload["semantics"] == DISCONNECT_SEMANTICS


def test_disconnect_does_not_touch_other_auth_same_endpoint():
    """같은 endpoint의 다른 인증 연결은 disconnect 영향 범위 밖."""
    adapter = MCPPluginAdapter()
    r1 = adapter.disconnect(connection_id="conn-p1", identity="auth:p1")
    r2 = adapter.disconnect(connection_id="conn-p2", identity="auth:p2")
    assert r1.connection_id != r2.connection_id
    assert r1.detached and r2.detached  # 각각 독립 detach


# ---------- capability 기록 훅 (T043/T044) ----------


def test_record_capability_hook_writes_section8_record(store):
    org = store.create_organization("OrgMcp")
    org_id = str(org["id"])
    adapter = MCPPluginAdapter()
    out = adapter.record_capability(
        lambda exp: record_capability_experiment(store, exp),
        combo={
            "service": "claude",
            "client": "claude-code",
            "version": "1.0.0",
            "os": "windows",
            "asset_type": "mcp",
            "action": "disconnect",
        },
        verdict="manual",
        evidence_ref="",
        organization_id=org_id,
        official_reference="https://docs.example.com/mcp#disconnect",
    )
    row = out["record"]
    assert row["action"] == "disconnect"
    assert row["asset_type"] == "mcp"
    assert row["support_level"] == "manual"
    # manual 레코드는 쓰기 허용되지 않는다 — disconnect도 자동 적용 불가
    verdict = evaluate_capability(
        store,
        client_family="claude-code",
        action="disconnect",
        version="1.0.0",
        os="windows",
        asset_type="mcp",
        organization_id=org_id,
    )
    assert verdict["allowed"] is False
    assert verdict["mode"] == "manual"


def test_adapter_declares_no_token_sharing_or_auto_merge():
    """T043 — 토큰 공유·코드 자동 병합 경로 없음을 명시."""
    import agentcenter.adapters.mcp_plugin as mod

    assert mod.TOKEN_SHARING_SUPPORTED is False
    assert mod.AUTOMATIC_CODE_MERGE_SUPPORTED is False
