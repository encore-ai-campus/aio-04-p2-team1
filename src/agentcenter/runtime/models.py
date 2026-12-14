"""runtime 도메인 Pydantic 계약 — data-model.md의 agent_definitions /
runtime_tools / runtime_sessions / runtime_messages 컬럼 제약을
API 입력·출력 모델로 옮긴다."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

MemoryPolicy = Literal["none", "session"]
SideEffect = Literal["read", "write"]


class AgentDefinitionIn(BaseModel):
    """POST/PATCH /runtime/agents 요청 — version·enabled는 서버 관리."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)
    system_prompt: str = Field(min_length=1, max_length=20000)
    model: str = Field(min_length=1, max_length=200)
    tools: list[str] = Field(default_factory=list, max_length=100)
    step_budget: int = Field(default=10, ge=1, le=100)
    memory_policy: MemoryPolicy = "session"
    graph: dict[str, Any] | None = None


class AgentDefinitionPatch(BaseModel):
    """PATCH /runtime/agents/{id} — 전 필드 optional."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    system_prompt: str | None = Field(default=None, min_length=1, max_length=20000)
    model: str | None = Field(default=None, min_length=1, max_length=200)
    tools: list[str] | None = Field(default=None, max_length=100)
    step_budget: int | None = Field(default=None, ge=1, le=100)
    memory_policy: MemoryPolicy | None = None
    graph: dict[str, Any] | None = None


class ToolIn(BaseModel):
    """POST /runtime/tools 요청 — side_effect=write는 approval 강제."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)
    input_schema: dict[str, Any] = Field(default_factory=dict)
    executor: str = Field(min_length=1, max_length=200)
    executor_config: dict[str, Any] = Field(default_factory=dict)
    permission_scope: str = Field(min_length=1, max_length=200)
    requires_approval: bool = False
    side_effect: SideEffect = "read"


class ToolPatch(BaseModel):
    """PATCH /runtime/tools/{id} — 전 필드 optional."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    input_schema: dict[str, Any] | None = None
    executor: str | None = Field(default=None, min_length=1, max_length=200)
    executor_config: dict[str, Any] | None = None
    permission_scope: str | None = Field(default=None, min_length=1, max_length=200)
    requires_approval: bool | None = None
    side_effect: SideEffect | None = None


class SessionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str = Field(min_length=1, max_length=128)
    title: str = Field(default="", max_length=500)


class RunCreateIn(BaseModel):
    """POST /runtime/runs — session_id 없으면 새 runtime session 생성."""

    model_config = ConfigDict(extra="forbid")

    agent_id: str = Field(min_length=1, max_length=128)
    session_id: str | None = Field(default=None, max_length=128)
    task: str = Field(min_length=1, max_length=50000)


class RuntimeFeedbackIn(BaseModel):
    """메시지 단위 thumbs — rating은 -1(부정)/1(긍정)만 허용."""

    model_config = ConfigDict(extra="forbid")

    rating: Literal[-1, 1]
    message_id: str = Field(default="", max_length=200)
    reason: str = Field(default="", max_length=200)
    comment: str = Field(default="", max_length=4000)
    latency_ms: int = Field(default=0, ge=0, le=3_600_000)


class MessageIn(BaseModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    tool_call_id: str = ""


class CorpusDocumentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=500)
    source_ref: str = Field(default="", max_length=1000)
    content: str = Field(min_length=1, max_length=2_000_000)
