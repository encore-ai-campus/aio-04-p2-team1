"""US1 ToolRegistry 단위 테스트 — allowlist·scope·approval·schema 검증."""

from __future__ import annotations

from typing import Any

from agentcenter.runtime.tools import (
    RUNTIME_READ_SCOPE,
    ToolRegistry,
    validate_arguments,
)

ORG = "org-1"


class FakeStore:
    def __init__(self, tools: list[dict[str, Any]]) -> None:
        self._tools = tools

    def list_runtime_tools(self, *, organization_id: str, **_kw):
        return [t for t in self._tools if t.get("organization_id", ORG) == organization_id]


def _tool(name: str, **over) -> dict[str, Any]:
    row = {
        "id": f"id-{name}", "organization_id": ORG, "name": name,
        "description": f"{name} tool",
        "input_schema": {"type": "object", "properties": {}},
        "executor": "builtin:echo", "executor_config": {},
        "permission_scope": RUNTIME_READ_SCOPE,
        "requires_approval": False, "side_effect": "read", "enabled": True,
    }
    row.update(over)
    return row


def _registry(tools: list[dict[str, Any]], agent_tools: list[str], **kw) -> ToolRegistry:
    return ToolRegistry(
        FakeStore(tools),
        organization_id=ORG,
        agent_def={"id": "a1", "organization_id": ORG, "tools": agent_tools},
        **kw,
    )


def test_schemas_openai_format_and_allowlist() -> None:
    tools = [
        _tool("echo"),
        _tool("hidden"),
        _tool("disabled", enabled=False),
    ]
    reg = _registry(tools, ["echo"])
    schemas = reg.schemas()
    assert len(schemas) == 1
    fn = schemas[0]["function"]
    assert schemas[0]["type"] == "function"
    assert fn["name"] == "echo"
    assert fn["parameters"]["type"] == "object"


def test_empty_allowlist_exposes_nothing() -> None:
    reg = _registry([_tool("echo")], [])
    assert reg.schemas() == []
    assert reg.execute("echo", {}).ok is False


def test_allowlist_matches_tool_id_or_name() -> None:
    reg = _registry([_tool("echo")], ["id-echo"])
    assert reg.names() == ["echo"]


def test_execute_echo_builtin() -> None:
    reg = _registry([_tool("echo")], ["echo"])
    out = reg.execute("echo", {"text": "hi"})
    assert out.ok and '"hi"' in out.content


def test_structured_search_error_is_failed_but_keeps_diagnostics(monkeypatch):
    import json

    reg = _registry([_tool("conversation_search_own",
                          executor="builtin:conversation_search_own")], ["conversation_search_own"])
    data = {"error": "vector_search_unavailable", "results": [],
            "search_diagnostics": {"database_error_code": "57014", "target_met": False}}
    monkeypatch.setattr(reg, "_dispatch", lambda *a: data)
    out = reg.execute("conversation_search_own", {})
    assert out.ok is False and out.error == data["error"]
    assert json.loads(out.message_content) == data


def test_unknown_tool_denied() -> None:
    reg = _registry([_tool("echo")], ["echo"])
    out = reg.execute("rm_rf", {})
    assert not out.ok and "unknown" in out.error


def test_permission_scope_deny_by_default() -> None:
    reg = _registry([_tool("secret", permission_scope="vault:admin")], ["secret"])
    out = reg.execute("secret", {})
    assert not out.ok and "permission denied" in out.error


def test_permission_scope_granted() -> None:
    reg = _registry(
        [_tool("secret", permission_scope="vault:admin")],
        ["secret"],
        granted_scopes={"vault:admin"},
    )
    out = reg.execute("secret", {})
    assert out.ok


def test_empty_scope_denied() -> None:
    reg = _registry([_tool("noscope", permission_scope="")], ["noscope"])
    out = reg.execute("noscope", {})
    assert not out.ok


def test_requires_approval_returns_needs_approval() -> None:
    reg = _registry([_tool("write_tool", requires_approval=True)], ["write_tool"])
    out = reg.execute("write_tool", {})
    assert out.needs_approval and out.ok
    assert out.content == ""  # 실행되지 않음


def test_side_effect_write_forces_approval() -> None:
    reg = _registry([_tool("w", side_effect="write")], ["w"])
    out = reg.execute("w", {})
    assert out.needs_approval


def test_schema_validation_failure() -> None:
    reg = _registry(
        [_tool("t", input_schema={
            "type": "object",
            "properties": {"n": {"type": "integer"}},
            "required": ["n"],
        })],
        ["t"],
    )
    out = reg.execute("t", {"n": "not-int"})
    assert not out.ok and "expected integer" in out.error
    out2 = reg.execute("t", {})
    assert not out2.ok and "missing required" in out2.error


def test_http_executor_unsupported() -> None:
    reg = _registry([_tool("web", executor="http")], ["web"])
    out = reg.execute("web", {})
    assert not out.ok and "unsupported executor" in out.error


def test_mcp_executor_unsupported() -> None:
    reg = _registry([_tool("m", executor="mcp:cap-1")], ["m"])
    out = reg.execute("m", {})
    assert not out.ok


def test_validate_arguments_unit() -> None:
    schema = {
        "type": "object",
        "properties": {
            "s": {"type": "string"},
            "i": {"type": "integer"},
            "b": {"type": "boolean"},
            "a": {"type": "array"},
            "o": {"type": "object"},
        },
        "required": ["s"],
        "additionalProperties": False,
    }
    assert validate_arguments(schema, {"s": "x", "i": 1, "b": True, "a": [], "o": {}}) == []
    errs = validate_arguments(schema, {"s": 1, "extra": 2})
    assert any("expected string" in e for e in errs)
    assert any("unexpected argument" in e for e in errs)
    assert any("missing required" in e for e in validate_arguments(schema, {}))
    assert validate_arguments(schema, "nope") == ["arguments must be an object"]
