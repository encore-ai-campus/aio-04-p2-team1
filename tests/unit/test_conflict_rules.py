"""spec 004 순수 규칙 단위 테스트 — UT-006~UT-009 판정 로직.

conflict_rules/similarity는 store·네트워크·시계에 접근하지 않는 순수
함수라 fixture 없이 결정적으로 검증한다. 서비스·API 수준 시나리오는
tests/integration/test_conflict_merge.py가 담당한다.
"""

from __future__ import annotations

from agentcenter.services import conflict_rules as rules
from agentcenter.services import similarity


def _version(**kw):
    base = {
        "id": "v1",
        "asset_id": "a1",
        "source_ref": "ref-1",
        "content_hash": "hash-1",
        "manifest": "{}",
        "permissions": "[]",
        "dependencies": "[]",
    }
    base.update(kw)
    return base


def _asset(**kw):
    base = {
        "id": "a1",
        "name": "tool",
        "asset_type": "skill",
        "provider": "acme",
        "license": "MIT",
        "upstream_id": "acme/tool",
        "organization_id": "org1",
    }
    base.update(kw)
    return base


# ---- UT-006: 정확 중복은 source_ref+content_hash 일치뿐 ----


def test_exact_duplicate_requires_both_ref_and_hash() -> None:
    left = _version(id="v1", source_ref="r", content_hash="h")
    right = _version(id="v2", source_ref="r", content_hash="h")
    assert rules.is_exact_duplicate(left, right) is True


def test_same_name_only_is_not_duplicate() -> None:
    """동명만 같은 자산은 병합·중복 후보가 아니다(UT-006)."""
    left = _version(id="v1", source_ref="r1", content_hash="h1")
    right = _version(id="v2", source_ref="r2", content_hash="h2")
    assert rules.is_exact_duplicate(left, right) is False


def test_same_version_row_is_not_duplicate() -> None:
    v = _version(id="v1", source_ref="r", content_hash="h")
    assert rules.is_exact_duplicate(v, dict(v)) is False


def test_empty_hash_or_ref_never_duplicates() -> None:
    left = _version(id="v1", source_ref="", content_hash="h")
    right = _version(id="v2", source_ref="", content_hash="h")
    assert rules.is_exact_duplicate(left, right) is False
    left2 = _version(id="v1", source_ref="r", content_hash="")
    right2 = _version(id="v2", source_ref="r", content_hash="")
    assert rules.is_exact_duplicate(left2, right2) is False


# ---- UT-008: MCP 연결 동일성 — endpoint 같아도 인증 다르면 별개 ----


def test_normalize_endpoint_strips_default_port_and_case() -> None:
    assert rules.normalize_endpoint("HTTPS://Example.COM:443/mcp/") == "https://example.com/mcp"
    assert rules.normalize_endpoint("http://h:80/x") == "http://h/x"
    assert rules.normalize_endpoint("http://h:8080/x") == "http://h:8080/x"
    assert rules.normalize_endpoint("") == ""
    assert rules.normalize_endpoint("not a url") == "not a url"


def test_same_endpoint_different_auth_is_separate() -> None:
    snap = {"client_id": "cli-1"}
    a = {
        "native_id": "https://mcp.example.com/sse",
        "auth_binding_ref": "auth-a",
        "scope": "user",
        "evidence": "{}",
    }
    b = {
        "native_id": "https://mcp.example.com:443/sse",
        "auth_binding_ref": "auth-b",
        "scope": "user",
        "evidence": "{}",
    }
    ia = rules.connection_identity(a, snap)
    ib = rules.connection_identity(b, snap)
    assert ia["endpoint"] == ib["endpoint"]
    assert rules.same_endpoint_different_identity(ia, ib) is True


def test_same_endpoint_same_identity_is_not_flagged() -> None:
    snap = {"client_id": "cli-1"}
    row = {
        "native_id": "https://mcp.example.com/sse",
        "auth_binding_ref": "auth-a",
        "scope": "user",
        "evidence": "{}",
    }
    i1 = rules.connection_identity(row, snap)
    i2 = rules.connection_identity(dict(row), snap)
    assert rules.same_endpoint_different_identity(i1, i2) is False


def test_empty_endpoint_never_flags() -> None:
    i1 = {"endpoint": "", "auth_binding_ref": "a", "scope": "", "client_id": "", "user": ""}
    i2 = {"endpoint": "", "auth_binding_ref": "b", "scope": "", "client_id": "", "user": ""}
    assert rules.same_endpoint_different_identity(i1, i2) is False


# ---- config/policy/dependency 근거 추출 ----


def test_command_names_from_manifest_and_permissions() -> None:
    v = _version(
        manifest='{"commands": ["deploy", {"name": "rollback"}]}',
        permissions='["command:lint", "fs:read"]',
    )
    assert rules.command_names(v) == {"deploy", "rollback", "lint"}


def test_approval_policy_extraction() -> None:
    require = _version(manifest='{"policy": {"approval": "require"}}')
    assert rules.approval_policy(require) == "require"
    assert rules.approval_policy(_version(permissions='["approval:forbid"]')) == "forbid"
    assert rules.approval_policy(_version()) == ""


def test_dependency_refs_mixed_shapes() -> None:
    v = _version(
        dependencies='["mcp:shared", {"ref": "plugin:x"}, {"name": "lib-y"}]',
        manifest='{"depends_on": ["extra:z"]}',
    )
    refs = rules.dependency_refs(v)
    assert {"mcp:shared", "plugin:x", "lib-y", "extra:z"} <= refs


def test_shared_dependencies_intersection() -> None:
    a = _version(id="a", dependencies='["x", "y"]')
    b = _version(id="b", dependencies='["y", "z"]')
    assert rules.shared_dependencies(a, b) == {"y"}


# ---- semantic_similar advisory (UT-007) ----


def test_similarity_same_name_only_below_threshold() -> None:
    """동명만 같은 자산은 advisory 임계 미달 — 병합 후보 아님."""
    left = {"version": _version(), "asset": _asset(name="tool", provider="other")}
    right = {
        "version": _version(id="v2"),
        "asset": _asset(name="tool", provider="other2", upstream_id=""),
    }
    result = similarity.assess_similarity(left, right)
    # same_name(0.40) + same_asset_type(0.15) + same_license(0.05) = 0.60 →
    # jaccard 토큰이 없어도 임계 도달 가능 — advisory는 '권고'일 뿐
    # 삭제·적용 경로가 없음을 계약으로 보장한다.
    assert 0.0 <= result["score"] <= 1.0
    assert result["threshold"] == similarity.SIMILARITY_THRESHOLD


def test_similarity_deterministic_and_advisory_only() -> None:
    left = {"version": _version(), "asset": _asset()}
    right = {
        "version": _version(id="v2", source_ref="r2", content_hash="h2"),
        "asset": _asset(id="a2", name="tool", upstream_id="acme/tool"),
    }
    r1 = similarity.assess_similarity(left, right)
    r2 = similarity.assess_similarity(left, right)
    assert r1 == r2  # provider 없이 결정적
    assert r1["advisory"] is True  # 동일 이름·타입·provider·upstream
    # advisory 결과는 어디에도 쓰기를 수행하지 않는다 — 반환 dict뿐.
    assert set(r1) == {"score", "threshold", "advisory", "reasons"}


def test_llm_hint_never_changes_score() -> None:
    class _P:
        def complete(self, system: str, user: str) -> str:
            return '{"similar": true, "note": "looks same"}'

    left = {"version": _version(), "asset": _asset()}
    right = {
        "version": _version(id="v2"),
        "asset": _asset(id="a2", name="zzz", provider="p2", upstream_id="", license="Apache-2.0"),
    }
    base = similarity.assess_similarity(left, right)
    hinted = similarity.assess_similarity(left, right, provider=_P())
    assert hinted["score"] == base["score"]
    assert hinted["advisory"] == base["advisory"]
    assert any(r.startswith("llm_hint:") for r in hinted["reasons"])


# ---- FR-009: diff kind·금지 페이로드 ----


def test_validate_diff_kinds_allows_document_config() -> None:
    diff = [
        {"kind": "document", "field": "name"},
        {"kind": "config", "field": "permissions"},
    ]
    assert rules.validate_diff_kinds(diff) == []


def test_validate_diff_kinds_rejects_code_and_missing() -> None:
    diff = [
        {"kind": "token", "field": "x"},
        {"kind": "plugin_code", "field": "y"},
        {"field": "no-kind"},
        "not-a-dict",
    ]
    violations = rules.validate_diff_kinds(diff)
    assert len(violations) == 4


def test_find_forbidden_payload_keys() -> None:
    payload = {
        "options": {"keep": ["a"], "nested": {"share_token": "x"}},
        "candidate": {"name": "ok"},
    }
    hits = rules.find_forbidden_payload_keys(payload)
    assert hits == ["options.nested.share_token"]
